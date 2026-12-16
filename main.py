import asyncio
import logging
import os
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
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

dp = Dispatcher()

# Кэш сообщений: (chat_id, message_id) -> (text, user_info)
messages_cache: dict[tuple[int, int], tuple[str, str]] = {}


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
            # Отправляем фото как файл-документ, чтобы не сжимать качество
            with photo_path.open("rb") as f:
                await bot.send_document(
                    ADMIN_ID,
                    f,
                    caption=f"Фото сохранено: {photo_path.name}",
                )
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
    await message.answer("Бот запущен и отслеживает удалённые, изменённые сообщения и фото.")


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

    logging.info(
        "[Бизнес/Чат] Чат %s (%s) | %s | msg_id=%s: %s",
        message.chat.id,
        message.chat.type,
        user_info,
        message.message_id,
        message.text,
    )


# ---------- СОХРАНЕНИЕ ФОТО (без просмотра содержимого) ----------

@dp.message(F.photo)
@dp.business_message(F.photo)
async def save_photo_message(message: Message, bot: Bot) -> None:
    if not message.photo:
        return

    user_info = format_user(message)
    # Берём последний (самый большой) размер фото
    photo = message.photo[-1]
    file_unique = photo.file_unique_id
    file_id = photo.file_id

    filename = f"{message.chat.id}_{message.message_id}_{file_unique}.jpg"
    path = PHOTOS_DIR / filename

    try:
        file = await bot.get_file(file_id)
        await bot.download_file(file.file_path, destination=path)
        saved = True
    except Exception as e:
        logging.error("Не удалось скачать фото %s: %s", file_id, e)
        saved = False

    # Сохраняем в кэш пометку, чтобы при удалении было понятно, что это было фото
    key = (message.chat.id, message.message_id)
    messages_cache[key] = (message.caption or "[ФОТО]", user_info)

    logging.info(
        "[ФОТО] Чат %s (%s) | %s | msg_id=%s | file_id=%s | saved=%s",
        message.chat.id,
        message.chat.type,
        user_info,
        message.message_id,
        file_id,
        saved,
    )

    caption_text = message.caption or "(без подписи)"
    await notify_admin(
        bot,
        f"📷 Получено фото\n"
        f"Чат: {message.chat.id}\n"
        f"От: {user_info}\n"
        f"msg_id: {message.message_id}\n"
        f"Подпись: {caption_text}\n"
        f"Сохранено в: {path if saved else 'НЕ сохранено'}",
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
        else:
            lines.append(f"• msg_id={msg_id} (текста не было в кэше)")
            logging.warning(
                "УДАЛЕНО в чате %s | msg_id=%s (текста не было в кэше)",
                business_deleted.chat.id,
                msg_id,
            )

    await notify_admin(bot, "\n".join(lines))


async def main() -> None:
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN is not set")

    bot = Bot(token=TOKEN)
    logging.info("Запуск polling... ADMIN_ID=%s | PHOTOS_DIR=%s", ADMIN_ID, PHOTOS_DIR.resolve())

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
