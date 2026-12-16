import asyncio
import logging
import os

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
# Ваш личный Telegram user_id (число), куда бот будет присылать уведомления.
# Узнать можно у @userinfobot. Обязательно нажмите /start у @my_eye_tracker_bot!
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

dp = Dispatcher()

# Кэш сообщений: (chat_id, message_id) -> (text, user_info)
messages_cache: dict[tuple[int, int], tuple[str, str]] = {}


def format_user(msg: Message) -> str:
    if not msg.from_user:
        return "Неизвестный пользователь"
    name = msg.from_user.full_name
    username = f"@{msg.from_user.username}" if msg.from_user.username else "без username"
    return f"{name} ({username}) [{msg.from_user.id}]"


async def notify_admin(bot: Bot, text: str) -> None:
    """Отправляет уведомление в личку админу (чату с @my_eye_tracker_bot)."""
    if not ADMIN_ID:
        logging.warning("ADMIN_ID не задан — уведомление не отправлено. Текст: %s", text)
        return
    try:
        await bot.send_message(ADMIN_ID, text)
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
        f"Ваш user_id: {message.from_user.id if message.from_user else '?'}\n"
        "Укажите его в переменной ADMIN_ID на Railway, чтобы получать уведомления об удалении."
    )


@dp.business_connection()
async def on_business_connection(connection: BusinessConnection) -> None:
    logging.info(
        "BUSINESS CONNECTION: id=%s | user_id=%s | is_enabled=%s",
        connection.id,
        connection.user.id,
        connection.is_enabled,
    )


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
            lines.append(f"• {user_info} | msg_id={msg_id}\n  Текст: {text}")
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
    logging.info("Запуск polling... ADMIN_ID=%s", ADMIN_ID)

    allowed_updates = [
        "message",
        "business_connection",
        "business_message",
        "edited_business_message",
        "deleted_business_messages",
    ]
    logging.info("allowed_updates: %s", allowed_updates)

    await dp.start_polling(bot, allowed_updates=allowed_updates)


if __name__ == "__main__":
    asyncio.run(main())
