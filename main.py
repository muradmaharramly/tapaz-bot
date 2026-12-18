"""Run the Telegram bot and periodic Tap.az monitor."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from apscheduler.schedulers.asyncio import AsyncIOScheduler

import database
from config import get_settings
from handlers import monitor, setup_handlers
from scraper import TapAzScraper


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    await database.init_db(settings.database_path)
    bot = Bot(settings.bot_token)
    dp = Dispatcher()
    scraper = TapAzScraper(settings.request_timeout_seconds, settings.request_delay_seconds, settings.max_pages)
    state = {"paused": False}
    dp.include_router(setup_handlers(settings.database_path, settings.allowed_chat_id, scraper, state))
    scheduler = AsyncIOScheduler()
    scheduler.add_job(monitor, "interval", seconds=settings.scan_interval_seconds, args=[bot, settings.database_path, settings.allowed_chat_id, scraper, state], id="tapaz-monitor", max_instances=1, coalesce=True)
    scheduler.start()
    # Run the first scan promptly, then let APScheduler handle the 60-second cadence.
    asyncio.create_task(monitor(bot, settings.database_path, settings.allowed_chat_id, scraper, state), name="tapaz-first-scan")
    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("Bot stopped")
