import asyncio
import aiohttp
from bs4 import BeautifulSoup, ResultSet, Tag

from scraper.schemas.shared import DealType
from scraper.utils.config import Source, SsParserConfig
from scraper.database.crud import get_matching_filters_tg_user_ids, upsert_flat, get_flat
from scraper.utils.telegram import MessageType, TelegramBot
from scraper.parsers.flat.ss import SS_Flat
from scraper.parsers.base import BaseParser
from scraper.utils.logger import logger
from scraper.utils.meta import find_flat_price, get_coordinates


FLAT_DESCRIPTION_SELECTOR = "a.am"
FLAT_STREET_SELECTOR = "td.msga2-o.pp6"
IMAGE_SELECTOR = "img.isfoto.foto_list"
SS_FLAT_PARAMS_SIZE = 7  # Number of street info tags per flat


class SludinajumuServissParser(BaseParser):
    def __init__(self, telegram_bot: TelegramBot,  config: SsParserConfig, deal_type: DealType):
        super().__init__(Source.SS, deal_type)
        self.original_city_name = config.city_name
        self.city_name = self.cities[self.original_city_name]
        self.look_back_arg = config.timeframe
        self.telegram_bot = telegram_bot
        self.semaphore = asyncio.Semaphore(3)
        self.flat_semaphore = asyncio.Semaphore(6)
        self.page_semaphore = asyncio.Semaphore(3)

    async def fetch_page(self, session: aiohttp.ClientSession, url: str, retries: int = 3, delay: int = 1) -> str | None:
        for retry in range(retries):
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as response:
                    if response.status != 200:
                        logger.error(
                            f"Failed to fetch page {url} - Status: {response.status}")
                        return None
                    page_res = await response.text()
                    return page_res
            except aiohttp.ClientError as e:
                logger.info(
                    f"Failed to fetch page {url} - {e}. Retrying {retry + 1}/{retries}")
                if retry < retries - 1:
                    await asyncio.sleep(delay)
                else:
                    return None

    async def scrape_district(self, session: aiohttp.ClientSession, original_district: str, district: str):
        """Scrape all pages of a given district asynchronously with request limits."""
        url = self.build_page_url(original_district)

        async with self.semaphore:
            base_html = await self.fetch_page(session, url)
        if base_html is None:
            return

        pages = self.extract_page_numbers(BeautifulSoup(base_html, "lxml"))

        async def limited_page_process(page: int):
            async with self.page_semaphore:
                await self.scrape_page(session, original_district, district, page)

        tasks = [asyncio.create_task(limited_page_process(page))
                 for page in pages]

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                logger.error(
                    f"Error processing page in {self.source.name}: {result}")

    def extract_page_numbers(self, soup: BeautifulSoup) -> list[int]:
        """Extracts pagination page numbers from a BeautifulSoup object safely."""
        pages = [1]  # Always include the first page

        try:
            pagination_links: ResultSet[Tag] = soup.find_all(
                "a", class_="navi")
            if not pagination_links:
                return pages  # Only one page

            for tag in pagination_links[1:-1]:
                text = tag.get_text(strip=True)
                if text.isdigit():
                    pages.append(int(text))
        except Exception as e:
            logger.warning(
                f"Pagination parsing in {self.source.name} failed, defaulting to 1 page: {e}")

        return sorted(set(pages))

    async def limited_flat_process(self, *args, **kwargs):
        async with self.flat_semaphore:
            await self.process_flat(*args, **kwargs)

    async def scrape_page(self, session: aiohttp.ClientSession, original_district: str, district: str, page: int):
        """Scrape a single page and extract flat details asynchronously."""
        url = self.build_page_url(original_district, page)

        async with self.semaphore:
            html = await self.fetch_page(session, url)
        if html is None:
            return

        bs = BeautifulSoup(html, "lxml")
        descriptions = bs.select(FLAT_DESCRIPTION_SELECTOR)
        streets = bs.select(FLAT_STREET_SELECTOR)
        image_urls = bs.select(IMAGE_SELECTOR)

        tasks = []

        for i, (description, street_info) in enumerate(zip(descriptions, zip(*[iter(streets)] * SS_FLAT_PARAMS_SIZE))):
            tasks.append(asyncio.create_task(self.limited_flat_process(
                description, street_info, self.get_image_url(image_urls, i), district, session)))

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                logger.error(
                    f"Error processing flat in {self.source.name}: {result}")

    def build_page_url(self, district: str, page: int | None = None) -> str:
        base = f"https://www.ss.lv/real-estate/flats/{self.original_city_name}/{district}/{self.look_back_arg}/{self.platform_deal_type}/"
        if page and page > 1:
            return f"{base}page{page}.html"
        return base

    async def process_flat(self, description: Tag, streets: tuple[Tag], img_url: str, district: str, session: aiohttp.ClientSession):
        url = f"https://www.ss.lv{description.get('href')}"
        raw_info = [street.get_text() for street in streets]

        flat = SS_Flat(url, district, raw_info, self.deal_type, self.city_name)

        try:
            flat.create(self.flat_series)
        except Exception as e:
            logger.error("Error creating flat with id %s: %s", flat.id, e)
            return

        try:
            flat.validate()
        except Exception as e:
            logger.error("Error validating flat with id %s: %s", flat.id, e)
            return

        # TODO: move this to a separate task that will limit the amount of requests
        # flat.add_coordinates(await get_coordinates(flat.street, self.city_name))
        try:
            existing_flat = await get_flat(flat.id)
        except Exception as e:
            logger.error(e)
            return
        # Two options here
        # 1. existing_price is none -> flat is new
        # 2. existing_price is not none -> flat is existing, but need to check if price has changed
        matched_price = None
        if existing_flat:
            matched_price = find_flat_price(flat.price, existing_flat.prices)
            if matched_price:
                logger.info(
                    f"Flat with id {flat.id} and price {matched_price.price} aleady exists in the db. Skipping.")
                return

        flat.image_data = await flat.download_img(img_url, session)

        flat_orm = flat.to_orm()
        try:
            await upsert_flat(flat_orm, flat.price)
        except Exception as e:
            logger.error("Failed to upsert flat", extra={
                "source": self.source.name, "error": str(e), "flat_id": flat.id})
            return

        try:
            subscribers = await get_matching_filters_tg_user_ids(
                self.city_name, district, self.deal_type, rooms=flat.rooms, area=flat.area, price=flat.price, floor=flat.floor)
        except Exception as e:
            logger.error("Failed to get subscribers", extra={
                "source": self.source.name, "error": str(e), "flat_id": flat.id})
            return

        for subscriber in subscribers:
            try:
                if existing_flat is None:
                    await self.telegram_bot.send_flat_msg_with_limiter(flat, MessageType.FLATS, tg_user_id=subscriber)
                elif existing_flat is not None and matched_price is None:
                    await self.telegram_bot.send_flat_update_msg_with_limiter(flat, existing_flat.prices, tg_user_id=subscriber)
            except Exception as e:
                logger.error("Error send message to subscriber", extra={
                    "source": self.source.name, "error": str(e), "flat_id": flat.id, "subscriber": subscriber})
                continue

    async def scrape(self) -> None:
        connector = aiohttp.TCPConnector(
            limit_per_host=1, keepalive_timeout=40)
        async with aiohttp.ClientSession(connector=connector) as session:
            tasks = [asyncio.create_task(self.scrape_district(session, original_district, district))
                     for original_district, district in self.districts.items()]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    logger.error(
                        f"Error scraping district in {self.source.name}: {result}")

    def get_image_url(self, image_urls: ResultSet[Tag], i: int) -> str | None:
        if not image_urls or i >= len(image_urls):
            return None

        img_url: str = image_urls[i].get("src", "")

        if not img_url:
            return None

        return img_url.replace("th2", "800")
