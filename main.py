import asyncio
import logging
import os

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import BusinessMessagesDeleted, Message

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

TOKEN = os.getenv("BOT_TOKEN")
dp = Dispatcher()

# Хранилище последних сообщений в памяти: (chat_id, message_id) -> (text, user_info)
messages_cache: dict[tuple[int, int], tuple[str, str]] = {}


def format_user(msg: Message) -> str:
    if not msg.from_user:
        return "Неизвестный пользователь"
    name = msg.from_user.full_name
    username = f"@{msg.from_user.username}" if msg.from_user.username else "без username"
    return f"{name} ({username}) [{msg.from_user.id}]"


@dp.message(CommandStart())
async def handle_start(message: Message) -> None:
    user_info = format_user(message)
    logging.info("Команда /start от %s в чате %s", user_info, message.chat.id)
    await message.answer("Бот запущен и отслеживает сообщения.")


@dp.message(F.text)
@dp.business_message(F.text)
async def save_text_message(message: Message) -> None:
    if not message.text:
        return

    user_info = format_user(message)
    key = (message.chat.id, message.message_id)
    messages_cache[key] = (message.text, user_info)

    # Ограничиваем размер кэша, чтобы не расходовать лишнюю память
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
async def on_deleted_business_messages(business_deleted: BusinessMessagesDeleted) -> None:
    for msg_id in business_deleted.message_ids:
        key = (business_deleted.chat.id, msg_id)
        cached = messages_cache.pop(key, None)
        if cached:
            text, user_info = cached
            logging.warning(
                "УДАЛЕНО в чате %s | %s | msg_id=%s: %s",
                business_deleted.chat.id,
                user_info,
                msg_id,
                text,
            )
        else:
            logging.warning(
                "УДАЛЕНО в чате %s | msg_id=%s (текста не было в кэше)",
                business_deleted.chat.id,
                msg_id,
            )


async def main() -> None:
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN is not set")

    bot = Bot(token=TOKEN)
    logging.info("Запуск polling...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
