 """
Telegram-система отслеживания изменённых и удалённых сообщений.

Архитектура:
  1) aiogram 3.x бот — принимает /start, регистрирует пользователей,
     проводит привязку MTProto-сессии и отправляет персональные уведомления.
  2) Telethon (MTProto) — юзербот, работающий от имени конкретного пользователя
     (по его сессии). Он видит редактирования и удаления в чатах этого аккаунта
     (обычный Bot API этого не умеет — бот не видит чужие чаты и удаления).
  3) SQLite — хранилище: пользователи, привязки, сообщения, история правок.

Изоляция данных: все записи имеют owner_user_id (id пользователя бота, который
нажал /start и привязал свой аккаунт). Уведомления по событию уходят ТОЛЬКО
этому owner_user_id в личку от бота.

Запуск:
    pip install -r requirements.txt
    cp .env.example .env
    # заполнить .env
    python main.py
"""

import asyncio
import html
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite
from aiogram import Bot, Dispatcher
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import Message as TgMessage
from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession
from telethon.tl.types import Message as TLMessage

# =============================================================================
#                               КОНФИГУРАЦИЯ
# =============================================================================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")
DB_PATH = os.getenv("DB_PATH", "tracker.db")
SESSIONS_DIR = Path(os.getenv("SESSIONS_DIR", "sessions"))
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан в .env")
if not API_ID or not API_HASH:
    raise RuntimeError("API_ID / API_HASH не заданы в .env (получить на my.telegram.org)")

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# Активные Telethon-клиенты: owner_user_id -> TelegramClient
userbot_clients: dict[int, TelegramClient] = {}

# Промежуточные состояния привязки: owner_user_id -> dict
login_state: dict[int, dict] = {}

# =============================================================================
#                               УТИЛИТЫ
# =============================================================================

def escape(s: str | None) -> str:
    return html.escape(s or "", quote=False)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def session_path_for(owner_user_id: int) -> str:
    return str(SESSIONS_DIR / f"user_{owner_user_id}.session")


def format_sender(sender_id: int, name: str | None, username: str | None) -> str:
    """
    Формат строго как в требовании:
    @sender_username (Имя отправителя) (@sender_username) [sender_id]
    Если username нет — без @.
    """
    name_esc = escape(name or "Неизвестный")
    if username:
        return f"@{escape(username)} ({name_esc}) (@{escape(username)}) [{sender_id}]"
    return f"{name_esc} [{sender_id}]"


def content_of_tl(msg: TLMessage) -> tuple[str, str]:
    """
    Возвращает (content_type, text_representation) для сообщения Telethon.
    Если нет текста — плейсхолдер по типу медиа.
    """
    if getattr(msg, "text", None):
        return "text", msg.text
    if getattr(msg, "photo", None):
        return "photo", "[ФОТО]"
    if getattr(msg, "sticker", None):
        return "sticker", "[СТИКЕР]"
    if getattr(msg, "video", None):
        return "video", "[ВИДЕО]"
    if getattr(msg, "voice", None):
        return "voice", "[ГОЛОСОВОЕ]"
    if getattr(msg, "audio", None):
        return "audio", "[АУДИО]"
    if getattr(msg, "document", None):
        return "document", "[ФАЙЛ]"
    if getattr(msg, "gif", None):
        return "gif", "[GIF]"
    return "other", "[СООБЩЕНИЕ]"


# =============================================================================
#                               БАЗА ДАННЫХ
# =============================================================================

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    full_name TEXT,
    registered_at TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS bindings (
    owner_user_id INTEGER PRIMARY KEY,
    tg_account_id INTEGER,
    tg_username TEXT,
    tg_phone TEXT,
    bound_at TEXT NOT NULL,
    FOREIGN KEY(owner_user_id) REFERENCES users(user_id)
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_user_id INTEGER NOT NULL,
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
    UNIQUE(owner_user_id, chat_id, message_id)
);

CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_user_id INTEGER NOT NULL,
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
    logging.info("БД инициализирована: %s", DB_PATH)


async def register_user(user_id: int, username: str | None, full_name: str | None) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (user_id, username, full_name, registered_at, is_active)
            VALUES (?, ?, ?, ?, 1)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name,
                is_active = 1
            """,
            (user_id, username, full_name, now_iso()),
        )
        await db.commit()


async def save_binding(
    owner_user_id: int,
    tg_account_id: int,
    tg_username: str | None,
    tg_phone: str | None,
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO bindings (owner_user_id, tg_account_id, tg_username, tg_phone, bound_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(owner_user_id) DO UPDATE SET
                tg_account_id = excluded.tg_account_id,
                tg_username = excluded.tg_username,
                tg_phone = excluded.tg_phone,
                bound_at = excluded.bound_at
            """,
            (owner_user_id, tg_account_id, tg_username, tg_phone, now_iso()),
        )
        await db.commit()


async def get_binding(owner_user_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM bindings WHERE owner_user_id = ?", (owner_user_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def all_bindings() -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM bindings") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def save_message(
    owner_user_id: int,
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
                (owner_user_id, chat_id, message_id, sender_id, sender_username,
                 sender_name, content_type, text, created_at, updated_at, edit_count)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(owner_user_id, chat_id, message_id) DO UPDATE SET
                text = excluded.text,
                updated_at = excluded.updated_at
            """,
            (
                owner_user_id, chat_id, message_id, sender_id,
                sender_username, sender_name, content_type, text, ts, ts,
            ),
        )
        await db.commit()


async def get_message(owner_user_id: int, chat_id: int, message_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT * FROM messages
             WHERE owner_user_id = ? AND chat_id = ? AND message_id = ?
            """,
            (owner_user_id, chat_id, message_id),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def update_on_edit(
    owner_user_id: int,
    chat_id: int,
    message_id: int,
    old_text: str | None,
    new_text: str,
) -> None:
    ts = now_iso()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            UPDATE messages
               SET text = ?, updated_at = ?, edit_count = edit_count + 1
             WHERE owner_user_id = ? AND chat_id = ? AND message_id = ?
            """,
            (new_text, ts, owner_user_id, chat_id, message_id),
        )
        await db.execute(
            """
            INSERT INTO history (owner_user_id, chat_id, message_id, old_text, new_text, edited_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (owner_user_id, chat_id, message_id, old_text, new_text, ts),
        )
        await db.commit()


async def delete_from_db(owner_user_id: int, chat_id: int, message_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            DELETE FROM messages
             WHERE owner_user_id = ? AND chat_id = ? AND message_id = ?
            """,
            (owner_user_id, chat_id, message_id),
        )
        await db.commit()


# =============================================================================
#                       ОТПРАВКА УВЕДОМЛЕНИЙ В БОТ
# =============================================================================

async def send_edit_notification(
    owner_user_id: int,
    sender_id: int | None,
    sender_name: str | None,
    sender_username: str | None,
    old_text: str | None,
    new_text: str,
) -> None:
    """
    Визуальный стиль строго по требованию:
    @sender_username (Имя отправителя) (@sender_username) [sender_id] изменил(а) сообщение:

    Old:
    | старый текст ”

    New:
    | новый текст ”
    """
    sender = format_sender(sender_id or 0, sender_name, sender_username)

    if old_text is None:
        old_block = "<i>старый текст не найден в БД</i>"
    else:
        old_block = escape(old_text)

    body = (
        f"{sender} изменил(а) сообщение:\n\n"
        f"Old:\n"
        f"<blockquote>{old_block} ”</blockquote>\n\n"
        f"New:\n"
        f"<blockquote>{escape(new_text)} ”</blockquote>"
    )

    try:
        await bot.send_message(owner_user_id, body, parse_mode=ParseMode.HTML)
    except Exception as e:
        logging.error("Не удалось отправить уведомление об изменении %s: %s", owner_user_id, e)


async def send_delete_notification(
    owner_user_id: int,
    sender_id: int | None,
    sender_name: str | None,
    sender_username: str | None,
    deleted_text: str | None,
) -> None:
    """
    Стиль:
    @sender_username (Имя отправителя) (@sender_username) [sender_id] удалил(а) сообщение:

    | текст удалённого сообщения ”
    """
    sender = format_sender(sender_id or 0, sender_name, sender_username)

    if deleted_text is None:
        text_block = "<i>текст удалённого сообщения не найден в БД</i>"
    else:
        text_block = escape(deleted_text)

    body = (
        f"{sender} удалил(а) сообщение:\n\n"
        f"<blockquote>{text_block} ”</blockquote>"
    )

    try:
        await bot.send_message(owner_user_id, body, parse_mode=ParseMode.HTML)
    except Exception as e:
        logging.error("Не удалось отправить уведомление об удалении %s: %s", owner_user_id, e)


# =============================================================================
#                         TELETHON: ЮЗЕРБОТ
# =============================================================================

async def start_userbot(owner_user_id: int) -> TelegramClient | None:
    """Поднимает Telethon-клиент из сохранённой session-файла и вешает обработчики."""
    if owner_user_id in userbot_clients:
        return userbot_clients[owner_user_id]

    path = session_path_for(owner_user_id)
    if not Path(path).exists():
        return None

    client = TelegramClient(path, API_ID, API_HASH)

    try:
        await client.connect()
        if not await client.is_user_authorized():
            await client.disconnect()
            return None
    except Exception as e:
        logging.error("Telethon connect для %s: %s", owner_user_id, e)
        return None

    # ----- Новые сообщения -----
    @client.on(events.NewMessage())
    async def on_new(event: events.NewMessage.Event) -> None:
        try:
            msg: TLMessage = event.message
            chat_id = msg.chat_id
            message_id = msg.id
            sender = await msg.get_sender()
            sender_id = getattr(sender, "id", None)
            sender_username = getattr(sender, "username", None)
            sender_name = (
                getattr(sender, "first_name", None)
                or getattr(sender, "title", None)
                or "Неизвестный"
            )
            ctype, text = content_of_tl(msg)
            await save_message(
                owner_user_id, chat_id, message_id,
                sender_id, sender_username, sender_name,
                ctype, text,
            )
        except Exception as e:
            logging.error("on_new %s: %s", owner_user_id, e)

    # ----- Редактирование -----
    @client.on(events.MessageEdited())
    async def on_edit(event: events.MessageEdited.Event) -> None:
        try:
            msg: TLMessage = event.message
            chat_id = msg.chat_id
            message_id = msg.id
            sender = await msg.get_sender()
            sender_id = getattr(sender, "id", None)
            sender_username = getattr(sender, "username", None)
            sender_name = (
                getattr(sender, "first_name", None)
                or getattr(sender, "title", None)
                or "Неизвестный"
            )
            _, new_text = content_of_tl(msg)

            old_row = await get_message(owner_user_id, chat_id, message_id)
            old_text = old_row["text"] if old_row else None

            if old_row is None:
                # Сохраняем хотя бы новую версию
                await save_message(
                    owner_user_id, chat_id, message_id,
                    sender_id, sender_username, sender_name,
                    "text", new_text,
                )
            await update_on_edit(owner_user_id, chat_id, message_id, old_text, new_text)

            await send_edit_notification(
                owner_user_id, sender_id, sender_name, sender_username,
                old_text, new_text,
            )
        except Exception as e:
            logging.error("on_edit %s: %s", owner_user_id, e)

    # ----- Удаление -----
    @client.on(events.MessageDeleted())
    async def on_delete(event: events.MessageDeleted.Event) -> None:
        try:
            chat_id = event.chat_id
            for msg_id in event.deleted_ids:
                row = await get_message(owner_user_id, chat_id or 0, msg_id) if chat_id else None
                if row is None and chat_id is None:
                    # В личных чатах Telethon иногда не даёт chat_id в событии.
                    # Пробуем найти по message_id среди недавних для owner_user_id.
                    row = await find_recent_message_by_id(owner_user_id, msg_id)

                if row:
                    await send_delete_notification(
                        owner_user_id,
                        row.get("sender_id"),
                        row.get("sender_name"),
                        row.get("sender_username"),
                        row.get("text"),
                    )
                    await delete_from_db(owner_user_id, row["chat_id"], msg_id)
                else:
                    await send_delete_notification(
                        owner_user_id, None, None, None, None,
                    )
        except Exception as e:
            logging.error("on_delete %s: %s", owner_user_id, e)

    await client.start()
    userbot_clients[owner_user_id] = client
    logging.info("Юзербот запущен для owner_user_id=%s", owner_user_id)
    return client


async def find_recent_message_by_id(owner_user_id: int, message_id: int) -> dict | None:
    """Fallback-поиск: если событие удаления пришло без chat_id."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT * FROM messages
             WHERE owner_user_id = ? AND message_id = ?
             ORDER BY id DESC LIMIT 1
            """,
            (owner_user_id, message_id),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


# =============================================================================
#                     AIOGRAM: /start, привязка аккаунта
# =============================================================================

@dp.message(CommandStart())
async def handle_start(message: TgMessage) -> None:
    user = message.from_user
    if not user:
        return

    await register_user(user.id, user.username, user.full_name)

    binding = await get_binding(user.id)
    if binding:
        await message.answer(
            "✅ Мониторинг активен для вашего аккаунта.\n"
            "Уведомления об изменённых и удалённых сообщениях будут приходить сюда."
        )
        return

    await message.answer(
        "👋 Для начала работы нужно привязать ваш Telegram-аккаунт (MTProto), "
        "чтобы бот видел редактирования и удаления в ваших чатах.\n\n"
        "Отправьте свой номер телефона в формате <code>+380XXXXXXXXX</code> "
        "или команду /bind для повторной привязки.",
        parse_mode=ParseMode.HTML,
    )


@dp.message(Command("bind"))
async def handle_bind(message: TgMessage) -> None:
    user = message.from_user
    if not user:
        return
    login_state[user.id] = {"stage": "phone"}
    await message.answer("Введите номер телефона в формате +380XXXXXXXXX:")


@dp.message(Command("status"))
async def handle_status(message: TgMessage) -> None:
    user = message.from_user
    if not user:
        return
    binding = await get_binding(user.id)
    if binding:
        await message.answer(
            f"✅ Аккаунт привязан: @{escape(binding.get('tg_username') or '?')} "
            f"[{binding.get('tg_account_id')}]"
        )
    else:
        await message.answer("❌ Аккаунт ещё не привязан. Нажмите /start или /bind.")


@dp.message()
async def handle_login_flow(message: TgMessage) -> None:
    """
    Обработка шагов привязки MTProto:
      1) телефон
      2) код (с возможным 2FA)
    """
    user = message.from_user
    if not user:
        return

    state = login_state.get(user.id)
    if not state:
        # Не команда и нет активного состояния — подсказка
        await message.answer("Нажмите /start, чтобы настроить отслеживание.")
        return

    stage = state.get("stage")

    # ---- Шаг 1: телефон ----
    if stage == "phone":
        phone = (message.text or "").strip()
        if not phone.startswith("+"):
            await message.answer("Номер должен начинаться с +, например +380XXXXXXXXX.")
            return

        session_path = session_path_for(user.id)
        client = TelegramClient(session_path, API_ID, API_HASH)

        try:
            await client.connect()
            send_code = await client.send_code_request(phone)
        except FloodWaitError as fw:
            await message.answer(f"Слишком много попыток. Подождите {fw.seconds} сек.")
            await client.disconnect()
            return
        except Exception as e:
            await client.disconnect()
            await message.answer(f"Ошибка отправки кода: {e}")
            return

        login_state[user.id] = {
            "stage": "code",
            "phone": phone,
            "phone_code_hash": send_code.phone_code_hash,
            "client": client,
        }
        await message.answer(
            "Мы отправили код в Telegram (не в SMS). Введите код сюда.\n"
            "Если включён 2FA — после кода потребуется пароль."
        )
        return

    # ---- Шаг 2: код ----
    if stage == "code":
        code = (message.text or "").strip().replace(" ", "")
        phone = state["phone"]
        phone_code_hash = state["phone_code_hash"]
        client: TelegramClient = state["client"]

        try:
            await client.sign_in(phone=phone, code=code, phone_code_hash=phone_code_hash)
        except SessionPasswordNeededError:
            state["stage"] = "password"
            await message.answer("Включён двухфакторный пароль. Введите пароль:")
            return
        except PhoneCodeInvalidError:
            await message.answer("Неверный код. Попробуйте ещё раз.")
            return
        except PhoneCodeExpiredError:
            await message.answer("Код истёк. Отправьте номер заново (/bind).")
            login_state.pop(user.id, None)
            await client.disconnect()
            return
        except Exception as e:
            await message.answer(f"Ошибка входа: {e}")
            return

        me = await client.get_me()
        await save_binding(user.id, me.id, getattr(me, "username", None), phone)

        login_state.pop(user.id, None)
        userbot_clients[user.id] = client
        await attach_handlers(client, user.id)

        await message.answer(
            "✅ Аккаунт привязан. Мониторинг активен.\n"
            f"@{escape(getattr(me, 'username', '') or '')} [{me.id}]"
        )
        return

    # ---- Шаг 3: 2FA пароль ----
    if stage == "password":
        password = (message.text or "").strip()
        phone = state["phone"]
        client: TelegramClient = state["client"]

        try:
            await client.sign_in(password=password)
        except PasswordHashInvalidError:
            await message.answer("Неверный пароль. Попробуйте ещё раз.")
            return
        except Exception as e:
            await message.answer(f"Ошибка входа: {e}")
            return

        me = await client.get_me()
        await save_binding(user.id, me.id, getattr(me, "username", None), phone)

        login_state.pop(user.id, None)
        userbot_clients[user.id] = client
        await attach_handlers(client, user.id)

        await message.answer(
            "✅ Аккаунт привязан. Мониторинг активен.\n"
            f"@{escape(getattr(me, 'username', '') or '')} [{me.id}]"
        )
        return


async def attach_handlers(client: TelegramClient, owner_user_id: int) -> None:
    """Вешает обработчики на уже авторизованный клиент (после входа)."""

    @client.on(events.NewMessage())
    async def on_new(event: events.NewMessage.Event) -> None:
        try:
            msg: TLMessage = event.message
            chat_id = msg.chat_id
            message_id = msg.id
            sender = await msg.get_sender()
            sender_id = getattr(sender, "id", None)
            sender_username = getattr(sender, "username", None)
            sender_name = (
                getattr(sender, "first_name", None)
                or getattr(sender, "title", None)
                or "Неизвестный"
            )
            ctype, text = content_of_tl(msg)
            await save_message(
                owner_user_id, chat_id, message_id,
                sender_id, sender_username, sender_name,
                ctype, text,
            )
        except Exception as e:
            logging.error("on_new %s: %s", owner_user_id, e)

    @client.on(events.MessageEdited())
    async def on_edit(event: events.MessageEdited.Event) -> None:
        try:
            msg: TLMessage = event.message
            chat_id = msg.chat_id
            message_id = msg.id
            sender = await msg.get_sender()
            sender_id = getattr(sender, "id", None)
            sender_username = getattr(sender, "username", None)
            sender_name = (
                getattr(sender, "first_name", None)
                or getattr(sender, "title", None)
                or "Неизвестный"
            )
            _, new_text = content_of_tl(msg)

            old_row = await get_message(owner_user_id, chat_id, message_id)
            old_text = old_row["text"] if old_row else None

            if old_row is None:
                await save_message(
                    owner_user_id, chat_id, message_id,
                    sender_id, sender_username, sender_name,
                    "text", new_text,
                )
            await update_on_edit(owner_user_id, chat_id, message_id, old_text, new_text)

            await send_edit_notification(
                owner_user_id, sender_id, sender_name, sender_username,
                old_text, new_text,
            )
        except Exception as e:
            logging.error("on_edit %s: %s", owner_user_id, e)

    @client.on(events.MessageDeleted())
    async def on_delete(event: events.MessageDeleted.Event) -> None:
        try:
            chat_id = event.chat_id
            for msg_id in event.deleted_ids:
                row = await get_message(owner_user_id, chat_id or 0, msg_id) if chat_id else None
                if row is None and chat_id is None:
                    row = await find_recent_message_by_id(owner_user_id, msg_id)

                if row:
                    await send_delete_notification(
                        owner_user_id,
                        row.get("sender_id"),
                        row.get("sender_name"),
                        row.get("sender_username"),
                        row.get("text"),
                    )
                    await delete_from_db(owner_user_id, row["chat_id"], msg_id)
                else:
                    await send_delete_notification(owner_user_id, None, None, None, None)
        except Exception as e:
            logging.error("on_delete %s: %s", owner_user_id, e)

    logging.info("Обработчики повешены для owner_user_id=%s", owner_user_id)


# =============================================================================
#                               MAIN
# =============================================================================

async def main() -> None:
    await init_db()

    # Поднимаем сохранённые сессии (если есть)
    for b in await all_bindings():
        try:
            await start_userbot(b["owner_user_id"])
        except Exception as e:
            logging.error("Не удалось поднять сессию %s: %s", b["owner_user_id"], e)

    logging.info("Запуск polling...")
    await dp.start_polling(bot, allowed_updates=["message", "edited_message"])


if __name__ == "__main__":
    asyncio.run(main())
