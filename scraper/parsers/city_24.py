import asyncio
import cloudscraper
from typing import List
from fake_useragent import UserAgent

from scraper.schemas.shared import DealType
from scraper.utils.config import City24ParserConfig, Source
from scraper.database.crud import get_flat, get_subscribers, upsert_flat
from scraper.parsers.flat.city_24 import City24_Flat
from scraper.parsers.base import UNKNOWN, BaseParser
from scraper.utils.telegram import MessageType, TelegramBot
from scraper.schemas.city_24 import Flat
from scraper.utils.logger import logger
from scraper.utils.meta import find_flat_price, get_start_of_day
from urllib.parse import urlencode
from scraper.utils.img import ImageDownloader


class City24Parser(BaseParser):
    def __init__(self, telegram_bot: TelegramBot, config: City24ParserConfig, deal_type: DealType):
        super().__init__(Source.CITY_24, deal_type)
        self.original_city_code = config.city_code
        self.city_name = self.cities[self.original_city_code]
        self.telegram_bot = telegram_bot
        self.user_agent = UserAgent()
        self.items_per_page = 25
        self.max_consecutive_errors = 5
        self.scraper = cloudscraper.create_scraper(disableCloudflareV1=True)
        self.img_downloader = ImageDownloader()

    def build_headers(self):
        headers = {
            "User-Agent": self.user_agent.random,
            "Accept-Encoding": "gzip, deflate, br, zstd",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.city24.lv/",
            "Origin": "https://www.city24.lv",
            "Connection": "keep-alive",
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
        }
        return headers

    async def scrape(self) -> None:
        """Synchronous scrape of flats from City24.lv"""
        await self.scrape_city()

    async def scrape_city(self) -> None:
        page = 1
        error_count = 0

        while True:
            params = {
                "address[city]": self.original_city_code,
                "tsType": self.platform_deal_type,
                "unitType": "Apartment",
                "itemsPerPage": self.items_per_page,
                "page": page,
                "datePublished[gte]": get_start_of_day(),
            }

            url = f"https://api.city24.lv/lv_LV/search/realties?{urlencode(params)}"
            headers = self.build_headers()

            try:
                # Use asyncio.to_thread to not block event loop
                response = await asyncio.to_thread(self.scraper.get, url, headers=headers, timeout=10)

                if response.status_code != 200:
                    logger.error(
                        f"Request failed with status code {response.status_code}")
                    error_count += 1
                    if error_count >= self.max_consecutive_errors:
                        logger.error(f"Too many consecutive errors. Stopping.")
                        break
                    page += 1
                    continue

                error_count = 0  # Reset on success

                flats: List[Flat] = response.json()
                if not flats:
                    break

                results = await asyncio.gather(*[self.process_flat(flat) for flat in flats], return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception):
                        logger.error(f"Error processing flat: {result}")

                if len(flats) < self.items_per_page:
                    logger.info(
                        f"Completed scraping {self.city_name} at page {page}")
                    break

            except Exception as e:
                logger.error(f"Error fetching page {page}: {e}")
                error_count += 1
                if error_count >= self.max_consecutive_errors:
                    logger.error(f"Too many consecutive errors. Stopping.")
                    break

            page += 1
            await asyncio.sleep(1)

    async def process_flat(self, flat_data: Flat) -> None:

        flat = City24_Flat.from_raw(
            self.deal_type, flat_data, self.city_name, self.flat_series, self.districts)

        img = await self.img_downloader.download(
            flat.get_img_url(), scraper=self.scraper)
        if img is not None:
            flat.set_img_data(img)

        existing_flat = await get_flat(flat.id)
        matched_price = find_flat_price(flat.price, existing_flat)

        if existing_flat and matched_price:
            return

        flat_orm = flat.to_orm()
        updated_flat = await upsert_flat(flat_orm, flat.price)

        subscribers = await get_subscribers(
            self.city_name, flat.district, self.deal_type, rooms=flat.rooms, area=flat.area, price=flat.price, floor=flat.floor)

        if len(subscribers) == 0:
            return

        if not existing_flat:
            await self.telegram_bot.notify_subscribers(flat, subscribers)
        elif matched_price is None:
            try:
                updated_flat_model = flat.from_orm(updated_flat)
            except Exception as e:
                logger.error(f"Error converting flat to model: {e}")
                return

            await self.telegram_bot.notify_subscribers(updated_flat_model, subscribers, updated_flat.prices)
