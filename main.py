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
    Message,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "8186302179"))

PHOTOS_DIR = Path(os.getenv("PHOTOS_DIR", "photos"))
PHOTOS_DIR.mkdir(parents=True, exist_ok=True)

STORAGE_FILE = Path(os.getenv("STORAGE_FILE", "storage.json"))

dp = Dispatcher()

# Кэш сообщений в памяти: (chat_id, message_id) -> (text, user_info)
messages_cache: dict[tuple[int, int], tuple[str, str]] = {}

# Постоянное хранилище (сохраняется на диск)
# {
#   "messages": { "chat_id:message_id": {"text": ..., "user": ..., "time": ...} },
#   "photos": [ {"chat_id":..., "message_id":..., "file_id":..., "file_unique_id":..., "user":..., "caption":..., "time":...} ]
# }
storage: dict = {"messages": {}, "photos": []}


def load_storage() -> None:
    global storage
    if STORAGE_FILE.exists():
        try:
            with STORAGE_FILE.open("r", encoding="utf-8") as f:
                storage = json.load(f)
            storage.setdefault("messages", {})
            storage.setdefault("photos", [])
            logging.info(
                "Загружено из storage.json: сообщений=%s, фото=%s",
                len(storage["messages"]),
                len(storage["photos"]),
            )
        except Exception as e:
            logging.error("Ошибка чтения storage.json: %s", e)


def save_storage() -> None:
    try:
        with STORAGE_FILE.open("w", encoding="utf-8") as f:
            json.dump(storage, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error("Ошибка записи storage.json: %s", e)


def format_user(msg: Message) -> str:
    if not msg.from_user:
        return "Неизвестный пользователь"
    name = msg.from_user.full_name
    username = f"@{msg.from_user.username}" if msg.from_user.username else "без username"
    return f"{name} ({username}) [{msg.from_user.id}]"


async def notify_admin(bot: Bot, text: str, photo_file_id: str | None = None) -> None:
    try:
        await bot.send_message(ADMIN_ID, text)
        if photo_file_id:
            await bot.send_photo(ADMIN_ID, photo_file_id, caption="📷 Сохранённое фото")
        logging.info("Уведомление отправлено админу %s", ADMIN_ID)
    except Exception as e:
        logging.error("Не удалось отправить уведомление админу %s: %s", ADMIN_ID, e)


@dp.message(CommandStart())
async def handle_start(message: Message) -> None:
    user_info = format_user(message)
    logging.info(
        "/start от %s | chat_id=%s | user_id=%s",
        user_info,
        message.chat.id,
        message.from_user.id if message.from_user else None,
    )
    await message.answer(
        "Бот запущен.\n"
        "Отслеживаю удалённые, изменённые сообщения и фото.\n"
        "Команда /photos — показать сохранённые фото."
    )


@dp.message(Command("photos"))
async def handle_photos(message: Message, bot: Bot) -> None:
    if message.from_user and message.from_user.id != ADMIN_ID:
        return
    photos = storage.get("photos", [])
    if not photos:
        await message.answer("Сохранённых фото пока нет.")
        return
    await message.answer(f"Сохранено фото: {len(photos)}. Показываю последние 10...")
    for p in photos[-10:]:
        caption = (
            f"msg_id={p.get('message_id')} | чат={p.get('chat_id')}\n"
            f"от: {p.get('user')}\n"
            f"подпись: {p.get('caption') or '(нет)'}\n"
            f"время: {p.get('time')}"
        )
        try:
            await message.answer_photo(p["file_id"], caption=caption)
        except Exception as e:
            logging.error("Не удалось отправить сохранённое фото: %s", e)


@dp.business_connection()
async def on_business_connection(connection: BusinessConnection) -> None:
    logging.info(
        "BUSINESS CONNECTION: id=%s | user_id=%s | is_enabled=%s",
        connection.id,
        connection.user.id,
        connection.is_enabled,
    )


# ---------- СОХРАНЕНИЕ ТЕКСТА ----------

@dp.message(F.text)
@dp.business_message(F.text)
async def save_text_message(message: Message) -> None:
    if not message.text:
        return

    user_info = format_user(message)
    key = (message.chat.id, message.message_id)
    messages_cache[key] = (message.text, user_info)

    if len(messages_cache) > 5000:
        oldest_key = next(iter(messages_cache))
        messages_cache.pop(oldest_key, None)

    # Постоянное сохранение
    storage["messages"][f"{message.chat.id}:{message.message_id}"] = {
        "text": message.text,
        "user": user_info,
        "chat_id": message.chat.id,
        "message_id": message.message_id,
        "time": datetime.utcnow().isoformat(timespec="seconds") + "Z",
    }
    save_storage()

    logging.info(
        "[Бизнес/Чат] Чат %s (%s) | %s | msg_id=%s: %s",
        message.chat.id,
        message.chat.type,
        user_info,
        message.message_id,
        message.text,
    )


# ---------- СОХРАНЕНИЕ ФОТО ----------

@dp.message(F.photo)
@dp.business_message(F.photo)
async def save_photo_message(message: Message, bot: Bot) -> None:
    if not message.photo:
        return

    user_info = format_user(message)
    photo = message.photo[-1]  # самый большой размер
    file_id = photo.file_id
    file_unique = photo.file_unique_id
    caption = message.caption or "(без подписи)"
    now = datetime.utcnow().isoformat(timespec="seconds") + "Z"

    # 1. Сохраняем в постоянное хранилище (file_id живёт в Telegram)
    storage["photos"].append(
        {
            "chat_id": message.chat.id,
            "message_id": message.message_id,
            "file_id": file_id,
            "file_unique_id": file_unique,
            "user": user_info,
            "caption": caption,
            "time": now,
        }
    )
    save_storage()

    # 2. Пытаемся скачать файл локально (на случай, если file_id протухнет)
    filename = f"{message.chat.id}_{message.message_id}_{file_unique}.jpg"
    path = PHOTOS_DIR / filename
    saved_local = False
    try:
        file = await bot.get_file(file_id)
        await bot.download_file(file.file_path, destination=path)
        saved_local = True
    except Exception as e:
        logging.error("Не удалось скачать фото %s: %s", file_id, e)

    # 3. Кэш для удаления
    messages_cache[(message.chat.id, message.message_id)] = (
        f"[ФОТО] {message.caption or ''}".strip(),
        user_info,
    )

    logging.info(
        "[ФОТО] Чат %s (%s) | %s | msg_id=%s | file_id=%s | saved_local=%s",
        message.chat.id,
        message.chat.type,
        user_info,
        message.message_id,
        file_id,
        saved_local,
    )

    await notify_admin(
        bot,
        f"📷 Получено фото\n"
        f"Чат: {message.chat.id}\n"
        f"От: {user_info}\n"
        f"msg_id: {message.message_id}\n"
        f"Подпись: {caption}\n"
        f"Локально: {'да' if saved_local else 'нет'} | file_id сохранён",
        photo_file_id=file_id,
    )


# ---------- РЕДАКТИРОВАНИЕ ----------

@dp.edited_message(F.text)
@dp.edited_business_message(F.text)
async def on_edited_text(message: Message, bot: Bot) -> None:
    user_info = format_user(message)
    key = (message.chat.id, message.message_id)
    old = messages_cache.get(key)
    old_text = old[0] if old else "(не было в кэше)"

    messages_cache[key] = (message.text or "", user_info)

    storage["messages"][f"{message.chat.id}:{message.message_id}"] = {
        "text": message.text or "",
        "user": user_info,
        "chat_id": message.chat.id,
        "message_id": message.message_id,
        "time": datetime.utcnow().isoformat(timespec="seconds") + "Z",
    }
    save_storage()

    logging.warning(
        "РЕДАКТИРОВАНО в чате %s | %s | msg_id=%s | было: %s | стало: %s",
        message.chat.id,
        user_info,
        message.message_id,
        old_text,
        message.text,
    )

    await notify_admin(
        bot,
        f"✏️ Сообщение отредактировано\n"
        f"Чат: {message.chat.id}\n"
        f"От: {user_info}\n"
        f"msg_id: {message.message_id}\n"
        f"Было: {old_text}\n"
        f"Стало: {message.text}",
    )


# ---------- УДАЛЕНИЕ ----------

@dp.deleted_business_messages()
async def on_deleted_business_messages(
    business_deleted: BusinessMessagesDeleted,
    bot: Bot,
) -> None:
    logging.info(
        "Получено событие удаления: conn=%s | chat_id=%s | message_ids=%s",
        business_deleted.business_connection_id,
        business_deleted.chat.id,
        business_deleted.message_ids,
    )

    lines = [f"🗑 Удалено сообщение в чате {business_deleted.chat.id}:"]
    for msg_id in business_deleted.message_ids:
        key = (business_deleted.chat.id, msg_id)
        cached = messages_cache.pop(key, None)
        stored = storage["messages"].get(f"{business_deleted.chat.id}:{msg_id}")
        if cached:
            text, user_info = cached
            lines.append(f"• {user_info} | msg_id={msg_id}\n  {text}")
            logging.warning(
                "УДАЛЕНО в чате %s | %s | msg_id=%s: %s",
                business_deleted.chat.id,
                user_info,
                msg_id,
                text,
            )
        elif stored:
            lines.append(f"• {stored['user']} | msg_id={msg_id}\n  {stored['text']}")
            logging.warning(
                "УДАЛЕНО (из storage) в чате %s | %s | msg_id=%s: %s",
                business_deleted.chat.id,
                stored["user"],
                msg_id,
                stored["text"],
            )
        else:
            lines.append(f"• msg_id={msg_id} (не было в кэше и storage)")
            logging.warning(
                "УДАЛЕНО в чате %s | msg_id=%s (не было в кэше и storage)",
                business_deleted.chat.id,
                msg_id,
            )

    await notify_admin(bot, "\n".join(lines))


async def main() -> None:
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN is not set")

    load_storage()
    bot = Bot(token=TOKEN)
    logging.info(
        "Запуск polling... ADMIN_ID=%s | STORAGE_FILE=%s",
        ADMIN_ID,
        STORAGE_FILE.resolve(),
    )

    allowed_updates = [
        "message",
        "edited_message",
        "business_connection",
        "business_message",
        "edited_business_message",
        "deleted_business_messages",
    ]
    logging.info("allowed_updates: %s", allowed_updates)

    await dp.start_polling(bot, allowed_updates=allowed_updates)


if __name__ == "__main__":
    asyncio.run(main())
