import asyncio
import html
import logging
import os
import sqlite3
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message
from telethon import TelegramClient, events

# === НАСТРОЙКИ (подставь свои значения или задай через переменные окружения) ===
API_ID = int(os.environ.get("API_ID", "12345678"))
API_HASH = os.environ.get("API_HASH", "0123456789abcdef0123456789abcdef")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "8186302179"))
SESSION_NAME = os.environ.get("SESSION_NAME", "my_account_session")
DB_PATH = os.environ.get("DB_PATH", "messages.db")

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

    def get_message(self, chat_id: int, message_id: int) -> sqlite3.Row | None:
        cur = self.conn.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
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
                    (new_text, sender_id, sender_username, sender_name, chat_id, message_id),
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

    def delete_message(self, chat_id: int, message_id: int) -> sqlite3.Row | None:
        row = self.get_message(chat_id, message_id)
        if row:
            with self.conn:
                self.conn.execute(
                    "DELETE FROM messages WHERE chat_id = ? AND message_id = ?",
                    (chat_id, message_id),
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
    if msg.raw_text:
        return msg.raw_text
    if getattr(msg, "media", None):
        return f"[{msg.media.__class__.__name__}]"
    return "[Пустое сообщение]"


async def notify_admin(bot: Bot, text: str) -> None:
    try:
        await bot.send_message(chat_id=ADMIN_ID, text=text, parse_mode="HTML")
    except Exception as exc:
        logger.error("Не удалось отправить уведомление админу %s: %s", ADMIN_ID, exc)


async def main() -> None:
    db = MessageDatabase(DB_PATH)
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    client = TelegramClient(SESSION_NAME, API_ID, API_HASH)

    @dp.message(CommandStart())
    async def cmd_start(message: Message) -> None:
        user = message.from_user
        uname = f"@{user.username}" if user and user.username else "без username"
        uid = user.id if user else "unknown"
        full_name = html.escape(user.full_name if user else "Пользователь")

        if user and user.id == ADMIN_ID:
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

    @dp.message(F.from_user.id == ADMIN_ID)
    async def admin_other_messages(message: Message) -> None:
        await message.answer("Бот активен и ждёт события от твоего аккаунта.")

    @client.on(events.NewMessage(incoming=True))
    async def on_new_message(event: events.NewMessage.Event) -> None:
        msg = event.message
        chat_id = event.chat_id
        if chat_id is None:
            return

        sender = await event.get_sender()
        sender_id = getattr(sender, "id", None)
        sender_username = getattr(sender, "username", None)
        first_name = getattr(sender, "first_name", "") or ""
        last_name = getattr(sender, "last_name", "") or ""
        sender_name = (
            f"{first_name} {last_name}".strip()
            or getattr(sender, "title", None)
            or "Неизвестно"
        )
        text = extract_message_text(msg)

        db.save_message(
            chat_id=chat_id,
            message_id=msg.id,
            sender_id=sender_id,
            sender_username=sender_username,
            sender_name=sender_name,
            text=text,
        )

    @client.on(events.MessageEdited(incoming=True))
    async def on_message_edited(event: events.MessageEdited.Event) -> None:
        msg = event.message
        chat_id = event.chat_id
        if chat_id is None:
            return

        sender = await event.get_sender()
        sender_id = getattr(sender, "id", None)
        sender_username = getattr(sender, "username", None)
        first_name = getattr(sender, "first_name", "") or ""
        last_name = getattr(sender, "last_name", "") or ""
        sender_name = (
            f"{first_name} {last_name}".strip()
            or getattr(sender, "title", None)
            or "Неизвестно"
        )

        new_text = extract_message_text(msg)
        old_row = db.get_message(chat_id, msg.id)

        if old_row:
            old_text = old_row["text"] or ""
            eff_sender_id = old_row["sender_id"] or sender_id
            eff_username = old_row["sender_username"] or sender_username
            eff_name = old_row["sender_name"] or sender_name
        else:
            old_text = "[Исходный текст не найден в базе]"
            eff_sender_id = sender_id
            eff_username = sender_username
            eff_name = sender_name

        if old_text == new_text:
            return

        db.update_message_text(
            chat_id=chat_id,
            message_id=msg.id,
            old_text=old_text,
            new_text=new_text,
            sender_id=eff_sender_id,
            sender_username=eff_username,
            sender_name=eff_name,
        )

        header = format_sender_header(eff_username, eff_name, eff_sender_id)
        safe_old = html.escape(old_text)
        safe_new = html.escape(new_text)

        notification = (
            f"{header} изменил(а) сообщение:\n\n"
            f"<b>Old:</b>\n"
            f"<code>| {safe_old} ”</code>\n\n"
            f"<b>New:</b>\n"
            f"<code>| {safe_new} ”</code>"
        )
        await notify_admin(bot, notification)

    @client.on(events.MessageDeleted())
    async def on_message_deleted(event: events.MessageDeleted.Event) -> None:
        chat_id = event.chat_id
        for msg_id in event.deleted_ids:
            if chat_id is not None:
                deleted_row = db.delete_message(chat_id, msg_id)
            else:
                cur = db.conn.execute(
                    "SELECT * FROM messages WHERE message_id = ? ORDER BY created_at DESC LIMIT 1",
                    (msg_id,),
                )
                deleted_row = cur.fetchone()
                if deleted_row:
                    with db.conn:
                        db.conn.execute(
                            "DELETE FROM messages WHERE chat_id = ? AND message_id = ?",
                            (deleted_row["chat_id"], msg_id),
                        )

            if not deleted_row:
                continue

            header = format_sender_header(
                deleted_row["sender_username"],
                deleted_row["sender_name"],
                deleted_row["sender_id"],
            )
            safe_text = html.escape(deleted_row["text"] or "")

            notification = (
                f"{header} удалил(а) сообщение:\n\n"
                f"<code>| {safe_text} ”</code>"
            )
            await notify_admin(bot, notification)

    try:
        await client.start()
        logger.info("Telethon-клиент запущен.")
        polling_task = asyncio.create_task(dp.start_polling(bot))
        client_task = asyncio.create_task(client.run_until_disconnected())
        await asyncio.gather(polling_task, client_task)
    finally:
        db.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Остановлено пользователем.")
