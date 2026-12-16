import asyncio
import html
import logging
import os
import sqlite3
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import Message
from telethon import TelegramClient, events
from telethon.sessions import StringSession

# === НАСТРОЙКИ (задай в Railway Variables или прямо здесь) ===
API_ID = int(os.environ.get("API_ID", "12345678"))
API_HASH = os.environ.get("API_HASH", "0123456789abcdef0123456789abcdef")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "8186302179"))
TELETHON_SESSION = os.environ.get("TELETHON_SESSION", "").strip()
SESSION_NAME = os.environ.get("SESSION_NAME", "my_account_session")
DB_PATH = os.environ.get("DB_PATH", "messages.db")
HISTORY_LIMIT_PER_DIALOG = int(os.environ.get("HISTORY_LIMIT_PER_DIALOG", "50"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)


class MessageDatabase:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._create_tables()

    def _create_tables(self) -> None:
        with self.conn:
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    sender_id INTEGER,
                    sender_username TEXT,
                    sender_name TEXT,
                    text TEXT,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (chat_id, message_id)
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS edits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    old_text TEXT,
                    new_text TEXT,
                    edited_at TEXT NOT NULL
                )
                """
            )

    def save_message_if_absent(
        self,
        chat_id: int,
        message_id: int,
        sender_id: int | None,
        sender_username: str | None,
        sender_name: str,
        text: str,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO messages (
                    chat_id, message_id, sender_id, sender_username, sender_name, text, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (chat_id, message_id, sender_id, sender_username, sender_name, text, now),
            )

    def save_message(
        self,
        chat_id: int,
        message_id: int,
        sender_id: int | None,
        sender_username: str | None,
        sender_name: str,
        text: str,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO messages (
                    chat_id, message_id, sender_id, sender_username, sender_name, text, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, message_id) DO UPDATE SET
                    sender_id = COALESCE(excluded.sender_id, messages.sender_id),
                    sender_username = COALESCE(excluded.sender_username, messages.sender_username),
                    sender_name = COALESCE(excluded.sender_name, messages.sender_name),
                    text = excluded.text
                """,
                (chat_id, message_id, sender_id, sender_username, sender_name, text, now),
            )

    def get_message(self, chat_id: int | None, message_id: int) -> sqlite3.Row | None:
        if chat_id is not None:
            cur = self.conn.execute(
                "SELECT * FROM messages WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            )
            row = cur.fetchone()
            if row:
                return row

        cur = self.conn.execute(
            "SELECT * FROM messages WHERE message_id = ? ORDER BY created_at DESC LIMIT 1",
            (message_id,),
        )
        return cur.fetchone()

    def update_message_text(
        self,
        chat_id: int,
        message_id: int,
        old_text: str,
        new_text: str,
        sender_id: int | None = None,
        sender_username: str | None = None,
        sender_name: str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO edits (chat_id, message_id, old_text, new_text, edited_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (chat_id, message_id, old_text, new_text, now),
            )
            existing = self.get_message(chat_id, message_id)
            if existing:
                self.conn.execute(
                    """
                    UPDATE messages
                    SET text = ?,
                        sender_id = COALESCE(?, sender_id),
                        sender_username = COALESCE(?, sender_username),
                        sender_name = COALESCE(?, sender_name)
                    WHERE chat_id = ? AND message_id = ?
                    """,
                    (new_text, sender_id, sender_username, sender_name, existing["chat_id"], message_id),
                )
            else:
                self.save_message(
                    chat_id=chat_id,
                    message_id=message_id,
                    sender_id=sender_id,
                    sender_username=sender_username,
                    sender_name=sender_name or "Неизвестно",
                    text=new_text,
                )

    def pop_deleted_message(self, chat_id: int | None, message_id: int) -> sqlite3.Row | None:
        row = self.get_message(chat_id, message_id)
        if row:
            with self.conn:
                self.conn.execute(
                    "DELETE FROM messages WHERE chat_id = ? AND message_id = ?",
                    (row["chat_id"], message_id),
                )
        return row

    def close(self) -> None:
        self.conn.close()


def format_sender_header(username: str | None, name: str | None, sender_id: int | None) -> str:
    clean_name = html.escape((name or "Без имени").strip())
    uname_part = f"@{html.escape(username)}" if username else "без username"
    id_part = str(sender_id) if sender_id is not None else "unknown"
    return f"<b>{uname_part}</b> ({clean_name})\n({uname_part}) [{id_part}]"


def extract_message_text(msg) -> str:
    if getattr(msg, "raw_text", None):
        return msg.raw_text
    if getattr(msg, "message", None):
        return msg.message
    if getattr(msg, "media", None):
        return f"[{msg.media.__class__.__name__}]"
    return "[Пустое сообщение]"


def extract_entity_name(entity) -> tuple[int | None, str | None, str]:
    if not entity:
        return None, None, "Неизвестно"
    ent_id = getattr(entity, "id", None)
    username = getattr(entity, "username", None)
    first_name = getattr(entity, "first_name", "") or ""
    last_name = getattr(entity, "last_name", "") or ""
    name = f"{first_name} {last_name}".strip() or getattr(entity, "title", None) or "Неизвестно"
    return ent_id, username, name


async def notify_admin(bot: Bot, text: str) -> None:
    try:
        await bot.send_message(chat_id=ADMIN_ID, text=text, parse_mode="HTML")
    except Exception as exc:
        logger.error("Ошибка отправки уведомления админу %s: %s", ADMIN_ID, exc)


async def warmup_history(client: TelegramClient, db: MessageDatabase, limit: int) -> None:
    if limit <= 0:
        return
    loaded = 0
    async for dialog in client.iter_dialogs(limit=30):
        chat_id = dialog.id
        if chat_id is None:
            continue
        try:
            async for msg in client.iter_messages(dialog.entity, limit=limit):
                sender = await msg.get_sender()
                s_id, s_uname, s_name = extract_entity_name(sender)
                db.save_message_if_absent(
                    chat_id=chat_id,
                    message_id=msg.id,
                    sender_id=s_id,
                    sender_username=s_uname,
                    sender_name=s_name,
                    text=extract_message_text(msg),
                )
                loaded += 1
        except Exception as exc:
            logger.warning("Не удалось прогреть историю чата %s: %s", chat_id, exc)
    logger.info("Прогрев истории завершён, обработано записей: %s", loaded)


async def run_bot_polling(bot: Bot, dp: Dispatcher) -> None:
    while True:
        try:
            logger.info("Запуск polling бота...")
            await dp.start_polling(bot, handle_signals=False)
            break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Сбой polling бота: %s. Повтор через 5 сек...", exc)
            await asyncio.sleep(5)


def build_telethon_client() -> TelegramClient:
    if TELETHON_SESSION:
        return TelegramClient(StringSession(TELETHON_SESSION), API_ID, API_HASH)
    return TelegramClient(SESSION_NAME, API_ID, API_HASH)


async def main() -> None:
    db = MessageDatabase(DB_PATH)
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    client = build_telethon_client()

    @dp.message(CommandStart())
    async def cmd_start(message: Message) -> None:
        user = message.from_user
        uid = user.id if user else None
        uname = f"@{user.username}" if user and user.username else "без username"
        full_name = html.escape(user.full_name if user else "Пользователь")
        logger.info("Получен /start от user_id=%s (%s)", uid, uname)

        if uid == ADMIN_ID:
            await message.answer(
                "Мониторинг активен. Уведомления об изменениях и удалениях приходят сюда."
            )
            await notify_admin(
                bot,
                "🟢 Вы нажали <b>/start</b>. Мониторинг вашего аккаунта активен.",
            )
        else:
            await message.answer("Бот работает.")
            await notify_admin(
                bot,
                f"🔔 Нажали <b>/start</b>: {full_name} ({uname}) [<code>{uid}</code>]",
            )

    @client.on(events.NewMessage(incoming=True))
    async def on_new_message(event: events.NewMessage.Event) -> None:
        msg = event.message
        chat_id = event.chat_id
        if chat_id is None:
            return
        sender = await event.get_sender()
        s_id, s_uname, s_name = extract_entity_name(sender)
        db.save_message(
            chat_id=chat_id,
            message_id=msg.id,
            sender_id=s_id,
            sender_username=s_uname,
            sender_name=s_name,
            text=extract_message_text(msg),
        )

    @client.on(events.MessageEdited(incoming=True))
    async def on_message_edited(event: events.MessageEdited.Event) -> None:
        msg = event.message
        chat_id = event.chat_id
        if chat_id is None:
            return

        sender = await event.get_sender()
        s_id, s_uname, s_name = extract_entity_name(sender)
        new_text = extract_message_text(msg)
        old_row = db.get_message(chat_id, msg.id)

        if old_row:
            old_text = old_row["text"] or ""
            eff_id = old_row["sender_id"] or s_id
            eff_uname = old_row["sender_username"] or s_uname
            eff_name = old_row["sender_name"] or s_name
        else:
            old_text = "[Исходный текст не найден в базе]"
            eff_id, eff_uname, eff_name = s_id, s_uname, s_name

        if old_text == new_text:
            return

        db.update_message_text(
            chat_id=chat_id,
            message_id=msg.id,
            old_text=old_text,
            new_text=new_text,
            sender_id=eff_id,
            sender_username=eff_uname,
            sender_name=eff_name,
        )

        header = format_sender_header(eff_uname, eff_name, eff_id)
        notification = (
            f"{header} изменил(а) сообщение:\n\n"
            f"<b>Old:</b>\n"
            f"<code>| {html.escape(old_text)} ”</code>\n\n"
            f"<b>New:</b>\n"
            f"<code>| {html.escape(new_text)} ”</code>"
        )
        await notify_admin(bot, notification)

    @client.on(events.MessageDeleted())
    async def on_message_deleted(event: events.MessageDeleted.Event) -> None:
        chat_id = event.chat_id
        for msg_id in event.deleted_ids:
            deleted_row = db.pop_deleted_message(chat_id, msg_id)
            if deleted_row:
                header = format_sender_header(
                    deleted_row["sender_username"],
                    deleted_row["sender_name"],
                    deleted_row["sender_id"],
                )
                text_out = deleted_row["text"] or ""
                notification = (
                    f"{header} удалил(а) сообщение:\n\n"
                    f"<code>| {html.escape(text_out)} ”</code>"
                )
            else:
                chat_label = chat_id if chat_id is not None else "unknown"
                notification = (
                    f"🗑 Удалено сообщение в чате <code>{chat_label}</code>:\n"
                    f"• <code>msg_id={msg_id}</code> (текста не было в базе)"
                )
            await notify_admin(bot, notification)

    bot_task: asyncio.Task | None = None
    try:
        bot_info = await bot.get_me()
        logger.info("Бот авторизован: @%s (id=%s)", bot_info.username, bot_info.id)
        bot_task = asyncio.create_task(run_bot_polling(bot, dp))

        if not TELETHON_SESSION:
            logger.warning(
                "TELETHON_SESSION не задан: на Railway интерактивный ввод телефона/кода недоступен."
            )
        await client.start()
        logger.info("Telethon-клиент запущен.")
        await warmup_history(client, db, HISTORY_LIMIT_PER_DIALOG)
        await client.run_until_disconnected()
    finally:
        if bot_task:
            bot_task.cancel()
            await asyncio.gather(bot_task, return_exceptions=True)
        await dp.stop_polling()
        db.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Остановлено пользователем.")
    
