import asyncio

import requests
from cloudscraper import CloudScraper


class LockedScraper:
    """
    Async wrapper around a cloudscraper session.

    CloudScraper is a requests.Session, which is not thread-safe (shared cookies,
    connection pool and Cloudflare challenge state), so requests are run in a worker
    thread one at a time. An asyncio.Lock is used so waiting callers don't occupy
    threads from the default executor.
    """

    def __init__(self, scraper: CloudScraper):
        self._scraper = scraper
        self._lock = asyncio.Lock()

    async def get(self, url: str, **kwargs) -> requests.Response:
        # don't pass stream=True: the body would then be read later, outside the
        # lock and on the event loop thread
        async with self._lock:
            return await asyncio.to_thread(self._scraper.get, url, **kwargs)
