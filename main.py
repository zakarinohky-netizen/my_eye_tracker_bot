"""
Telegram-бот на aiogram 3.x.

Функции:
1. Роли и изоляция:
   - ADMIN_ID задаётся в .env; только он получает все уведомления.
   - /start: пользователю — нейтральный ответ, админу — уведомление.
   - Данные каждого пользователя хранятся отдельно (по user_id/chat_id) в SQLite.

2. Логирование сообщений:
   - Каждое входящее сообщение сохраняется в БД (message_id, chat_id, user_id,
     username, full_name, тип контента, текст/подпись, время).
   - Админу отправляется уведомление с данными отправителя и текстом.

3. Редактирование:
   - По (chat_id, message_id) ищется старая запись.
   - Админу уведомление: кто, когда, Было/Стало + diff (difflib).
   - В БД обновляется текст, пишется история правок.
   - Если старой записи нет — уведомляем с пометкой "старый текст не найден".

Запуск:
    pip install -r requirements.txt
    python main.py
"""

import asyncio
import difflib
import html
import logging
import os
from datetime import datetime, timezone

import aiosqlite
from aiogram import Bot, Dispatcher
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import Message
from dotenv import load_dotenv

# ------------------------- Конфигурация -------------------------

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "bot.db")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан в .env")
if not ADMIN_ID:
    raise RuntimeError("ADMIN_ID не задан в .env")

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
)

dp = Dispatcher()


# ------------------------- Утилиты -------------------------

def escape(s: str | None) -> str:
    """Экранирование HTML для parse_mode=HTML."""
    return html.escape(s or "", quote=False)


def now_iso() -> str:
    """Текущее время в ISO 8601 (UTC)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def content_type_of(message: Message) -> str:
    """Определяет тип контента сообщения для хранения в БД."""
    if message.text is not None:
        return "text"
    if message.photo:
        return "photo"
    if message.sticker:
        return "sticker"
    if message.video:
        return "video"
    if message.video_note:
        return "video_note"
    if message.voice:
        return "voice"
    if message.audio:
        return "audio"
    if message.document:
        return "document"
    if message.animation:
        return "animation"
    if message.location:
        return "location"
    if message.contact:
        return "contact"
    return "other"


def extract_text(message: Message) -> str:
    """Текст для хранения: text или caption, либо плейсхолдер по типу контента."""
    if message.text:
        return message.text
    if message.caption:
        return message.caption

    ctype = content_type_of(message)
    placeholders = {
        "photo": "[ФОТО]",
        "sticker": f"[СТИКЕР {message.sticker.emoji or ''}]".strip() if message.sticker else "[СТИКЕР]",
        "video": "[ВИДЕО]",
        "video_note": "[КРУЖОК]",
        "voice": "[ГОЛОСОВОЕ]",
        "audio": "[АУДИО]",
        "document": f"[ФАЙЛ {message.document.file_name or ''}]".strip() if message.document else "[ФАЙЛ]",
        "animation": "[GIF]",
        "location": "[ГЕОЛОКАЦИЯ]",
        "contact": "[КОНТАКТ]",
    }
    return placeholders.get(ctype, f"[{ctype.upper()}]")


def format_user_link(user_id: int, full_name: str, username: str | None) -> str:
    """Форматирует отправителя: Имя (@username) [id] с HTML-экранированием."""
    name = escape(full_name or "Неизвестный")
    if username:
        return f"{name} (@{escape(username)}) [{user_id}]"
    return f"{name} [{user_id}]"


def make_diff_html(old: str, new: str) -> str:
    """
    Наглядный diff в HTML.
    <s>удалено</s>, <u>добавлено</u>.
    """
    old_words = old.split()
    new_words = new.split()
    sm = difflib.SequenceMatcher(None, old_words, new_words)

    parts: list[str] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            parts.append(escape(" ".join(old_words[i1:i2])))
        elif tag == "delete":
            parts.append(f"<s>{escape(' '.join(old_words[i1:i2]))}</s>")
        elif tag == "insert":
            parts.append(f"<u>{escape(' '.join(new_words[j1:j2]))}</u>")
        elif tag == "replace":
            parts.append(f"<s>{escape(' '.join(old_words[i1:i2]))}</s>")
            parts.append(f"<u>{escape(' '.join(new_words[j1:j2]))}</u>")
    return " ".join(p for p in parts if p).strip() or "(пусто)"


# ------------------------- База данных -------------------------

CREATE_MESSAGES_SQL = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT,
    full_name TEXT,
    content_type TEXT NOT NULL,
    text TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    edit_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE(chat_id, message_id)
);
"""

CREATE_HISTORY_SQL = """
CREATE TABLE IF NOT EXISTS message_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT,
    full_name TEXT,
    old_text TEXT,
    new_text TEXT,
    edited_at TEXT NOT NULL
);
"""


async def init_db(db_path: str) -> None:
    """Создаёт таблицы, если их нет."""
    async with aiosqlite.connect(db_path) as db:
        await db.execute(CREATE_MESSAGES_SQL)
        await db.execute(CREATE_HISTORY_SQL)
        await db.commit()
    logging.info("База данных инициализирована: %s", db_path)


async def save_message(
    db_path: str,
    chat_id: int,
    message_id: int,
    user_id: int,
    username: str | None,
    full_name: str | None,
    content_type: str,
    text: str,
) -> None:
    """Сохраняет новое сообщение в БД."""
    ts = now_iso()
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """
            INSERT INTO messages
                (chat_id, message_id, user_id, username, full_name, content_type,
                 text, created_at, updated_at, edit_count)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(chat_id, message_id) DO UPDATE SET
                text = excluded.text,
                updated_at = excluded.updated_at
            """,
            (chat_id, message_id, user_id, username, full_name, content_type, text, ts, ts),
        )
        await db.commit()


async def get_message(db_path: str, chat_id: int, message_id: int) -> dict | None:
    """Возвращает сохранённое сообщение по (chat_id, message_id) или None."""
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None


async def update_message_on_edit(
    db_path: str,
    chat_id: int,
    message_id: int,
    user_id: int,
    username: str | None,
    full_name: str | None,
    old_text: str | None,
    new_text: str,
) -> None:
    """Обновляет текст сообщения, увеличивает edit_count, пишет историю правок."""
    ts = now_iso()
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """
            UPDATE messages
               SET text = ?, updated_at = ?, edit_count = edit_count + 1
             WHERE chat_id = ? AND message_id = ?
            """,
            (new_text, ts, chat_id, message_id),
        )
        await db.execute(
            """
            INSERT INTO message_history
                (chat_id, message_id, user_id, username, full_name,
                 old_text, new_text, edited_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (chat_id, message_id, user_id, username, full_name, old_text, new_text, ts),
        )
        await db.commit()


# ------------------------- Хендлеры -------------------------

@dp.message(CommandStart())
async def handle_start(message: Message, bot: Bot) -> None:
    """/start: пользователю — нейтрально, админу — уведомление."""
    user = message.from_user
    if not user:
        return

    await message.answer("Бот активен.")

    user_info = format_user_link(user.id, user.full_name, user.username)
    try:
        await bot.send_message(
            ADMIN_ID,
            f"🟢 /start\n"
            f"Пользователь: {user_info}\n"
            f"Чат: <code>{message.chat.id}</code>\n"
            f"Время: <code>{now_iso()}</code>",
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        logging.error("Не удалось отправить /start админу: %s", e)


@dp.message()
async def handle_any_message(message: Message, bot: Bot) -> None:
    """Любое входящее сообщение: сохраняем в БД и уведомляем админа."""
    user = message.from_user
    if not user:
        return

    ctype = content_type_of(message)
    text = extract_text(message)
    username = user.username
    full_name = user.full_name

    try:
        await save_message(
            DB_PATH,
            chat_id=message.chat.id,
            message_id=message.message_id,
            user_id=user.id,
            username=username,
            full_name=full_name,
            content_type=ctype,
            text=text,
        )
    except Exception as e:
        logging.error("Ошибка сохранения сообщения в БД: %s", e)

    user_info = format_user_link(user.id, full_name, username)
    body = (
        f"💬 Новое сообщение\n"
        f"От: {user_info}\n"
        f"Чат: <code>{message.chat.id}</code> | msg_id: <code>{message.message_id}</code>\n"
        f"Тип: <code>{escape(ctype)}</code>\n"
        f"Время: <code>{now_iso()}</code>\n\n"
        f"<blockquote>{escape(text)}</blockquote>"
    )

    try:
        await bot.send_message(ADMIN_ID, body, parse_mode=ParseMode.HTML)
    except Exception as e:
        logging.error("Не удалось отправить уведомление о сообщении админу: %s", e)


@dp.edited_message()
async def handle_edited_message(message: Message, bot: Bot) -> None:
    """Редактирование: ищем старое, шлём Было/Стало/Diff, обновляем БД."""
    user = message.from_user
    if not user:
        return

    new_text = extract_text(message)
    ctype = content_type_of(message)
    username = user.username
    full_name = user.full_name

    old_row = None
    try:
        old_row = await get_message(DB_PATH, message.chat.id, message.message_id)
    except Exception as e:
        logging.error("Ошибка чтения сообщения из БД: %s", e)

    old_text = old_row["text"] if old_row else None
    edit_count = (old_row["edit_count"] + 1) if old_row else 1

    user_info = format_user_link(user.id, full_name, username)
    edited_at = now_iso()

    if old_row is None:
        body = (
            f"✏️ Сообщение отредактировано\n"
            f"От: {user_info}\n"
            f"Чат: <code>{message.chat.id}</code> | msg_id: <code>{message.message_id}</code>\n"
            f"Когда: <code>{edited_at}</code>\n"
            f"<i>Старый текст не найден в БД.</i>\n\n"
            f"New:\n"
            f"<blockquote>{escape(new_text)}</blockquote>"
        )
    else:
        diff_html = make_diff_html(old_text or "", new_text)
        body = (
            f"✏️ Сообщение отредактировано\n"
            f"От: {user_info}\n"
            f"Чат: <code>{message.chat.id}</code> | msg_id: <code>{message.message_id}</code>\n"
            f"Когда: <code>{edited_at}</code>\n"
            f"Правка №{edit_count}\n\n"
            f"Old:\n"
            f"<blockquote>{escape(old_text or '(пусто)')}</blockquote>\n\n"
            f"New:\n"
            f"<blockquote>{escape(new_text)}</blockquote>\n\n"
            f"Diff:\n"
            f"<blockquote>{diff_html}</blockquote>"
        )

    try:
        await bot.send_message(ADMIN_ID, body, parse_mode=ParseMode.HTML)
    except Exception as e:
        logging.error("Не удалось отправить уведомление о редактировании: %s", e)

    try:
        if old_row is None:
            await save_message(
                DB_PATH,
                chat_id=message.chat.id,
                message_id=message.message_id,
                user_id=user.id,
                username=username,
                full_name=full_name,
                content_type=ctype,
                text=new_text,
            )
        await update_message_on_edit(
            DB_PATH,
            chat_id=message.chat.id,
            message_id=message.message_id,
            user_id=user.id,
            username=username,
            full_name=full_name,
            old_text=old_text,
            new_text=new_text,
        )
    except Exception as e:
        logging.error("Ошибка обновления сообщения в БД: %s", e)


# ------------------------- Точка входа -------------------------

async def main() -> None:
    await init_db(DB_PATH)

    bot = Bot(token=BOT_TOKEN)
    logging.info("Запуск polling... ADMIN_ID=%s DB_PATH=%s", ADMIN_ID, DB_PATH)

    await dp.start_polling(
        bot,
        allowed_updates=["message", "edited_message"],
    )


if __name__ == "__main__":
    asyncio.run(main())
