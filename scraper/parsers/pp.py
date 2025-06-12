from typing import List
import aiohttp
from fake_useragent import UserAgent

from scraper.utils.config import PpParserConfig, Source
from scraper.database.crud import get_flat, get_matching_filters_tg_user_ids, upsert_flat
from scraper.parsers.flat.pp import PP_Flat
from scraper.parsers.base import UNKNOWN, BaseParser
from scraper.schemas.pp import City24ResFlatsDict,  Flat, PriceType
from scraper.schemas.shared import DealType
from scraper.utils.logger import logger
from scraper.utils.meta import find_flat_price, valid_date_published
from scraper.utils.telegram import MessageType, TelegramBot


class PardosanasPortalsParser(BaseParser):
    def __init__(self, telegram_bot: TelegramBot, config: PpParserConfig, deal_type: DealType):
        super().__init__(Source.PP, deal_type)
        self.original_city_code = config.city_code
        self.city_name = self.cities[self.original_city_code]
        self.telegram_bot = telegram_bot
        self.user_agent = UserAgent()
        # if there are less than 20, then no need to go to the next page
        self.items_per_page = 20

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
                should_stop = await self.fetch_process_page(session, page)
                if should_stop:
                    logger.info(
                        f"Stopping scraping {self.source.name} for {self.deal_type.name} on page {page} due to end condition."
                    )
                    break
            except Exception as e:
                logger.error(
                    f"Request to {self.source.name} failed on page {page} with error: {e}")
            page += 1

    async def fetch_process_page(self, session: aiohttp.ClientSession, page: int) -> bool:
        """Fetch and process a single page under semaphore protection."""
        try:
            data = await self.fetch_page(session, page)
            if not data or not data["content"]["data"]:
                logger.warning(
                    f"No data found for {self.source.name} on page {page}, stopping")
                return True
            should_stop = await self.process_flats(data, session)
            if should_stop:
                return True
        except Exception as e:
            logger.error(
                f"Request to {self.source.name} failed with error {e}")
            return False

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

    async def process_flats(self, flats: City24ResFlatsDict, session: aiohttp.ClientSession) -> bool:
        print("Length of flats:", len(flats["content"]["data"]))
        for flat in flats["content"]["data"]:
            if not valid_date_published(flat["publishDate"]):
                return True
            await self.process_flat(flat, session)
        return False

    async def process_flat(self, flat_data: Flat,  session: aiohttp.ClientSession):
        """Process and validate each flat."""
        district_name = self.get_district_name(flat_data)
        flat = PP_Flat(district_name, self.deal_type,
                       flat_data, self.city_name)

        try:
            flat.create(self.flat_series)
            flat.validate()
        except Exception as e:
            logger.error(f"Error creating flat: {e}")
            return

        flat.image_data = await flat.download_img(flat.format_img_url(), session)

        existing_flat = None
        try:
            existing_flat = await get_flat(flat.id)
        except Exception as e:
            logger.error(e)
            return

        matched_price = None
        if existing_flat is not None:
            matched_price = find_flat_price(flat.price, existing_flat.prices)
            if matched_price:
                return
        print(
            f"Processing flat {flat.id} in {self.city_name} with district {district_name}")

        flat_orm = flat.to_orm()
        try:
            await upsert_flat(flat_orm, flat.price)
        except Exception as e:
            logger.error(e)
            return

        try:
            subscribers = await get_matching_filters_tg_user_ids(
                self.city_name, district_name, self.deal_type, rooms=flat.rooms, area=flat.area, price=flat.price, floor=flat.floor)
        except Exception as e:
            logger.error(e)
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
        """ Get district name from district id. """
        district_id = flat["publicLocation"]["region"]["id"]
        if district_id is None or not isinstance(district_id, int):
            logger.warning(
                f"District id is None or not an int for flat {flat['id']}")
            return UNKNOWN
        district_name = self.districts.get(str(district_id))
        if district_name is None:
            logger.warning(
                f"Cannot map district with external id {district_id}")
            return UNKNOWN
        return district_name

    def get_prices_types(self) -> List[PriceType]:
        """Get the price types for the request."""
        return [PriceType.RENT_MONTHLY] if self.deal_type == DealType.RENT else [PriceType.SELL_FULL, PriceType.SELL_SQUARE]

    def get_action(self) -> int:
        """Get the action type for the request."""
        return 5 if self.deal_type == DealType.RENT else 1
