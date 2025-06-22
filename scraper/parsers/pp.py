import asyncio
from typing import List
import aiohttp
from fake_useragent import UserAgent

from scraper.utils.config import PpParserConfig, Source
from scraper.database.crud import get_flat, get_subscribers, upsert_flat
from scraper.parsers.flat.pp import PP_Flat
from scraper.parsers.base import UNKNOWN, BaseParser
from scraper.schemas.pp import City24ResFlatsDict, Flat, PriceType
from scraper.schemas.shared import DealType
from scraper.utils.img import ImageDownloader
from scraper.utils.logger import logger
from scraper.utils.meta import find_flat_price
from scraper.utils.telegram import TelegramBot


class PardosanasPortalsParser(BaseParser):
    def __init__(self, telegram_bot: TelegramBot, config: PpParserConfig, deal_type: DealType):
        super().__init__(Source.PP, deal_type)
        self.original_city_code = config.city_code
        self.city_name = self.cities[self.original_city_code]
        self.telegram_bot = telegram_bot
        self.user_agent = UserAgent()
        self.img_downloader = ImageDownloader()
        # if there are less than 20, then no need to go to the next page
        self.items_per_page = 20
        self.page_retry_limit = 5
        self.retry_base_delay = 2  # seconds

    async def scrape(self) -> None:
        """Scrape flats from pp.lv asynchronously."""
        connector = aiohttp.TCPConnector(
            limit_per_host=2, keepalive_timeout=10)
        async with aiohttp.ClientSession(connector=connector) as session:
            await self.scrape_city(session)

    async def scrape_city(self, session: aiohttp.ClientSession):
        """Scrape pages sequentially without concurrency to avoid session issues."""
        page = 1

        while True:
            try:
                if await self.fetch_process_page(session, page):
                    logger.info(
                        f"Stopping scraping {self.source.name} for {self.deal_type.name} on page {page} due to end condition."
                    )
                    break
            except Exception as e:
                logger.error(e)

            page += 1

    async def fetch_process_page(self, session: aiohttp.ClientSession, page: int) -> bool:
        """Fetch and process a single page under retries protection."""
        for retry in range(self.page_retry_limit):
            try:
                data = await self.fetch_page(session, page)
                flats_data = data["content"]["data"]
                if not flats_data:
                    logger.warning(
                        f"No data found for {self.source.name} on page {page}.")
                    return True
                if await self.process_flats(flats_data, session):
                    return True
            except Exception as e:
                if retry < self.page_retry_limit:
                    delay = self.retry_base_delay * \
                        (2 ** (retry-1))  # Exponential backoff
                    logger.warning(
                        f"Error on page {page} for {self.source.name}, retrying {retry + 1}/{self.page_retry_limit}: {e}")
                    await asyncio.sleep(delay)
                else:
                    # If all retries failed, log the error and stop
                    logger.error(
                        f"Failed to fetch page {page} for {self.source.name} after {self.page_retry_limit} retries: {e}")
                    return True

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
            if response.status != 200:
                raise Exception(
                    f"Request failed with status {response.status}")
            return await response.json()

    async def process_flats(self, flats: List[Flat], session: aiohttp.ClientSession) -> bool:
        for flat in flats:
            # if not valid_date_published(flat["publishDate"]):
            #     return True
            try:
                await self.process_flat(flat, session)
            except Exception as e:
                logger.error(e)
                continue
        return False

    async def process_flat(self, flat_data: Flat,  session: aiohttp.ClientSession):
        """Process and validate each flat."""
        flat = PP_Flat.from_raw(self.deal_type, flat_data,
                                self.city_name, self.flat_series, self.districts)

        img = await self.img_downloader.download(
            flat.format_img_url(), session=session)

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
            print("price update!!!!!!!!!!!!!!!!!!!!!!!!!!!")
            try:
                updated_flat_model = flat.from_orm(updated_flat)
            except Exception as e:
                logger.error(f"Error converting flat to model: {e}")
                return

            await self.telegram_bot.notify_subscribers(updated_flat_model, subscribers, updated_flat.prices)

    def get_prices_types(self) -> List[PriceType]:
        """Get the price types for the request."""
        return [PriceType.RENT_MONTHLY] if self.deal_type == DealType.RENT else [PriceType.SELL_FULL, PriceType.SELL_SQUARE]

    def get_action(self) -> int:
        """Get the action type for the request."""
        return 5 if self.deal_type == DealType.RENT else 1
