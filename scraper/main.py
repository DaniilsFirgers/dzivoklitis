import os
import toml
import asyncio
import pytz
from pathlib import Path
import signal
from datetime import datetime

from scraper.database.postgres import postgres_instance
from scraper.sales.importer import import_flat_sales
from scraper.schemas.shared import DealType
from scraper.utils.limiter import RateLimiterQueue
from scraper.parsers.ss import SludinajumuServissParser
from scraper.utils.meta import SingletonMeta
from scraper.utils.logger import logger
from scraper.parsers.city_24 import City24Parser
from scraper.parsers.varianti import VariantiParser
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from scraper.utils.telegram import TelegramBot
from scraper.parsers.pp import PardosanasPortalsParser
from scraper.utils.config import Config, ParserConfigs, PpParserConfig, SsParserConfig, City24ParserConfig, TelegramConfig, VariantiParserConfig


class FlatsParser(metaclass=SingletonMeta):
    def __init__(self):
        self.config = self.load_config()
        self.tg_rate_limiter = RateLimiterQueue(rate=30, per=1, buffer=0.2)
        self.telegram_bot = TelegramBot(self.tg_rate_limiter)
        self.scheduler = AsyncIOScheduler()
        self.shutdown_event = asyncio.Event()
        self._polling_task: asyncio.Task | None = None

    def load_config(self):
        config_path = Path("/app/config.toml")
        with open(config_path, "r", encoding="utf-8") as file:
            data = toml.load(file)

        telegram = TelegramConfig(**data["telegram"])

        parsers_data = data["parsers"]
        parsers = ParserConfigs(
            ss=SsParserConfig(**parsers_data["ss"]),
            city24=City24ParserConfig(**parsers_data["city24"]),
            pp=PpParserConfig(**parsers_data["pp"]),
            varianti=VariantiParserConfig(**parsers_data["varianti"])
        )

        return Config(telegram=telegram, parsers=parsers, version=data["version"], name=data["name"])

    async def run(self):
        self.tg_rate_limiter.start()
        # long polling receives button clicks and commands from users;
        # keep a reference so the task isn't garbage collected
        self._polling_task = asyncio.create_task(
            self.telegram_bot.start_polling())
        await postgres_instance.init_db()

        self.scheduler.configure(timezone=pytz.timezone("Europe/Riga"))

        admin_tg_id = os.getenv("ADMIN_TELEGRAM_ID")
        if admin_tg_id is not None:
            await self.telegram_bot.send_text_msg_with_limiter(
                f"Bot with version {self.config.version} started", admin_tg_id)

        ss_rent = SludinajumuServissParser(
            self.telegram_bot, self.config.parsers.ss, DealType.RENT)

        ss_sell = SludinajumuServissParser(self.telegram_bot,
                                           self.config.parsers.ss, DealType.SELL)

        city24_rent = City24Parser(self.telegram_bot,
                                   self.config.parsers.city24, DealType.RENT)

        city24_sell = City24Parser(self.telegram_bot,
                                   self.config.parsers.city24, DealType.SELL)

        pp_rent = PardosanasPortalsParser(
            self.telegram_bot, self.config.parsers.pp, DealType.RENT)

        pp_sell = PardosanasPortalsParser(
            self.telegram_bot, self.config.parsers.pp, DealType.SELL)

        varianti_sell = VariantiParser(
            self.telegram_bot, self.config.parsers.varianti, DealType.SELL)

        varianti_rent = VariantiParser(
            self.telegram_bot, self.config.parsers.varianti, DealType.RENT)

        loop = asyncio.get_running_loop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, lambda: self.shutdown_event.set())

        self.scheduler.add_job(lambda: asyncio.run_coroutine_threadsafe(
            ss_sell.run(), loop), "cron", minute=0, name="SS_Sell")

        self.scheduler.add_job(lambda: asyncio.run_coroutine_threadsafe(
            ss_rent.run(), loop), "cron",  minute=3, name="SS_Rent")

        self.scheduler.add_job(lambda: asyncio.run_coroutine_threadsafe(
            city24_sell.run(), loop), "cron", minute=6, name="City24_Sell")

        self.scheduler.add_job(lambda: asyncio.run_coroutine_threadsafe(
            city24_rent.run(), loop), "cron", minute=9, name="City24_Rent")

        self.scheduler.add_job(lambda: asyncio.run_coroutine_threadsafe(
            pp_sell.run(), loop), "cron", minute=12, name="PP_Sell")

        self.scheduler.add_job(lambda: asyncio.run_coroutine_threadsafe(
            pp_rent.run(), loop), "cron", minute=15, name="PP_Rent")

        self.scheduler.add_job(lambda: asyncio.run_coroutine_threadsafe(
            varianti_sell.run(), loop), "cron",  minute=18, name="Varianti_Sell")

        self.scheduler.add_job(lambda: asyncio.run_coroutine_threadsafe(
            varianti_rent.run(), loop), "cron", minute=21, name="Varianti_Rent")

        # one portal at a time, away from the hourly runs in the first 25 minutes
        parsers = [ss_sell, ss_rent, city24_sell, city24_rent,
                   pp_sell, pp_rent, varianti_sell, varianti_rent]

        async def check_active_ads():
            for parser in parsers:
                await parser.check_active_ads()

        self.scheduler.add_job(check_active_ads, "cron", hour=3, minute=30,
                               misfire_grace_time=3600, name="Check_Active_Ads")

        # New data comes once a month; other days this is a single small request.
        # The first run is right away, to fill an empty table after a deploy.
        self.scheduler.add_job(import_flat_sales, "cron", hour=5, minute=30, args=[self.telegram_bot],
                               misfire_grace_time=3600, next_run_time=datetime.now(self.scheduler.timezone),
                               name="Import_Flat_Sales")

        # Ping users
        self.scheduler.add_job(lambda: asyncio.run_coroutine_threadsafe(
            self.telegram_bot.ping_users(), loop), "cron", hour="22", minute=0, name="Ping_Users")

        self.scheduler.start()

        for job in self.scheduler.get_jobs():
            logger.info(
                f"Job {job.id} scheduled to run at {job.next_run_time}")

        await self.shutdown_event.wait()
        # Keep the event loop running until a shutdown signal is received
        logger.info("Shutting down the scraper...")
        await self.cleanup()

    async def cleanup(self):
        self.scheduler.shutdown(wait=False)
        if self._polling_task is not None:
            self._polling_task.cancel()
        self.tg_rate_limiter.stop()
        logger.info("FlatsParser shutdown complete.")


if __name__ == "__main__":
    scraper = FlatsParser()
    asyncio.run(scraper.run())
