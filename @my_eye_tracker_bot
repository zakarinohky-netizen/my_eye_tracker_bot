import asyncio
import os
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, MessageDeleted

TOKEN = os.getenv("BOT_TOKEN", "")
dp = Dispatcher()

# Хранилище последних сообщений в памяти: (chat_id, message_id) -> текст и автор
messages_cache: dict[tuple[int, int], tuple[str, str]] = {}


def format_user(msg: Message) -> str:
    if not msg.from_user:
        return "Неизвестный пользователь"
    name = msg.from_user.full_name
    username = f"@{msg.from_user.username}" if msg.from_user.username else "без @username"
    return f"{name} ({username}) [{msg.from_user.id}]"


@dp.message(F.text)
async def save_text_message(message: Message):
    if message.chat.type in ("group", "supergroup"):
        messages_cache[(message.chat.id, message.message_id)] = (
            message.text,
            format_user(message),
        )


@dp.edited_message(F.text)
async def on_message_edited(message: Message):
    key = (message.chat.id, message.message_id)
    old_text, author = messages_cache.get(key, ("<не найдено в кэше>", format_user(message)))
    new_text = message.text or ""
    messages_cache[key] = (new_text, author)

    await message.reply(
        f"{author} изменил(а) сообщение:\n\n"
        f"Old:\n{old_text}\n\n"
        f"New:\n{new_text}"
    )


@dp.deleted_message()
async def on_message_deleted(deleted: MessageDeleted, bot: Bot):
    for msg_id in deleted.message_ids:
        key = (deleted.chat.id, msg_id)
        if key in messages_cache:
            old_text, author = messages_cache.pop(key)
            await bot.send_message(
                deleted.chat.id,
                f"{author} удалил(а) сообщение:\n\n{old_text}",
            )


async def main():
    if not TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN")
    bot = Bot(token=TOKEN)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
