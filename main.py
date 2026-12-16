import asyncio
import logging
import os
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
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
            # Отправляем документом — не сжимается, открывается полностью
            await bot.send_document(
                ADMIN_ID,
                FSInputFile(photo_path),
                caption="📷 Одноразовое фото сохранено",
            )
    except Exception as e:
        logging.error("Не удалось отправить уведомление админу %s: %s", ADMIN_ID, e)


@dp.message(CommandStart())
async def handle_start(message: Message) -> None:
    await message.answer(
        "Бот запущен.\n"
        "Присылаю сюда удалённые и изменённые сообщения, а также одноразовые фото."
    )


@dp.business_connection()
async def on_business_connection(connection: BusinessConnection) -> None:
    logging.info(
        "BUSINESS CONNECTION: id=%s | user_id=%s | is_enabled=%s",
        connection.id,
        connection.user.id,
        connection.is_enabled,
    )


# ---------- ЛОВИМ ВСЕ BUSINESS-СООБЩЕНИЯ ----------

@dp.business_message()
async def on_any_business_message(message: Message, bot: Bot) -> None:
    logging.info(
        "RAW business_message: chat=%s msg_id=%s content_type=%s has_spoiler=%s",
        message.chat.id,
        message.message_id,
        message.content_type,
        getattr(message, "has_media_spoiler", None),
    )

    # 1. Текст
    if message.text:
        user_info = format_user(message)
        key = (message.chat.id, message.message_id)
        messages_cache[key] = (message.text, user_info)

        if len(messages_cache) > 5000:
            oldest_key = next(iter(messages_cache))
            messages_cache.pop(oldest_key, None)

        logging.info(
            "[ТЕКСТ] Чат %s | %s | msg_id=%s: %s",
            message.chat.id,
            user_info,
            message.message_id,
            message.text,
        )
        return

    # 2. Фото (обычное или одноразовое)
    photo_obj = None
    if message.photo:
        photo_obj = message.photo[-1]
    elif (
        getattr(message, "document", None)
        and getattr(message.document, "mime_type", None)
        and message.document.mime_type.startswith("image/")
    ):
        photo_obj = message.document

    if photo_obj:
        user_info = format_user(message)
        file_id = photo_obj.file_id
        file_unique = photo_obj.file_unique_id
        caption = message.caption or "(без подписи)"
        view_once = bool(getattr(message, "has_media_spoiler", False))

        ext = ".jpg"
        if getattr(photo_obj, "mime_type", None) == "image/png":
            ext = ".png"

        filename = f"{message.chat.id}_{message.message_id}_{file_unique}{ext}"
        path = PHOTOS_DIR / filename
        saved = False
        try:
            file = await bot.get_file(file_id)
            await bot.download_file(file.file_path, destination=path)
            saved = True
            logging.info("Фото скачано: %s (view_once=%s)", path, view_once)
        except Exception as e:
            logging.error("Ошибка скачивания фото %s: %s", file_id, e)

        key = (message.chat.id, message.message_id)
        messages_cache[key] = (
            f"[ФОТО{' (одноразовое)' if view_once else ''}] {message.caption or ''}".strip(),
            user_info,
        )

        await notify_admin(
            bot,
            f"📷 Получено {'одноразовое ' if view_once else ''}фото\n"
            f"Чат: {message.chat.id}\n"
            f"От: {user_info}\n"
            f"msg_id: {message.message_id}\n"
            f"Подпись: {caption}\n"
            f"Скачано: {'да' if saved else 'НЕТ'}",
            photo_path=path if saved else None,
        )
        return

    # 3. Всё остальное — логируем, чтобы видеть, что ещё приходит
    logging.info("Другое business_message: %s", message)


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
        "Удаление: чат=%s | ids=%s",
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
                "УДАЛЕНО в чате %s | msg_id=%s (не было в кэше)",
                business_deleted.chat.id,
                msg_id,
            )

    await notify_admin(bot, "\n".join(lines))


# ---------- СТАРТ ----------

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
