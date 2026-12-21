
import asyncio
from typing import List
import aiohttp
from scraper.utils.user_agent import user_agent

from scraper.parsers.flat.varianti import Varianti_Flat, parse_date
from scraper.schemas.shared import DealType
from scraper.utils.config import VariantiParserConfig, Source
from scraper.database.crud import get_subscribers, mark_flat_seen, upsert_flat
from scraper.parsers.base import INVALID_LISTING_ERRORS, UNKNOWN, BaseParser
from scraper.utils.img import ImageDownloader
from scraper.utils.telegram import TelegramBot
from scraper.schemas.varianti import Flat, VariantiRes
from scraper.utils.logger import logger
from scraper.utils.meta import get_start_of_day

# The API takes ~0.2s per ad, so keep the nightly check's pages small
ACTIVE_ADS_PAGE_SIZE = 50
# Skipped ads look removed, so give up if there are more than a handful
MAX_BROKEN_ADS = 20


class VariantiParser(BaseParser):
    def __init__(self, telegram_bot: TelegramBot, config: VariantiParserConfig, deal_type: DealType):
        super().__init__(Source.VARIANTI, deal_type)
        self.original_city_code = config.city_code
        self.city_name = self.cities[self.original_city_code]
        self.telegram_bot = telegram_bot
        self.user_agent = user_agent
        self.img_downloader = ImageDownloader()
        self.items_per_page = 150
        # districts scraped at once; must match limit_per_host, otherwise requests
        # queue for a free connection and time out before they are even sent
        self.concurrency = 2
        self.semaphore = asyncio.Semaphore(self.concurrency)
        # no total timeout: it would also count time spent waiting for a connection
        self.request_timeout = aiohttp.ClientTimeout(
            sock_connect=10, sock_read=30)

    async def scrape(self) -> None:
        """Scrape flats from varianti.lv asynchronously"""
        connector = aiohttp.TCPConnector(
            limit_per_host=self.concurrency, keepalive_timeout=30)
        async with aiohttp.ClientSession(connector=connector) as session:
            tasks = [asyncio.ensure_future(self.scrape_district(session, platform_district_name, internal_district_name))
                     for platform_district_name, internal_district_name in self.districts.items()]
            await asyncio.gather(*tasks)

    async def scrape_district(self, session: aiohttp.ClientSession, platform_district_name: str, internal_district_name: str):
        """Scrape the entire city asynchronously, handling pagination."""
        async with self.semaphore:
            url = "https://api.varianti.lv/rest/list/ad"

            params = {
                "filters": {
                    "address_country": 1,
                    "deal_type": self.platform_deal_type,
                    # without it the API also returns houses, land and commercial property
                    "category_type": "flat",
                    "address_district": int(platform_district_name),
                    "is_promoted": False,
                    "features": []
                },
                "page": 0,
                "size": self.items_per_page,
                "order":    {
                    "asc": "false",
                    "field": "DATE"
                },
            }

            headers = {
                "User-Agent": self.user_agent.random,
                "Accept-Encoding": "gzip, deflate, br, zstd",
                "Accept-Language": "en-US,en;q=0.9",
            }

            try:
                async with session.post(url, json=params, headers=headers, timeout=self.request_timeout) as response:
                    if response.status != 200:
                        self.stats.page_errors += 1
                        logger.error(
                            f"Request failed with status code {response.status} and status text {response}")
                        return

                    varianti_res: VariantiRes = await response.json()

                    if not varianti_res:
                        self.stats.page_errors += 1
                        logger.error(
                            f"No data found for {self.original_city_code}")
                        return

                    # check errors first: an error response may come without a "result"
                    if varianti_res.get("errorDescriptions"):
                        self.stats.page_errors += 1
                        logger.error(
                            f"Error fetching data for {self.original_city_code} - {varianti_res['errorDescriptions']}")
                        return

                    flats = (varianti_res.get("result") or {}).get("list")
                    if flats is None:
                        logger.info(
                            f"No flats found for {self.original_city_code}")
                        return

                    await self.process_flats(flats, session, internal_district_name)

            # ValueError covers an invalid JSON body
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                self.stats.page_errors += 1
                logger.exception(
                    f"Error fetching data for {self.original_city_code}")
                return

    async def fetch_active_ads(self, session: aiohttp.ClientSession, page: int, size: int) -> dict:
        """Fetch a page of all active ads in the city. Returns an empty dict on HTTP 500."""
        params = {
            "filters": {
                "address_country": 1,
                "address_city": int(self.original_city_code),
                "deal_type": self.platform_deal_type,
                "category_type": "flat",
                "features": []
            },
            "page": page,
            "size": size,
            "order": {"asc": "false", "field": "DATE"},
        }
        async with session.post("https://api.varianti.lv/rest/list/ad", json=params,
                                headers={"User-Agent": self.user_agent.random},
                                timeout=aiohttp.ClientTimeout(total=90)) as response:
            if response.status == 500:
                return {}
            response.raise_for_status()
            data: VariantiRes = await response.json()
            if data.get("errorDescriptions"):
                raise ValueError(data["errorDescriptions"])
            return data["result"]

    async def list_active_ads(self) -> tuple[set[str], int]:
        urls: set[str] = set()
        total: int | None = None
        broken = 0

        async def collect(page: int, size: int) -> None:
            nonlocal total, broken
            result = await self._check_request(lambda: self.fetch_active_ads(session, page, size))
            if result:
                total = result["total"]
                urls.update(Varianti_Flat.format_url(flat)
                            for flat in result.get("list") or [])
                return

            # some ads make the API fail for any page they are on: narrow down to skip only those
            if size == 1:
                broken += 1
                if broken > MAX_BROKEN_ADS:
                    raise ValueError(f"more than {MAX_BROKEN_ADS} ads return HTTP 500")
                return
            parts = 5 if size == ACTIVE_ADS_PAGE_SIZE else size
            for part in range(parts):
                await collect(page * parts + part, size // parts)

        async with aiohttp.ClientSession() as session:
            page = 0
            while total is None or page * ACTIVE_ADS_PAGE_SIZE < total:
                await collect(page, ACTIVE_ADS_PAGE_SIZE)
                page += 1

        if broken:
            logger.warning(f"{self.label} active ads check: skipped {broken} ad(s) the API can't return")
        return urls, total

    async def process_flats(self, flats: List[Flat], session: aiohttp.ClientSession, district_name: str):
        """Process and validate each flat"""
        # As flats are stupidly sorted by created date and not by updated date, we need to filter out old flats
        sorted_flats = self.sort_flats_by_date_update(flats)
        for flat in sorted_flats:
            try:
                if await self.process_flat(flat, session, district_name):
                    break
            except Exception:
                logger.exception("Error processing flat")
                continue

    async def process_flat(self, flat_data: Flat, session: aiohttp.ClientSession, district_name: str) -> bool:
        """Process and validate each flat"""
        self.stats.seen += 1
        try:
            flat = Varianti_Flat.from_raw(
                flat_data, self.city_name, self.deal_type, district_name, self.flat_series)
        except INVALID_LISTING_ERRORS as e:
            self.stats.invalid += 1
            logger.warning(f"Skipping invalid {self.source.name} listing: {e!r}")
            return

        if get_start_of_day() > int(flat.created_at.timestamp()):
            self.stats.skipped += 1
            logger.info(
                f"Flat update time of {flat.created_at} is older than today's start of day"
            )
            return True

        # Skip already known flat/price pairs before doing any image work
        if await mark_flat_seen(flat.id, flat.url, flat.price):
            self.stats.known += 1
            return

        img = await self.img_downloader.download(
            flat.get_img_url(), session=session)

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

    def sort_flats_by_date_update(self, flats: List[Flat]) -> List[Flat]:
        def updated_at(flat: Flat) -> float:
            obj = flat.get("object") or {}
            try:
                date = parse_date(obj.get("date_update") or obj.get("date_create"))
            except (ValueError, TypeError):
                date = None
            return date.timestamp() if date else 0.0

        return sorted(flats, key=updated_at, reverse=True)
