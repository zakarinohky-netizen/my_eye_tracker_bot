import asyncio
import json
import logging
import os
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BusinessConnection,
    BusinessMessagesDeleted,
    FSInputFile,
    Message,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "8186302179"))

TEMP_DIR = Path(os.getenv("PHOTOS_DIR", "photos"))
TEMP_DIR.mkdir(parents=True, exist_ok=True)

SAVED_DIR = Path(os.getenv("SAVED_PHOTOS_DIR", "saved_photos"))
SAVED_DIR.mkdir(parents=True, exist_ok=True)

STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))

dp = Dispatcher()

started_users: set[int] = set()
business_owners: dict[str, int] = {}
started_owner_override: dict[str, int] = {}
chat_owners: dict[int, int] = {}

# Кэш: (chat_id, msg_id) -> {"text": str, "user": str, "user_id": int, "photo": str|None, "view_once": bool}
messages_cache: dict[tuple[int, int], dict] = {}

pending_photos: dict[tuple[int, int], str] = {}
pending_meta: dict[tuple[int, int], dict] = {}
saved_photos: list[dict] = []


def load_state() -> None:
    global started_users, business_owners, started_owner_override, chat_owners, saved_photos
    if not STATE_FILE.exists():
        return
    try:
        with STATE_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
        started_users = set(int(x) for x in data.get("started_users", []))
        business_owners = {k: int(v) for k, v in data.get("business_owners", {}).items()}
        started_owner_override = {k: int(v) for k, v in data.get("override", {}).items()}
        chat_owners = {int(k): int(v) for k, v in data.get("chat_owners", {}).items()}
        saved_photos = data.get("saved_photos", [])
    except Exception as e:
        logging.error("Ошибка чтения state.json: %s", e)


def save_state() -> None:
    try:
        with STATE_FILE.open("w", encoding="utf-8") as f:
            json.dump(
                {
                    "started_users": list(started_users),
                    "business_owners": business_owners,
                    "override": started_owner_override,
                    "chat_owners": {str(k): v for k, v in chat_owners.items()},
                    "saved_photos": saved_photos,
                },
                f,
                ensure_ascii=False,
                indent=2,
            )
    except Exception as e:
        logging.error("Ошибка записи state.json: %s", e)


def escape_html(s: str | None) -> str:
    if not s:
        return ""
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def format_user_html(msg: Message) -> str:
    """Как на скриншоте: Имя (@username) [id]"""
    if not msg.from_user:
        return "Неизвестный пользователь"
    name = escape_html(msg.from_user.full_name)
    uid = msg.from_user.id
    username = msg.from_user.username
    if username:
        return f"{name} (@{escape_html(username)}) [{uid}]"
    return f"{name} [id:{uid}]"


def format_user_from_cache(info: dict) -> str:
    name = escape_html(info.get("name") or "Неизвестный пользователь")
    username = info.get("username")
    uid = info.get("user_id")
    if username:
        return f"{name} (@{escape_html(username)}) [{uid}]"
    return f"{name} [{uid}]"


def resolve_recipient(conn_id: str | None, chat_id: int | None = None) -> int:
    if conn_id and conn_id in started_owner_override:
        return started_owner_override[conn_id]
    if chat_id is not None and chat_id in chat_owners:
        return chat_owners[chat_id]
    if conn_id and conn_id in business_owners:
        return business_owners[conn_id]
    if started_users:
        return next(iter(started_users))
    return ADMIN_ID


async def send_photo_notice(bot: Bot, user_id: int, text: str, photo: Path) -> int | None:
    try:
        sent = await bot.send_document(
            user_id,
            FSInputFile(photo),
            caption=text,
            parse_mode="HTML",
        )
        return sent.message_id
    except Exception as e:
        logging.error("Ошибка отправки фото %s: %s", user_id, e)
        return None


async def notify_user(bot: Bot, user_id: int, text: str, photo: Path | None = None) -> int | None:
    try:
        if photo and photo.exists():
            sent = await bot.send_document(
                user_id,
                FSInputFile(photo),
                caption=text,
                parse_mode="HTML",
            )
            return sent.message_id
        await bot.send_message(user_id, text, parse_mode="HTML")
    except Exception as e:
        logging.error("Не удалось отправить %s: %s", user_id, e)
    return None


@dp.message(CommandStart())
async def handle_start(message: Message) -> None:
    if not message.from_user:
        return
    uid = message.from_user.id
    started_users.add(uid)
    for conn_id in list(business_owners.keys()):
        started_owner_override[conn_id] = uid
    save_state()
    await message.answer(
        "Бот запущен.\n"
        "• Удалённые/изменённые сообщения приходят автоматически.\n"
        "• Фото (включая одноразовые) приходят временно.\n"
        "• Ответьте (Reply) на фото — сохранится навсегда.\n"
        "• /saved — ваши сохранённые фото."
    )


@dp.message(Command("saved"))
async def handle_saved(message: Message) -> None:
    if not message.from_user:
        return
    uid = message.from_user.id
    mine = [p for p in saved_photos if p.get("owner_id") == uid]
    if not mine:
        await message.answer("У вас пока нет сохранённых фото.")
        return
    for item in mine[-10:]:
        p = Path(item["path"])
        if p.exists():
            await message.answer_document(
                FSInputFile(p),
                caption=f"msg_id={item.get('msg_id')} | чат={item.get('chat_id')}",
            )


@dp.business_connection()
async def on_business_connection(connection: BusinessConnection) -> None:
    business_owners[connection.id] = connection.user.id
    if connection.id not in started_owner_override and started_users:
        started_owner_override[connection.id] = next(iter(started_users))
    save_state()
    logging.info(
        "BUSINESS CONNECTION: id=%s owner=%s enabled=%s",
        connection.id,
        connection.user.id,
        connection.is_enabled,
    )


# ---------- ЛОВИМ ВСЁ ----------

def build_cache_entry(message: Message, photo_path: str | None = None) -> dict:
    fu = message.from_user
    return {
        "text": message.text or message.caption or "",
        "name": fu.full_name if fu else "Неизвестный пользователь",
        "username": fu.username if fu else None,
        "user_id": fu.id if fu else 0,
        "photo": photo_path,
        "view_once": bool(getattr(message, "has_media_spoiler", False)),
        "content_type": message.content_type,
    }


@dp.business_message()
async def on_any_business_message(message: Message, bot: Bot) -> None:
    conn_id = getattr(message, "business_connection_id", None)
    recipient = resolve_recipient(conn_id, message.chat.id)
    chat_owners[message.chat.id] = recipient
    save_state()

    photo_path_str = None
    if message.photo:
        photo = message.photo[-1]
        unique = photo.file_unique_id
        filename = f"{message.chat.id}_{message.message_id}_{unique}.jpg"
        path = TEMP_DIR / filename
        try:
            file = await bot.get_file(photo.file_id)
            await bot.download_file(file.file_path, destination=path)
            photo_path_str = str(path)
        except Exception as e:
            logging.error("Ошибка скачивания фото: %s", e)

    entry = build_cache_entry(message, photo_path_str)
    key = (message.chat.id, message.message_id)
    messages_cache[key] = entry
    if len(messages_cache) > 5000:
        oldest = next(iter(messages_cache))
        messages_cache.pop(oldest, None)

    # Если фото — отправляем получателю
    if message.photo and photo_path_str:
        path = Path(photo_path_str)
        info = format_user_html(message)
        caption = escape_html(message.caption or "")
        text = (
            f"{info} отправил(а) фото:\n"
            f"<blockquote>{caption or 'без подписи'}</blockquote>"
            if caption
            else f"{info} отправил(а) фото"
        )
        sent_id = await send_photo_notice(bot, recipient, text, path)
        if sent_id:
            pending_photos[(recipient, sent_id)] = str(path)
            pending_meta[(recipient, sent_id)] = {
                "chat_id": message.chat.id,
                "msg_id": message.message_id,
                "user": info,
                "caption": caption,
            }


@dp.message()
async def on_any_message(message: Message, bot: Bot) -> None:
    if message.text and message.text.startswith("/"):
        return
    photo_path_str = None
    if message.photo:
        photo = message.photo[-1]
        unique = photo.file_unique_id
        filename = f"{message.chat.id}_{message.message_id}_{unique}.jpg"
        path = TEMP_DIR / filename
        try:
            file = await bot.get_file(photo.file_id)
            await bot.download_file(file.file_path, destination=path)
            photo_path_str = str(path)
        except Exception as e:
            logging.error("Ошибка скачивания фото: %s", e)
    entry = build_cache_entry(message, photo_path_str)
    messages_cache[(message.chat.id, message.message_id)] = entry
    if len(messages_cache) > 5000:
        oldest = next(iter(messages_cache))
        messages_cache.pop(oldest, None)


# ---------- REPLY = СОХРАНИТЬ ----------

@dp.message(F.reply_to_message)
async def handle_reply(message: Message, bot: Bot) -> None:
    if not message.from_user:
        return
    uid = message.from_user.id
    rid = message.reply_to_message.message_id
    path_str = pending_photos.pop((uid, rid), None)
    meta = pending_meta.pop((uid, rid), {})
    if not path_str:
        await message.answer("На это сообщение нет временного фото для сохранения.")
        return
    src = Path(path_str)
    if not src.exists():
        await message.answer("Файл уже недоступен.")
        return
    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    dest = SAVED_DIR / f"u{uid}_{ts}_{src.name}"
    try:
        src.rename(dest)
    except Exception as e:
        await message.answer(f"Ошибка сохранения: {e}")
        return
    saved_photos.append(
        {
            "owner_id": uid,
            "path": str(dest),
            "chat_id": meta.get("chat_id"),
            "msg_id": meta.get("msg_id"),
            "user": meta.get("user", ""),
            "caption": meta.get("caption", ""),
            "saved_at": ts,
            "reply_text": message.text or "",
        }
    )
    save_state()
    await message.answer(f"✅ Фото сохранено навсегда: {dest.name}")


# ---------- РЕДАКТИРОВАНИЕ (как на скриншоте) ----------

@dp.edited_message()
@dp.edited_business_message()
async def on_edited(message: Message, bot: Bot) -> None:
    conn_id = getattr(message, "business_connection_id", None)
    recipient = resolve_recipient(conn_id, message.chat.id)

    key = (message.chat.id, message.message_id)
    old_entry = messages_cache.get(key)
    old_text = old_entry["text"] if old_entry else "(не было в кэше)"

    new_entry = build_cache_entry(message, old_entry.get("photo") if old_entry else None)
    messages_cache[key] = new_entry
    chat_owners[message.chat.id] = recipient
    save_state()

    info_html = format_user_html(message)
    old_html = escape_html(old_text)
    new_html = escape_html(message.text or message.caption or "")

    text = (
        f"{info_html} изменил(а) сообщение:\n\n"
        f"Old:\n"
        f"<blockquote>{old_html or '(пусто)'}</blockquote>\n\n"
        f"New:\n"
        f"<blockquote>{new_html or '(пусто)'}</blockquote>"
    )

    await notify_user(bot, recipient, text)


# ---------- УДАЛЕНИЕ (как на скриншоте) ----------

@dp.deleted_business_messages()
async def on_deleted(business_deleted: BusinessMessagesDeleted, bot: Bot) -> None:
    conn_id = getattr(business_deleted, "business_connection_id", None)
    recipient = resolve_recipient(conn_id, business_deleted.chat.id)
    chat_owners[business_deleted.chat.id] = recipient
    save_state()

    for msg_id in business_deleted.message_ids:
        entry = messages_cache.pop((business_deleted.chat.id, msg_id), None)
        if entry:
            info_html = format_user_from_cache(entry)
            deleted_text = escape_html(entry.get("text") or "")
            block = (
                f"{info_html} удалил(а) сообщение:\n\n"
                f"<blockquote>{deleted_text or '(без текста)'}</blockquote>"
            )
            photo_str = entry.get("photo")
            if photo_str and Path(photo_str).exists():
                await send_photo_notice(bot, recipient, block, Path(photo_str))
            else:
                await notify_user(bot, recipient, block)
        else:
            await notify_user(
                bot,
                recipient,
                f"🗑 Удалено в чате {business_deleted.chat.id}:\n"
                f"• msg_id={msg_id} (не было в кэше)",
            )


async def main() -> None:
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN is not set")
    load_state()
    bot = Bot(token=TOKEN)
    logging.info("Запуск polling... started_users=%s", started_users)

    allowed_updates = [
        "message",
        "edited_message",
        "business_connection",
        "business_message",
        "edited_business_message",
        "deleted_business_messages",
    ]
    await dp.start_polling(bot, allowed_updates=allowed_updates)


if __name__ == "__main__":
    asyncio.run(main())
