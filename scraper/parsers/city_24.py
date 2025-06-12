import asyncio
import cloudscraper
from typing import List
from fake_useragent import UserAgent

from scraper.schemas.shared import DealType
from scraper.utils.config import City24ParserConfig, Source
from scraper.database.crud import get_flat, get_matching_filters_tg_user_ids, upsert_flat
from scraper.parsers.flat.city_24 import City24_Flat
from scraper.parsers.base import UNKNOWN, BaseParser
from scraper.utils.telegram import MessageType, TelegramBot
from scraper.schemas.city_24 import Flat
from scraper.utils.logger import logger
from scraper.utils.meta import find_flat_price, get_start_of_day
from urllib.parse import urlencode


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

                await asyncio.gather(*[self.process_flat(flat_data) for flat_data in flats])

                if len(flats) < self.items_per_page:
                    logger.info(
                        f"Completed scraping {self.original_city_code} at page {page}")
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
        district_name = self.get_district_name(flat_data)
        flat = City24_Flat(district_name, self.deal_type,
                           flat_data, self.city_name)
        try:
            flat.create(self.flat_series)
            flat.validate()
        except Exception as e:
            logger.error(f"Error creating flat: {e}")
            return

        img_url = flat.format_img_url()
        try:
            flat.image_data = await flat.download_img(img_url, self.scraper)
        except Exception as e:
            logger.error(e)

        try:
            existing_flat = await get_flat(flat.id)
        except Exception as e:
            logger.error(e)
            return

        if existing_flat:
            matched_price = find_flat_price(flat.price, existing_flat.prices)
            if matched_price:
                return

        flat_orm = flat.to_orm()

        try:
            await upsert_flat(flat_orm, flat.price)
        except Exception as e:
            logger.error("Failed to upsert flat", extra={
                "source": self.source.name, "error": str(e), "flat_id": flat.id})
            return

        try:
            subscribers = await get_matching_filters_tg_user_ids(
                self.city_name, district_name, self.deal_type, rooms=flat.rooms, area=flat.area, price=flat.price, floor=flat.floor)
        except Exception as e:
            logger.error("Failed to get subscribers", extra={
                         "source": self.source.name, "error": str(e)})
            return

        for subscriber in subscribers:
            try:
                if existing_flat is None:
                    await self.telegram_bot.send_flat_msg_with_limiter(flat, MessageType.FLATS, tg_user_id=subscriber)
                elif existing_flat is not None and matched_price is None:
                    await self.telegram_bot.send_flat_update_msg_with_limiter(flat, existing_flat.prices, tg_user_id=subscriber)
            except Exception as e:
                logger.error(e)
                continue

    def get_district_name(self, flat: Flat) -> str:
        """Get district name from district id"""
        try:
            district = flat.get("address", {}).get("district")
            if not district or "id" not in district:
                return UNKNOWN
            district_id = str(district["id"])
            return self.districts.get(district_id, UNKNOWN)
        except Exception as e:
            logger.error(f"Error getting district name: {e}")
            return UNKNOWN
