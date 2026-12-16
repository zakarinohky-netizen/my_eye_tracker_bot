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

PHOTOS_DIR = Path(os.getenv("PHOTOS_DIR", "photos"))
PHOTOS_DIR.mkdir(parents=True, exist_ok=True)

STORAGE_FILE = Path(os.getenv("STORAGE_FILE", "storage.json"))

dp = Dispatcher()

messages_cache: dict[tuple[int, int], tuple[str, str]] = {}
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
                "Загружено: сообщений=%s, фото=%s",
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


async def notify_admin(bot: Bot, text: str, photo_path: Path | None = None) -> None:
    try:
        await bot.send_message(ADMIN_ID, text)
        if photo_path and photo_path.exists():
            # Отправляем как документ — не сжимается и открывается полностью
            await bot.send_document(
                ADMIN_ID,
                FSInputFile(photo_path),
                caption=f"📷 {photo_path.name}",
            )
        logging.info("Уведомление отправлено админу %s", ADMIN_ID)
    except Exception as e:
        logging.error("Не удалось отправить уведомление: %s", e)


@dp.message(CommandStart())
async def handle_start(message: Message) -> None:
    await message.answer(
        "Бот запущен.\n"
        "Присылаю удалённые, изменённые сообщения и фото.\n"
        "/photos — последние сохранённые фото."
    )


@dp.message(Command("photos"))
async def handle_photos(message: Message) -> None:
    if message.from_user and message.from_user.id != ADMIN_ID:
        return
    photos = storage.get("photos", [])
    if not photos:
        await message.answer("Сохранённых фото пока нет.")
        return
    await message.answer(f"Показываю последние {min(10, len(photos))} из {len(photos)} фото:")
    for p in photos[-10:]:
        path = p.get("local_path")
        if path and Path(path).exists():
            await message.answer_document(
                FSInputFile(path),
                caption=(
                    f"чат={p['chat_id']} | msg_id={p['message_id']}\n"
                    f"от: {p['user']}\n"
                    f"подпись: {p.get('caption') or '(нет)'}\n"
                    f"время: {p['time']}"
                ),
            )
        else:
            await message.answer(
                f"Фото msg_id={p['message_id']} не найдено локально."
            )


@dp.business_connection()
async def on_business_connection(connection: BusinessConnection) -> None:
    logging.info(
        "BUSINESS CONNECTION: id=%s | user_id=%s | is_enabled=%s",
        connection.id,
        connection.user.id,
        connection.is_enabled,
    )


# ---------- ТЕКСТ ----------

@dp.message(F.text)
@dp.business_message(F.text)
async def save_text_message(message: Message) -> None:
    if not message.text:
        return
    user_info = format_user(message)
    messages_cache[(message.chat.id, message.message_id)] = (message.text, user_info)
    storage["messages"][f"{message.chat.id}:{message.message_id}"] = {
        "text": message.text,
        "user": user_info,
        "chat_id": message.chat.id,
        "message_id": message.message_id,
        "time": datetime.utcnow().isoformat(timespec="seconds") + "Z",
    }
    save_storage()


# ---------- ФОТО (включая "бомбочку"/view-once) ----------

@dp.message(F.photo)
@dp.business_message(F.photo)
async def save_photo_message(message: Message, bot: Bot) -> None:
    if not message.photo:
        return

    user_info = format_user(message)
    photo = message.photo[-1]  # максимальный размер
    file_id = photo.file_id
    file_unique = photo.file_unique_id
    caption = message.caption or "(без подписи)"
    now = datetime.utcnow().isoformat(timespec="seconds") + "Z"

    # Скачиваем СРАЗУ — у business-фото file_id может истечь
    filename = f"{message.chat.id}_{message.message_id}_{file_unique}.jpg"
    path = PHOTOS_DIR / filename
    saved = False
    try:
        file = await bot.get_file(file_id)
        await bot.download_file(file.file_path, destination=path)
        saved = True
        logging.info("Фото скачано: %s", path)
    except Exception as e:
        logging.error("Не удалось скачать фото %s: %s", file_id, e)

    storage["photos"].append(
        {
            "chat_id": message.chat.id,
            "message_id": message.message_id,
            "file_id": file_id,
            "file_unique_id": file_unique,
            "local_path": str(path) if saved else None,
            "user": user_info,
            "caption": caption,
            "time": now,
        }
    )
    save_storage()

    messages_cache[(message.chat.id, message.message_id)] = (
        f"[ФОТО] {message.caption or ''}".strip(),
        user_info,
    )

    # Отправляем админу сразу: и текст, и фото файлом
    await notify_admin(
        bot,
        f"📷 Получено фото\n"
        f"Чат: {message.chat.id}\n"
        f"От: {user_info}\n"
        f"msg_id: {message.message_id}\n"
        f"Подпись: {caption}\n"
        f"Скачано: {'да' if saved else 'НЕТ'}",
        photo_path=path if saved else None,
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

    await notify_admin(
        bot,
        f"✏️ Редактирование\n"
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
    lines = [f"🗑 Удалено в чате {business_deleted.chat.id}:"]
    for msg_id in business_deleted.message_ids:
        key = (business_deleted.chat.id, msg_id)
        cached = messages_cache.pop(key, None)
        stored = storage["messages"].get(f"{business_deleted.chat.id}:{msg_id}")
        if cached:
            text, user_info = cached
            lines.append(f"• {user_info} | msg_id={msg_id}\n  {text}")
        elif stored:
            lines.append(f"• {stored['user']} | msg_id={msg_id}\n  {stored['text']}")
        else:
            lines.append(f"• msg_id={msg_id} (нет в кэше)")
    await notify_admin(bot, "\n".join(lines))


async def main() -> None:
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN is not set")
    load_storage()
    bot = Bot(token=TOKEN)
    logging.info("Запуск... ADMIN_ID=%s | PHOTOS_DIR=%s", ADMIN_ID, PHOTOS_DIR.resolve())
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
