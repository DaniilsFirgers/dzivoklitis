import asyncio
import cloudscraper
from typing import List
from scraper.utils.user_agent import user_agent

from scraper.schemas.shared import DealType
from scraper.utils.config import City24ParserConfig, Source
from scraper.database.crud import get_subscribers, mark_flat_seen, upsert_flat
from scraper.parsers.flat.city_24 import City24_Flat
from scraper.parsers.base import INVALID_LISTING_ERRORS, UNKNOWN, BaseParser
from scraper.utils.telegram import MessageType, TelegramBot
from scraper.schemas.city_24 import Flat
from scraper.utils.logger import logger
from scraper.utils.meta import get_start_of_day
from urllib.parse import urlencode
from scraper.utils.img import ImageDownloader
from scraper.utils.locked_scraper import LockedScraper


class City24Parser(BaseParser):
    def __init__(self, telegram_bot: TelegramBot, config: City24ParserConfig, deal_type: DealType):
        super().__init__(Source.CITY_24, deal_type)
        self.original_city_code = config.city_code
        self.city_name = self.cities[self.original_city_code]
        self.telegram_bot = telegram_bot
        self.user_agent = user_agent
        self.items_per_page = 25
        self.max_consecutive_errors = 5
        # created per run (see scrape) so cookies and connections don't live for weeks
        self.scraper: LockedScraper | None = None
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
        """Scrape flats from City24.lv"""
        session = cloudscraper.create_scraper(disableCloudflareV1=True)
        # shared by page and image requests; LockedScraper keeps it to one request at a time
        self.scraper = LockedScraper(session)
        try:
            await self.scrape_city()
        finally:
            self.scraper = None
            session.close()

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
                # runs in a worker thread so the event loop isn't blocked
                response = await self.scraper.get(url, headers=headers, timeout=10)

                if response.status_code != 200:
                    logger.error(
                        f"Request failed with status code {response.status_code}")
                    error_count += 1
                    self.stats.page_errors += 1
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
                        logger.error("Error processing flat", exc_info=result)

                if len(flats) < self.items_per_page:
                    logger.info(
                        f"Completed scraping {self.city_name} at page {page}")
                    break

            except Exception:
                logger.exception(f"Error fetching page {page}")
                error_count += 1
                self.stats.page_errors += 1
                if error_count >= self.max_consecutive_errors:
                    logger.error(f"Too many consecutive errors. Stopping.")
                    break

            page += 1
            await asyncio.sleep(1)

    async def list_active_ads(self) -> tuple[set[str], int]:
        urls: set[str] = set()
        items_per_page = 100
        page = 1
        session = cloudscraper.create_scraper(disableCloudflareV1=True)
        scraper = LockedScraper(session)

        async def fetch() -> List[Flat]:
            params = {
                "address[city]": self.original_city_code,
                "tsType": self.platform_deal_type,
                "unitType": "Apartment",
                "itemsPerPage": items_per_page,
                "page": page,
            }
            response = await scraper.get(
                f"https://api.city24.lv/lv_LV/search/realties?{urlencode(params)}", headers=self.build_headers(), timeout=30)
            response.raise_for_status()
            return response.json()

        try:
            while True:
                flats = await self._check_request(fetch)
                for flat in flats:
                    urls.add(City24_Flat.format_url(
                        flat["friendly_id"], self.deal_type))
                # the API doesn't return a total, the last page is the one that isn't full
                if len(flats) < items_per_page:
                    return urls, (page - 1) * items_per_page
                page += 1
        finally:
            session.close()

    async def process_flat(self, flat_data: Flat) -> None:
        self.stats.seen += 1
        try:
            flat = City24_Flat.from_raw(
                self.deal_type, flat_data, self.city_name, self.flat_series, self.districts)
        except INVALID_LISTING_ERRORS as e:
            self.stats.invalid += 1
            logger.warning(
                f"Skipping invalid {self.source.name} listing {flat_data.get('friendly_id', UNKNOWN)}: {e!r}")
            return

        # Skip already known flat/price pairs before doing any image work
        if await mark_flat_seen(flat.id, flat.url, flat.price):
            self.stats.known += 1
            return

        img = await self.img_downloader.download(
            flat.get_img_url(), scraper=self.scraper)
        if img is not None:
            flat.set_img_data(img)

        flat_orm = flat.to_orm()
        added_flat = await upsert_flat(flat_orm, flat.price)
        self.stats.saved += 1

        subscribers = await get_subscribers(
            self.city_name, flat.district, self.deal_type, rooms=flat.rooms, area=flat.area, price=flat.price, floor=flat.floor)

        if len(subscribers) == 0:
            return

        try:
            updated_flat_model = flat.from_orm(added_flat)
        except Exception:
            logger.exception("Error converting flat to model")
            return

        await self.telegram_bot.notify_subscribers(updated_flat_model, subscribers, added_flat.prices)
