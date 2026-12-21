import asyncio
import re
import aiohttp
from bs4 import BeautifulSoup, ResultSet, Tag

from scraper.schemas.shared import DealType
from scraper.utils.config import Source, SsParserConfig
from scraper.database.crud import get_subscribers, mark_flat_seen, upsert_flat
from scraper.utils.img import ImageDownloader
from scraper.utils.telegram import MessageType, TelegramBot
from scraper.parsers.flat.ss import SS_Flat
from scraper.parsers.base import INVALID_LISTING_ERRORS, BaseParser
from scraper.utils.logger import logger


FLAT_DESCRIPTION_SELECTOR = "a.am"
FLAT_STREET_SELECTOR = "td.msga2-o.pp6"
IMAGE_SELECTOR = "img.isfoto.foto_list"
ADS_PER_PAGE = 30
SS_FLAT_PARAMS_SIZE = 7  # Number of street info tags per flat


class SludinajumuServissParser(BaseParser):
    def __init__(self, telegram_bot: TelegramBot,  config: SsParserConfig, deal_type: DealType):
        super().__init__(Source.SS, deal_type)
        self.original_city_name = config.city_name
        self.city_name = self.cities[self.original_city_name]
        self.look_back_arg = config.timeframe
        self.telegram_bot = telegram_bot
        self.img_downloader = ImageDownloader()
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
                        self.stats.page_errors += 1
                        return None
                    page_res = await response.text()
                    return page_res
            # a total timeout raises asyncio.TimeoutError, which is not an aiohttp.ClientError
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                logger.warning(
                    f"Failed to fetch page {url} - {e!r}. Attempt {retry + 1}/{retries}")
                if retry < retries - 1:
                    await asyncio.sleep(delay)

        self.stats.page_errors += 1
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
                    f"Error processing page in {self.source.name}", exc_info=result)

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
                    f"Error processing flat in {self.source.name}", exc_info=result)

    def build_page_url(self, district: str, page: int | None = None) -> str:
        base = f"https://www.ss.lv/real-estate/flats/{self.original_city_name}/{district}/{self.look_back_arg}/{self.platform_deal_type}/"
        if page and page > 1:
            return f"{base}page{page}.html"
        return base

    async def process_flat(self, description: Tag, street_info: tuple[Tag], img_url: str, district: str, session: aiohttp.ClientSession):
        """Process a single flat description and store it in the database."""
        self.stats.seen += 1
        try:
            flat = SS_Flat.from_raw(
                self.deal_type, street_info, self.flat_series, district, self.city_name, description)
        except INVALID_LISTING_ERRORS as e:
            self.stats.invalid += 1
            logger.warning(f"Skipping invalid {self.source.name} listing: {e!r}")
            return

        # Skip already known flat/price pairs before doing any image work
        if await mark_flat_seen(flat.id, flat.url, flat.price):
            self.stats.known += 1
            return

        img = await self.img_downloader.download(img_url, session=session)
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
                        f"Error scraping district in {self.source.name}", exc_info=result)

    async def list_active_ads(self) -> tuple[set[str], int]:
        urls: set[str] = set()
        expected = 0

        async with aiohttp.ClientSession() as session:
            for district in self.districts:
                base = f"https://www.ss.lv/real-estate/flats/{self.original_city_name}/{district}/{self.platform_deal_type}/"
                page, last_page = 1, 1
                while page <= last_page:
                    url = base if page == 1 else f"{base}page{page}.html"
                    html = await self._check_request(lambda: self.fetch_page(session, url))
                    if page == 1:
                        # only nearby pages are linked, but "previous" on page 1 links to the last one
                        last_page = max(
                            [int(n) for n in re.findall(r"/page(\d+)\.html", html)], default=1)
                        expected += (last_page - 1) * ADS_PER_PAGE
                    for link in BeautifulSoup(html, "lxml").select(FLAT_DESCRIPTION_SELECTOR):
                        urls.add(f"https://www.ss.lv{link.get('href')}")
                    page += 1

        return urls, expected

    def get_image_url(self, image_urls: ResultSet[Tag], i: int) -> str | None:
        if not image_urls or i >= len(image_urls):
            return None

        img_url: str = image_urls[i].get("src", "")

        if not img_url:
            return None

        return img_url.replace("th2", "800")
