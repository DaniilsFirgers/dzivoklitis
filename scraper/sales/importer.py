"""Import registered flat sales from the State Land Service (VZD) open data.

https://data.gov.lv/dati/lv/dataset/darijumi-ar-telpu-grupam, licence CC BY 4.0,
updated once a month around the 10th.
"""
import asyncio
import csv
import re
import tempfile
from datetime import date
from itertools import islice
from pathlib import Path
from typing import Iterator, Optional

import aiohttp

from scraper.database.crud import get_sales_version, replace_flat_sales
from scraper.parsers.base import release_memory
from scraper.sales.address import split_address
from scraper.utils.logger import logger
from scraper.utils.telegram import TelegramBot

DATASET_URL = "https://data.gov.lv/dati/api/3/action/package_show?id=darijumi-ar-telpu-grupam"
CITY = "Rīga"
CITY_CADASTRE_PREFIX = "0100"
BATCH_SIZE = 1000
# Increase when parsing or address matching changes, so stored sales are imported again
IMPORT_FORMAT = 1
# Every sale should have coordinates; fewer means the two files don't belong together
MIN_LOCATED_SHARE = 0.9


async def import_flat_sales(telegram_bot: TelegramBot) -> None:
    """Refresh the stored sales if a new version of the open data was published."""
    try:
        await _import_if_updated()
    except Exception as e:
        logger.exception("Flat sales import failed")
        await telegram_bot.notify_admin(
            f"⚠️ Flat sales import failed, the previous data is kept: {e!r}"[:1000])
    finally:
        release_memory()


async def _import_if_updated() -> None:
    timeout = aiohttp.ClientTimeout(total=1800, sock_connect=30, sock_read=60)
    async with aiohttp.ClientSession(timeout=timeout, raise_for_status=True) as session:
        async with session.get(DATASET_URL) as response:
            resources = (await response.json())["result"]["resources"]

        deals = _find_csv(resources, "tg_darijumi")
        points = _find_csv(resources, "tg_koordinatas")
        version = " ".join([f"v{IMPORT_FORMAT}", *(
            str(r.get("last_modified") or r["url"]) for r in (deals, points))])
        if version == await get_sales_version():
            logger.info("Flat sales are up to date")
            return

        with tempfile.TemporaryDirectory() as tmp:
            deals_path, points_path = Path(tmp, "deals.csv"), Path(tmp, "points.csv")
            await _download(session, deals["url"], deals_path)
            await _download(session, points["url"], points_path)

            locations = await asyncio.to_thread(read_locations, points_path)
            sales = read_sales(deals_path, locations)

            async def batches():
                # parsing takes seconds, so keep it off the event loop
                while batch := await asyncio.to_thread(lambda: list(islice(sales, BATCH_SIZE))):
                    yield batch

            count = await replace_flat_sales(batches(), version)
    logger.info(f"Imported {count} flat sales")


def _find_csv(resources: list[dict], name: str) -> dict:
    for resource in resources:
        if re.search(rf"/{name}[^/]*\.csv$", resource["url"]):
            return resource
    raise ValueError(f"No {name} CSV in the open data set")


async def _download(session: aiohttp.ClientSession, url: str, path: Path) -> None:
    async with session.get(url) as response:
        with open(path, "wb") as file:
            async for chunk in response.content.iter_chunked(1 << 20):
                file.write(chunk)


def _read_csv(path: Path) -> Iterator[dict[str, str]]:
    with open(path, encoding="utf-8-sig", newline="") as file:
        yield from csv.DictReader(file)


def read_locations(path: Path) -> dict[int, tuple[float, float]]:
    """Return (longitude, latitude) of the city's sales by deal id."""
    return {
        int(row["DeaId"]): (float(row["DdE"]), float(row["DdN"]))
        for row in _read_csv(path)
        if row["PregCadNr"].startswith(CITY_CADASTRE_PREFIX) and row["DdN"] and row["DdE"]
    }


def read_sales(path: Path, locations: dict[int, tuple[float, float]]) -> Iterator[dict]:
    """Yield the city's sales of one whole flat as flat_sales rows."""
    seen: set[int] = set()
    located = 0
    for row in _read_csv(path):
        if row["ArCity"] != CITY or not _is_whole_flat(row):
            continue
        deal_id = int(row["DeaId"])
        if deal_id in seen:
            continue
        seen.add(deal_id)
        if deal_id in locations:
            located += 1
            if sale := _to_sale(deal_id, row, *locations[deal_id]):
                yield sale

    if located < len(seen) * MIN_LOCATED_SHARE:
        raise ValueError(f"only {located} of {len(seen)} sales have coordinates")


def _is_whole_flat(row: dict[str, str]) -> bool:
    """The price is for the whole deal, so shares and deals with several units are no use."""
    return (row["ObjType"] == "Dz"
            and row["FlatCount"] == "1"
            and row["PregCount"] == "0"
            and row["PregShareParts"] == row["PregNrOfShares"])


def _to_sale(deal_id: int, row: dict[str, str], longitude: float, latitude: float) -> Optional[dict]:
    price, area = _number(row["DeaAmount"]), _number(row["FlatTotalArea"])
    address = row["Std"].split(",")[0].split(" - ")[0].strip()
    street, house = split_address(address)
    sold_at = date.fromisoformat(row["DeaDate"][:10])
    if not price or round(price) < 1 or not area or not street or not house:
        return None
    # a mistyped future date would move the period every lookup searches in
    if sold_at > date.today():
        return None
    # a building finished in parts lists several years
    year = re.match(r"\d{4}", row["BuiExploitYear"])
    return {
        "deal_id": deal_id,
        "sold_at": sold_at,
        "price": round(price),
        "area": round(area, 2),
        "rooms": int(_number(row["PreCount"]) or 0),
        "floor": _integer(row["PregFloorMin"]),
        "floors_total": _integer(row["BuiGroundFloor"]),
        "build_year": int(year[0]) if year else None,
        "address": address,
        "street_key": street,
        "house_key": house,
        "location": f"SRID=4326;POINT({longitude} {latitude})",
    }


def _number(value: str) -> Optional[float]:
    return float(value.replace(",", ".")) if value else None


def _integer(value: str) -> Optional[int]:
    number = _number(value)
    return None if number is None else int(number)
