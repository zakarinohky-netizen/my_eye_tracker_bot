    bot_task: asyncio.Task | None = None
    polling_started = False

    try:
        bot_info = await bot.get_me()
        logger.info("Бот авторизован: @%s (%s)", bot_info.username, bot_info.id)

        bot_task = asyncio.create_task(run_bot_polling())
        polling_started = True

        if not TELETHON_SESSION:
            logger.error("TELETHON_SESSION не задан — запуск в облаке без интерактивного входа невозможен")
            raise RuntimeError("Missing TELETHON_SESSION environment variable")

        await client.start()
        logger.info("Telethon-клиент запущен")

        await warmup_history(client, db, HISTORY_LIMIT)
        await client.run_until_disconnected()
    finally:
        if bot_task and not bot_task.done():
            bot_task.cancel()
            try:
                await bot_task
            except asyncio.CancelledError:
                pass

        if polling_started:
            try:
                await dp.stop_polling()
            except RuntimeError:
                pass

        try:
            await bot.session.close()
        except Exception:
            pass

        try:
            db.close()
        except Exception:
            pass
