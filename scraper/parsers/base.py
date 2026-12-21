import ctypes
import gc
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable, Dict, Optional, TypeVar
import asyncio

from scraper.database.crud import record_active_ads
from scraper.schemas.shared import DealType
from scraper.utils.config import PlatformMapping, Settings, Source
from scraper.utils.logger import logger

UNKNOWN = "Nezināms"

# Errors raised while turning a raw listing into a flat. These mean the site sent
# data we can't use (missing fields, failed validation), not a bug in our code.
# pydantic's ValidationError is a ValueError subclass.
INVALID_LISTING_ERRORS = (ValueError, KeyError, TypeError,
                          AttributeError, IndexError)

# Alert the admin when at least this share of listings in a run failed
FAILURE_RATE_ALERT_THRESHOLD = 0.3
MIN_LISTINGS_FOR_RATE_ALERT = 10

# Pause between requests of the nightly check, to stay light on the portals
CHECK_REQUEST_DELAY = 1.0
CHECK_REQUEST_ATTEMPTS = 3
# Ads move between pages while we read them, so allow a small shortfall
MIN_CHECK_COVERAGE = 0.9

T = TypeVar("T")


def rss_mb() -> float:
    """Resident memory of this process in MB (0 if /proc is unavailable)."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    return 0.0


def release_memory() -> None:
    """Collect garbage and hand freed heap pages back to the OS.

    glibc keeps freed memory from many small allocations (image buffers, parsed
    pages) in its arenas, so RSS creeps up over weeks even without a real leak.
    """
    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


@dataclass
class RunStats:
    """Counters for a single scrape run."""
    seen: int = 0  # listings that reached process_flat
    invalid: int = 0  # listings the site sent in a shape we can't parse
    skipped: int = 0  # listings intentionally ignored (e.g. too old)
    known: int = 0  # flat/price pair already in the db
    saved: int = 0  # new flats or price changes written to the db
    page_errors: int = 0  # page/API requests that failed after retries

    @property
    def failed(self) -> int:
        """Listings that raised an unexpected error before being saved."""
        return self.seen - self.invalid - self.skipped - self.known - self.saved

    def __str__(self) -> str:
        return (f"seen={self.seen} saved={self.saved} known={self.known} skipped={self.skipped} "
                f"invalid={self.invalid} failed={self.failed} page_errors={self.page_errors}")


class BaseParser:
    def __init__(self, source: Source, deal_type: DealType):
        self.source = source
        self.deal_type = deal_type
        self.cities, self.districts, self.flat_series, self.platform_deal_type = self.get_settings()
        self.semaphore = asyncio.Semaphore(15)
        self.stats = RunStats()
        self._scrape_task: asyncio.Task | None = None
        self._last_run_healthy = True

    @property
    def label(self) -> str:
        return f"{self.source.name} {self.deal_type.value}"

    async def run(self):
        if self._scrape_task is not None and not self._scrape_task.done():
            logger.warning(f"{self.label} previous run still in progress, skipping")
            return
        # keep a reference so the task isn't garbage collected mid-run
        self._scrape_task = asyncio.create_task(self._scrape_with_report())

    async def _scrape_with_report(self) -> None:
        """Run a scrape, then log a summary and alert the admin when the parser breaks or recovers."""
        self.stats = RunStats()
        started = time.monotonic()
        error: Optional[Exception] = None

        try:
            await self.scrape()
        except asyncio.CancelledError:
            logger.warning(f"{self.label} scrape was cancelled")
            raise
        except Exception as e:
            error = e
            logger.exception(f"{self.label} scrape failed")

        before = rss_mb()
        release_memory()
        logger.info(
            f"{self.label} run finished in {time.monotonic() - started:.0f}s: {self.stats} "
            f"rss={before:.0f}MB->{rss_mb():.0f}MB")

        problem = self._find_problem(error)
        if problem and self._last_run_healthy:
            await self._alert_admin(f"⚠️ {self.label} scraper problem: {problem}\n{self.stats}")
        elif not problem and not self._last_run_healthy:
            await self._alert_admin(f"✅ {self.label} scraper recovered\n{self.stats}")
        self._last_run_healthy = problem is None

    def _find_problem(self, error: Optional[Exception]) -> Optional[str]:
        """Return a short description of what went wrong in the last run, or None if it looks healthy."""
        if error is not None:
            return f"crashed with {error!r}"

        s = self.stats
        if s.seen == 0 and s.page_errors > 0:
            return f"no listings scraped, {s.page_errors} page request(s) failed"

        broken = s.invalid + s.failed
        if s.seen >= MIN_LISTINGS_FOR_RATE_ALERT and broken / s.seen > FAILURE_RATE_ALERT_THRESHOLD:
            return f"{broken}/{s.seen} listings could not be processed"

        return None

    async def check_active_ads(self) -> None:
        """Compare stored flats with everything the portal lists now, to find removed ads.

        An incomplete list would make active ads look removed, so it is discarded.
        """
        started_at = datetime.now(timezone.utc)
        try:
            active_urls, expected = await self.list_active_ads()
            if not active_urls or len(active_urls) < expected * MIN_CHECK_COVERAGE:
                raise ValueError(
                    f"incomplete list: {len(active_urls)} ads, expected about {expected}")
            found, returned, removed = await record_active_ads(
                self.source.value, self.deal_type.value, active_urls, started_at)
        except Exception as e:
            logger.exception(f"{self.label} active ads check failed")
            await self._alert_admin(
                f"⚠️ {self.label} nightly check failed, nothing was marked as removed: {e!r}"[:1000])
            return
        finally:
            release_memory()

        logger.info(
            f"{self.label} active ads check: listed={len(active_urls)} found={found} returned={returned} removed={removed}")

    async def list_active_ads(self) -> tuple[set[str], int]:
        """Return urls of all ads the portal lists now, and roughly how many there should be."""
        raise NotImplementedError

    async def _check_request(self, request: Callable[[], Awaitable[Optional[T]]]) -> T:
        """Run one nightly check request with a pause and retries. None counts as a failure."""
        for attempt in range(1, CHECK_REQUEST_ATTEMPTS + 1):
            await asyncio.sleep(CHECK_REQUEST_DELAY * attempt)
            try:
                result = await request()
                if result is not None:
                    return result
                error = "no response"
            except Exception as e:
                error = repr(e)
            logger.warning(
                f"{self.label} active ads check: attempt {attempt}/{CHECK_REQUEST_ATTEMPTS} failed: {error}")
        raise ConnectionError(f"request failed {CHECK_REQUEST_ATTEMPTS} times, last error: {error}")

    async def _alert_admin(self, text: str) -> None:
        # subclasses set self.telegram_bot; not imported here to avoid a circular import
        try:
            await self.telegram_bot.notify_admin(text)
        except Exception:
            logger.exception(f"{self.label} failed to alert admin")

    def get_settings(self) -> tuple[Dict[str, str], Dict[str, str], Dict[str, str], str]:
        """Get the settings from the settings.json file.
        \n Returns:
            tuple[Dict[str, str], Dict[str, str], Dict[str, str], str]: A tuple of cities,districts, flat series and platform deal type.
        """
        with open("/app/settings.json", "r", encoding="utf-8") as file:
            data = json.load(file)

        settings = Settings(
            cities=PlatformMapping(**data["cities"]),
            districts=PlatformMapping(**data["districts"]),
            deal_types=PlatformMapping(**data["deal_types"]),
            flat_series=PlatformMapping(**data["flat_series"]))

        districts = self._get_dict(
            self.source, settings.districts, "districts")

        deal_types = self._get_dict(
            self.source, settings.deal_types, "deal_types")
        # match paltform deal type with the one passed in the constructor (one we save to the db)
        platform_deal_type = next(
            (k for k, v in deal_types.items() if v == self.deal_type.value), None)
        if platform_deal_type is None:
            raise ValueError(
                f"Deal type {self.deal_type.value} not found for platform {self.source.value}")

        flat_series = self._get_dict(
            self.source, settings.flat_series, "flat_series")
        cities = self._get_dict(
            self.source, settings.cities, "cities")

        return (cities, districts, flat_series, platform_deal_type)

    def _get_dict(self, source: Source, platform_mapping: PlatformMapping, dict_name: str) -> Dict[str, str]:
        external_map: Dict[str, str] = getattr(platform_mapping, source.value)
        if external_map is None:
            raise ValueError(f"{dict_name} for {source} not found")
        return self._map_dicts(external_map, platform_mapping.reference, dict_name)

    def _map_dicts(self, external_map: Dict[str, str], reference: Dict[str, str], dict_name: str) -> Dict[str, str]:
        """Helper function to map external IDs to internal names."""
        mapped_dict = {}

        for ext_id, internal_id in external_map.items():
            internal_name = reference.get(internal_id)
            if internal_name is None:
                logger.error(
                    f"{dict_name} with external id {ext_id} not found")
                continue
            mapped_dict[ext_id] = internal_name

        return mapped_dict

    async def scrape(self) -> None:
        raise NotImplementedError
