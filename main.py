 """
Telegram Business-бот на aiogram 3.x.
Отслеживает удалённые и изменённые сообщения в бизнес-чатах через Bot API
и присылает владельцу аккаунта уведомления в личку от бота.

Хранилище — SQLite (данные переживают перезапуск Railway).
Изоляция — по business_connection_id -> owner_user_id.

Запуск:
    pip install -r requirements.txt
    python main.py
"""

import asyncio
import html
import logging
import os
from datetime import datetime, timezone

import aiosqlite
from aiogram import Bot, Dispatcher
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import (
    BusinessConnection,
    BusinessMessagesDeleted,
    Message,
)
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "business_tracker.db")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан в .env")

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# business_connection_id -> owner_user_id (владелец бизнес-аккаунта)
business_owners: dict[str, int] = {}
# chat_id -> owner_user_id
chat_owners: dict[int, int] = {}
# Пользователи, нажавшие /start
started_users: set[int] = set()


def escape(s: str | None) -> str:
    return html.escape(s or "", quote=False)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def format_sender(sender_id: int | None, name: str | None, username: str | None) -> str:
    """
    Формат как на скриншоте:
    @username (Имя) (@username) [id]
    Если username нет — только имя и id.
    """
    name_esc = escape(name or "Неизвестный")
    uid = sender_id or "?"
    if username:
        return f"@{escape(username)} ({name_esc}) (@{escape(username)}) [{uid}]"
    return f"{name_esc} [{uid}]"


def content_type_of(message: Message) -> str:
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


# ------------------------- База данных -------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS business_owners (
    connection_id TEXT PRIMARY KEY,
    owner_user_id INTEGER NOT NULL,
    is_enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS started_users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    full_name TEXT,
    started_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_user_id INTEGER NOT NULL,
    connection_id TEXT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    sender_id INTEGER,
    sender_username TEXT,
    sender_name TEXT,
    content_type TEXT NOT NULL,
    text TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    edit_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE(chat_id, message_id)
);

CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    old_text TEXT,
    new_text TEXT,
    edited_at TEXT NOT NULL
);
"""


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        await db.commit()
    logging.info("БД готова: %s", DB_PATH)


async def db_save_owner(connection_id: str, owner_user_id: int, is_enabled: bool) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO business_owners (connection_id, owner_user_id, is_enabled, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(connection_id) DO UPDATE SET
                owner_user_id = excluded.owner_user_id,
                is_enabled = excluded.is_enabled,
                updated_at = excluded.updated_at
            """,
            (connection_id, owner_user_id, 1 if is_enabled else 0, now_iso()),
        )
        await db.commit()


async def db_save_started(user_id: int, username: str | None, full_name: str | None) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO started_users (user_id, username, full_name, started_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name
            """,
            (user_id, username, full_name, now_iso()),
        )
        await db.commit()


async def db_save_message(
    owner_user_id: int,
    connection_id: str | None,
    chat_id: int,
    message_id: int,
    sender_id: int | None,
    sender_username: str | None,
    sender_name: str | None,
    content_type: str,
    text: str,
) -> None:
    ts = now_iso()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO messages
                (owner_user_id, connection_id, chat_id, message_id, sender_id,
                 sender_username, sender_name, content_type, text,
                 created_at, updated_at, edit_count)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(chat_id, message_id) DO UPDATE SET
                text = excluded.text,
                updated_at = excluded.updated_at
            """,
            (
                owner_user_id, connection_id, chat_id, message_id, sender_id,
                sender_username, sender_name, content_type, text, ts, ts,
            ),
        )
        await db.commit()


async def db_get_message(chat_id: int, message_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def db_update_on_edit(chat_id: int, message_id: int,
                            old_text: str | None, new_text: str) -> None:
    ts = now_iso()
    async with aiosqlite.connect(DB_PATH) as db:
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
            INSERT INTO history (chat_id, message_id, old_text, new_text, edited_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (chat_id, message_id, old_text, new_text, ts),
        )
        await db.commit()


async def db_delete_message(chat_id: int, message_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "DELETE FROM messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        )
        await db.commit()


# ------------------------- Отправка -------------------------

async def send_edit_notification(
    owner_user_id: int,
    sender_id: int | None,
    sender_name: str | None,
    sender_username: str | None,
    old_text: str | None,
    new_text: str,
) -> None:
    sender = format_sender(sender_id, sender_name, sender_username)
    old_block = (
        "<i>старый текст не найден в БД</i>"
        if old_text is None else escape(old_text)
    )
    body = (
        f"{sender} изменил(а) сообщение:\n\n"
        f"Old:\n"
        f"<blockquote>{old_block} ”</blockquote>\n\n"
        f"New:\n"
        f"<blockquote>{escape(new_text)} ”</blockquote>"
    )
    try:
        await bot.send_message(owner_user_id, body, parse_mode=ParseMode.HTML)
        logging.info("[NOTIFY EDIT] -> %s", owner_user_id)
    except Exception as e:
        logging.error("Не удалось отправить EDIT %s: %s", owner_user_id, e)


async def send_delete_notification(
    owner_user_id: int,
    sender_id: int | None,
    sender_name: str | None,
    sender_username: str | None,
    deleted_text: str | None,
) -> None:
    sender = format_sender(sender_id, sender_name, sender_username)
    text_block = (
        "<i>текст удалённого сообщения не найден в БД</i>"
        if deleted_text is None else escape(deleted_text)
    )
    body = (
        f"{sender} удалил(а) сообщение:\n\n"
        f"<blockquote>{text_block} ”</blockquote>"
    )
    try:
        await bot.send_message(owner_user_id, body, parse_mode=ParseMode.HTML)
        logging.info("[NOTIFY DEL] -> %s", owner_user_id)
    except Exception as e:
        logging.error("Не удалось отправить DEL %s: %s", owner_user_id, e)


def resolve_owner(conn_id: str | None, chat_id: int | None = None) -> int:
    if conn_id and conn_id in business_owners:
        return business_owners[conn_id]
    if chat_id is not None and chat_id in chat_owners:
        return chat_owners[chat_id]
    return ADMIN_ID


# ------------------------- Хендлеры -------------------------

@dp.message(CommandStart())
async def handle_start(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    started_users.add(user.id)
    await db_save_started(user.id, user.username, user.full_name)
    await message.answer(
        "✅ Бот активен. Уведомления об удалённых/изменённых сообщениях "
        "в вашем бизнес-чате будут приходить сюда."
    )


@dp.business_connection()
async def on_business_connection(connection: BusinessConnection) -> None:
    owner = connection.user.id
    business_owners[connection.id] = owner
    await db_save_owner(connection.id, owner, connection.is_enabled)
    logging.info(
        "BUSINESS CONNECTION: id=%s owner=%s enabled=%s",
        connection.id, owner, connection.is_enabled,
    )


@dp.business_message()
async def on_business_message(message: Message) -> None:
    """Ловит ВСЕ типы сообщений из бизнес-чата и сохраняет в SQLite."""
    conn_id = getattr(message, "business_connection_id", None)
    owner = resolve_owner(conn_id, message.chat.id)
    chat_owners[message.chat.id] = owner

    ctype = content_type_of(message)
    text = extract_text(message)
    user = message.from_user
    sender_id = user.id if user else None
    sender_username = user.username if user else None
    sender_name = user.full_name if user else None

    await db_save_message(
        owner_user_id=owner,
        connection_id=conn_id,
        chat_id=message.chat.id,
        message_id=message.message_id,
        sender_id=sender_id,
        sender_username=sender_username,
        sender_name=sender_name,
        content_type=ctype,
        text=text,
    )
    logging.info(
        "[BIZ NEW] owner=%s chat=%s msg=%s type=%s text=%r",
        owner, message.chat.id, message.message_id, ctype, text,
    )


@dp.edited_business_message()
async def on_edited_business_message(message: Message) -> None:
    conn_id = getattr(message, "business_connection_id", None)
    owner = resolve_owner(conn_id, message.chat.id)

    new_text = extract_text(message)
    old_row = await db_get_message(message.chat.id, message.message_id)
    old_text = old_row["text"] if old_row else None

    if old_row is None:
        user = message.from_user
        await db_save_message(
            owner_user_id=owner,
            connection_id=conn_id,
            chat_id=message.chat.id,
            message_id=message.message_id,
            sender_id=user.id if user else None,
            sender_username=user.username if user else None,
            sender_name=user.full_name if user else None,
            content_type=content_type_of(message),
            text=new_text,
        )
    await db_update_on_edit(message.chat.id, message.message_id, old_text, new_text)

    user = message.from_user
    logging.info(
        "[BIZ EDIT] owner=%s chat=%s msg=%s old=%r new=%r",
        owner, message.chat.id, message.message_id, old_text, new_text,
    )
    await send_edit_notification(
        owner_user_id=owner,
        sender_id=user.id if user else None,
        sender_name=user.full_name if user else None,
        sender_username=user.username if user else None,
        old_text=old_text,
        new_text=new_text,
    )


@dp.deleted_business_messages()
async def on_deleted_business_messages(business_deleted: BusinessMessagesDeleted) -> None:
    conn_id = getattr(business_deleted, "business_connection_id", None)
    owner = resolve_owner(conn_id, business_deleted.chat.id)

    for msg_id in business_deleted.message_ids:
        row = await db_get_message(business_deleted.chat.id, msg_id)
        logging.info(
            "[BIZ DEL] owner=%s chat=%s msg=%s found=%s",
            owner, business_deleted.chat.id, msg_id, bool(row),
        )

        if row:
            await send_delete_notification(
                owner_user_id=owner,
                sender_id=row.get("sender_id"),
                sender_name=row.get("sender_name"),
                sender_username=row.get("sender_username"),
                deleted_text=row.get("text"),
            )
            await db_delete_message(business_deleted.chat.id, msg_id)
        else:
            await send_delete_notification(
                owner_user_id=owner,
                sender_id=None,
                sender_name=None,
                sender_username=None,
                deleted_text=None,
            )


# ------------------------- MAIN -------------------------

async def main() -> None:
    await init_db()
    logging.info("Запуск polling...")
    await dp.start_polling(
        bot,
        allowed_updates=[
            "message",
            "edited_message",
            "business_connection",
            "business_message",
            "edited_business_message",
            "deleted_business_messages",
        ],
    )


if __name__ == "__main__":
    asyncio.run(main())
