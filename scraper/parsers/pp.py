import asyncio
from typing import List, Optional
import aiohttp
from scraper.utils.user_agent import user_agent

from scraper.utils.config import PpParserConfig, Source
from scraper.database.crud import get_subscribers, mark_flat_seen, upsert_flat
from scraper.parsers.flat.pp import PP_Flat
from scraper.parsers.base import INVALID_LISTING_ERRORS, UNKNOWN, BaseParser
from scraper.schemas.pp import City24ResFlatsDict, Flat, PriceType
from scraper.schemas.shared import DealType
from scraper.utils.img import ImageDownloader
from scraper.utils.logger import logger
from scraper.utils.meta import valid_date_published
from scraper.utils.telegram import TelegramBot


class PardosanasPortalsParser(BaseParser):
    def __init__(self, telegram_bot: TelegramBot, config: PpParserConfig, deal_type: DealType):
        super().__init__(Source.PP, deal_type)
        self.original_city_code = config.city_code
        self.city_name = self.cities[self.original_city_code]
        self.telegram_bot = telegram_bot
        self.user_agent = user_agent
        self.img_downloader = ImageDownloader()
        self.page_retry_limit = 3
        self.retry_base_delay = 2
        # pages are sorted newest first and we stop at the first old listing,
        # so these only matter when something goes wrong
        self.max_pages = 50
        self.max_consecutive_page_failures = 3

    async def scrape(self) -> None:
        """Scrape flats from pp.lv asynchronously."""
        connector = aiohttp.TCPConnector(
            limit_per_host=2, keepalive_timeout=10)
        async with aiohttp.ClientSession(connector=connector) as session:
            await self.scrape_city(session)

    async def scrape_city(self, session: aiohttp.ClientSession):
        """Scrape pages sequentially without concurrency to avoid session issues."""
        consecutive_failures = 0

        for page in range(1, self.max_pages + 1):
            data = await self.fetch_page_with_retry(session, page)

            if data is None:
                self.stats.page_errors += 1
                consecutive_failures += 1
                if consecutive_failures >= self.max_consecutive_page_failures:
                    logger.error(
                        f"{self.label}: giving up after {consecutive_failures} failed pages in a row (last page {page})")
                    return
                continue

            consecutive_failures = 0

            try:
                flats = data["content"]["data"]
            except (KeyError, TypeError):
                # the API changed shape, every following page will fail the same way
                self.stats.page_errors += 1
                logger.error(
                    f"{self.label}: unexpected response format on page {page}, stopping")
                return

            if await self.process_flats(flats, session):
                logger.info(
                    f"Stopping scraping {self.source.name} for {self.deal_type.name} on page {page} due to end condition.")
                return

            await asyncio.sleep(0.3)

        logger.warning(
            f"{self.label}: reached the {self.max_pages} page limit, stopping")

    async def fetch_page_with_retry(self, session: aiohttp.ClientSession, page: int) -> Optional[City24ResFlatsDict]:
        """Fetch a single page, retrying with exponential backoff. Returns None if all attempts fail."""
        for attempt in range(1, self.page_retry_limit + 1):
            try:
                return await self.fetch_page(session, page)
            # ValueError covers an invalid JSON body
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                if attempt == self.page_retry_limit:
                    logger.warning(
                        f"{self.label}: page {page} failed after {attempt} attempts: {e!r}")
                    return None

                delay = self.retry_base_delay * 2 ** (attempt - 1)
                logger.warning(
                    f"{self.label}: page {page} attempt {attempt}/{self.page_retry_limit} failed: {e!r}, retrying in {delay}s")
                await asyncio.sleep(delay)

    async def fetch_page(self, session: aiohttp.ClientSession, page: int) -> City24ResFlatsDict:
        url = "https://apipub.pp.lv/lv/api_user/v1/categories/3811/lots"
        price_types = self.get_prices_types()

        params = {
            "region": self.original_city_code,
            "action": self.get_action(),
            "orderColumn": "orderDate",
            "orderDirection": "DESC",
            "priceTypes[0]": price_types[0].value,
            "currentPage": page,
        }

        if len(price_types) == 2:
            params["priceTypes[1]"] = price_types[1].value

        headers = {
            "User-Agent": self.user_agent.random,
            "Accept-Encoding": "gzip, deflate, br, zstd",
            "Accept-Language": "en-US,en;q=0.9",
        }

        async with session.get(url, headers=headers, params=params, timeout=10) as response:
            response.raise_for_status()
            return await response.json()

    async def process_flats(self, flats: List[Flat], session: aiohttp.ClientSession) -> bool:
        if len(flats) == 0:
            return True
        for idx, flat in enumerate(flats):
            if not valid_date_published(flat["publishDate"]):
                return True
            try:
                await self.process_flat(flat, session)
            except Exception:
                logger.exception(
                    f"[{idx}] Error processing flat {flat.get('id', UNKNOWN)}")
                continue
            finally:
                await asyncio.sleep(0.2)
        return False

    async def process_flat(self, flat_data: Flat,  session: aiohttp.ClientSession):
        """Process and validate each flat."""
        self.stats.seen += 1
        try:
            flat = PP_Flat.from_raw(self.deal_type, flat_data,
                                    self.city_name, self.flat_series, self.districts)
        except INVALID_LISTING_ERRORS as e:
            self.stats.invalid += 1
            logger.warning(
                f"Skipping invalid {self.source.name} listing {flat_data.get('id', UNKNOWN)}: {e!r}")
            return

        # Skip already known flat/price pairs before doing any image work
        if await mark_flat_seen(flat.id, flat.url, flat.price):
            self.stats.known += 1
            return

        img = await self.img_downloader.download(
            flat.format_img_url(), session=session)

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

    async def list_active_ads(self) -> tuple[set[str], int]:
        urls: set[str] = set()
        page = 1

        async with aiohttp.ClientSession() as session:
            while True:
                data = await self._check_request(lambda: self.fetch_page(session, page))
                flats = data["content"]["data"]
                if not flats:
                    return urls, data["content"]["count"]
                for flat in flats:
                    urls.add(flat["frontUrl"])
                page += 1

    def get_prices_types(self) -> List[PriceType]:
        """Get the price types for the request."""
        return [PriceType.RENT_MONTHLY] if self.deal_type == DealType.RENT else [PriceType.SELL_FULL, PriceType.SELL_SQUARE]

    def get_action(self) -> int:
        """Get the action type for the request."""
        return 5 if self.deal_type == DealType.RENT else 1
