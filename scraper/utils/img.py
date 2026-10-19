import aiohttp
import asyncio
import pyvips
from typing import Optional

from scraper.utils.locked_scraper import LockedScraper
from scraper.utils.logger import logger
from scraper.utils.user_agent import user_agent

# libvips caches recent operations (~100MB by default); in a long-running
# process that only grows RSS, so disable it
pyvips.cache_set_max(0)


class ImageDownloader:
    def __init__(self):
        self.headers = {
            "User-Agent": user_agent.random,
            "Accept-Encoding": "gzip, deflate, br, zstd",
            "Accept-Language": "en-US,en;q=0.9",
        }

    async def _fetch_with_aiohttp(self, url: str, session: aiohttp.ClientSession) -> Optional[bytes]:
        try:
            async with session.get(url, headers=self.headers, timeout=aiohttp.ClientTimeout(total=10)) as response:
                if response.status != 200:
                    logger.warning(
                        f"[IMG] AIOHTTP failed ({response.status}): {url}")
                    return
                return await response.read()
        except Exception:
            logger.exception(f"[IMG] AIOHTTP error for {url}")
            return None

    async def _fetch_with_cloudscraper(self, url: str, scraper: LockedScraper) -> Optional[bytes]:
        extended_headers = {
            **self.headers,
            "Connection": "keep-alive",
        }

        try:
            response = await scraper.get(url, headers=extended_headers, timeout=10)
            if response.status_code != 200:
                logger.warning(
                    f"[IMG] CloudScraper failed ({response.status_code}): {url}")
                return None
            return response.content
        except Exception:
            logger.exception(f"[IMG] CloudScraper error for {url}")
            return None

    def _process_image(self, img_data: bytes, size: int = 303) -> Optional[bytes]:
        try:
            image = pyvips.Image.new_from_buffer(img_data, "")
            image = image.thumbnail_image(size)
            return image.write_to_buffer(".jpg")
        except Exception:
            logger.exception("[IMG] Image processing failed")
            return None

    async def download(
        self,
        url: str,
        size: int = 303,
        session: Optional[aiohttp.ClientSession] = None,
        scraper: Optional[LockedScraper] = None
    ) -> Optional[bytes]:
        if not url:
            logger.debug("Empty image URL passed to download()")
            return None

        img_data = None

        if session is not None:
            img_data = await self._fetch_with_aiohttp(url, session)
        elif scraper is not None:
            img_data = await self._fetch_with_cloudscraper(url, scraper)
        else:
            raise ValueError(
                "You must provide either a session (aiohttp) or scraper (cloudscraper)")

        if not img_data:
            return None

        return await asyncio.to_thread(self._process_image, img_data, size)
