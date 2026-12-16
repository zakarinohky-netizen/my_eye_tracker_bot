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

# Пользователи, нажавшие /start (им можно писать)
started_users: set[int] = set()

# Бизнес-соединения: business_connection_id -> owner user_id
business_owners: dict[str, int] = {}

# Привязка бизнес-соединения к тому, кто нажал /start (переопределяет владельца)
started_owner_override: dict[str, int] = {}

# chat_id -> recipient user_id (для удаления без conn_id)
chat_owners: dict[int, int] = {}

# Кэш текстов: (chat_id, msg_id) -> (text, user_info)
messages_cache: dict[tuple[int, int], tuple[str, str]] = {}

# Временные фото: (recipient_id, bot_message_id) -> local_path
pending_photos: dict[tuple[int, int], str] = {}
pending_meta: dict[tuple[int, int], dict] = {}

# Сохранённые фото (по owner_id)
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
        logging.info(
            "State loaded: started=%s, conns=%s, chats=%s, saved=%s",
            len(started_users),
            len(business_owners),
            len(chat_owners),
            len(saved_photos),
        )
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


def format_user(msg: Message) -> str:
    if not msg.from_user:
        return "Неизвестный пользователь"
    name = msg.from_user.full_name
    username = f"@{msg.from_user.username}" if msg.from_user.username else "без username"
    return f"{name} ({username}) [{msg.from_user.id}]"


def resolve_recipient(conn_id: str | None, chat_id: int | None = None) -> int:
    """Кому отправлять уведомление по событию из бизнес-чата."""
    if conn_id and conn_id in started_owner_override:
        return started_owner_override[conn_id]
    if chat_id is not None and chat_id in chat_owners:
        return chat_owners[chat_id]
    if conn_id and conn_id in business_owners:
        return business_owners[conn_id]
    if started_users:
        return next(iter(started_users))
    return ADMIN_ID


async def notify_user(bot: Bot, user_id: int, text: str, photo: Path | None = None) -> int | None:
    try:
        await bot.send_message(user_id, text)
        if photo and photo.exists():
            sent = await bot.send_document(
                user_id,
                FSInputFile(photo),
                caption="↩️ Ответьте (Reply) на это фото, чтобы сохранить его навсегда.",
            )
            return sent.message_id
    except Exception as e:
        logging.error("Не удалось отправить пользователю %s: %s", user_id, e)
    return None


@dp.message(CommandStart())
async def handle_start(message: Message) -> None:
    if not message.from_user:
        return
    uid = message.from_user.id
    started_users.add(uid)

    # Всё, что приходит из бизнес-чатов, направляем этому пользователю
    for conn_id in list(business_owners.keys()):
        started_owner_override[conn_id] = uid

    save_state()
    logging.info("/start от %s — назначен получателем", uid)
    await message.answer(
        "Бот запущен.\n"
        "Теперь уведомления (удалённые/изменённые сообщения и фото) приходят сюда.\n"
        "• Ответьте (Reply) на фото — оно сохранится навсегда.\n"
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
    await message.answer(f"Ваших сохранённых фото: {len(mine)}. Показываю последние 10:")
    for item in mine[-10:]:
        p = Path(item["path"])
        if p.exists():
            await message.answer_document(
                FSInputFile(p),
                caption=(
                    f"msg_id={item.get('msg_id')} | чат={item.get('chat_id')}\n"
                    f"от: {item.get('user')}\n"
                    f"подпись: {item.get('caption')}\n"
                    f"сохранено: {item.get('saved_at')}"
                ),
            )


@dp.business_connection()
async def on_business_connection(connection: BusinessConnection) -> None:
    business_owners[connection.id] = connection.user.id
    if connection.id not in started_owner_override and started_users:
        started_owner_override[connection.id] = next(iter(started_users))
    save_state()
    logging.info(
        "BUSINESS CONNECTION: id=%s | owner=%s | enabled=%s | recipient=%s",
        connection.id,
        connection.user.id,
        connection.is_enabled,
        resolve_recipient(connection.id),
    )


# ---------- ВХОДЯЩИЕ ТЕКСТОВЫЕ ----------

@dp.message(F.text)
@dp.business_message(F.text)
async def cache_text(message: Message) -> None:
    if not message.text or message.text.startswith("/"):
        return
    info = format_user(message)
    messages_cache[(message.chat.id, message.message_id)] = (message.text, info)
    if len(messages_cache) > 5000:
        oldest = next(iter(messages_cache))
        messages_cache.pop(oldest, None)


# ---------- ФОТО / ОДНОРАЗОВЫЕ ----------

@dp.message(F.photo)
@dp.business_message(F.photo)
async def save_photo(message: Message, bot: Bot) -> None:
    photo = message.photo[-1]
    file_id = photo.file_id
    unique = photo.file_unique_id
    caption = message.caption or "(без подписи)"
    view_once = bool(getattr(message, "has_media_spoiler", False))

    filename = f"{message.chat.id}_{message.message_id}_{unique}.jpg"
    path = TEMP_DIR / filename
    saved = False
    try:
        file = await bot.get_file(file_id)
        await bot.download_file(file.file_path, destination=path)
        saved = True
    except Exception as e:
        logging.error("Ошибка скачивания фото: %s", e)

    info = format_user(message)
    messages_cache[(message.chat.id, message.message_id)] = (
        f"[ФОТО{' (одноразовое)' if view_once else ''}] {message.caption or ''}".strip(),
        info,
    )

    if saved:
        conn_id = getattr(message, "business_connection_id", None)
        recipient = resolve_recipient(conn_id, message.chat.id)
        chat_owners[message.chat.id] = recipient
        save_state()
        sent_id = await notify_user(
            bot,
            recipient,
            f"📷 Получено {'одноразовое ' if view_once else ''}фото\n"
            f"Чат: {message.chat.id}\n"
            f"От: {info}\n"
            f"msg_id: {message.message_id}\n"
            f"Подпись: {caption}\n"
            f"↩️ Ответьте (Reply), чтобы сохранить.",
            photo=path,
        )
        if sent_id:
            pending_photos[(recipient, sent_id)] = str(path)
            pending_meta[(recipient, sent_id)] = {
                "chat_id": message.chat.id,
                "msg_id": message.message_id,
                "user": info,
                "caption": caption,
            }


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


# ---------- РЕДАКТИРОВАНИЕ ----------

@dp.edited_message(F.text)
@dp.edited_business_message(F.text)
async def on_edited(message: Message, bot: Bot) -> None:
    conn_id = getattr(message, "business_connection_id", None)
    recipient = resolve_recipient(conn_id, message.chat.id)
    info = format_user(message)
    key = (message.chat.id, message.message_id)
    old = messages_cache.get(key)
    old_text = old[0] if old else "(не было в кэше)"
    messages_cache[key] = (message.text or "", info)
    chat_owners[message.chat.id] = recipient
    save_state()
    await notify_user(
        bot,
        recipient,
        f"✏️ Сообщение отредактировано\n"
        f"Чат: {message.chat.id}\n"
        f"От: {info}\n"
        f"msg_id={message.message_id}\n"
        f"Было: {old_text}\n"
        f"Стало: {message.text}",
    )


# ---------- УДАЛЕНИЕ ----------

@dp.deleted_business_messages()
async def on_deleted(business_deleted: BusinessMessagesDeleted, bot: Bot) -> None:
    conn_id = getattr(business_deleted, "business_connection_id", None)
    recipient = resolve_recipient(conn_id, business_deleted.chat.id)
    chat_owners[business_deleted.chat.id] = recipient
    save_state()

    lines = [f"🗑 Удалено в чате {business_deleted.chat.id}:"]
    for msg_id in business_deleted.message_ids:
        cached = messages_cache.pop((business_deleted.chat.id, msg_id), None)
        if cached:
            lines.append(f"• {cached[1]} | msg_id={msg_id}\n  {cached[0]}")
        else:
            lines.append(f"• msg_id={msg_id} (не было в кэше)")
    await notify_user(bot, recipient, "\n".join(lines))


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
