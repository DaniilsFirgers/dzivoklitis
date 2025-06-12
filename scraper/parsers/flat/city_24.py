import asyncio
from typing import Dict
from cloudscraper import CloudScraper
from fake_useragent import UserAgent
import pyvips

from scraper.parsers.base import UNKNOWN
from scraper.parsers.flat.base import Flat
from scraper.schemas.city_24 import Flat as City24Flat
from scraper.utils.config import Source
from scraper.schemas.shared import Coordinates, DealType
from scraper.utils.meta import convert_dt_to_utc, try_parse_int


class City24_Flat(Flat):
    def __init__(self, district_name: str,  deal_type: DealType, flat: City24Flat, city: str):
        super().__init__(url=self.format_url(flat["friendly_id"], deal_type), district=district_name,
                         source=Source.CITY_24, deal_type=deal_type.value)
        self.flat = flat
        self.city = city

    def create(self, unified_flat_series: Dict[str, str]):
        self.price_per_m2 = self.flat["price_per_unit"]
        self.area = try_parse_int(self.flat["property_size"])
        self.price = try_parse_int((self.price_per_m2 * self.area))
        self.rooms = self.flat["room_count"]
        self.street = self.get_street_name()
        self.floor, self.floors_total = self.get_floors()
        self.series = self.get_series_type(unified_flat_series)
        self.id = self.create_id()
        self.add_coordinates(self.get_coordinates())
        self.created_at = convert_dt_to_utc(self.flat["date_published"])

    def get_floors(self) -> tuple[int, int]:
        floor = self.flat["attributes"]["FLOOR"]
        floors_total = self.flat["attributes"]["TOTAL_FLOORS"]

        # handle different cases :)
        if floor is None or floors_total is None:
            raise ValueError(
                f"Either floor and floors_total is missing for flat in {self.source.value} scraper")
        if floor == 0 or floors_total == 0:
            raise ValueError(
                f"Either floor or floors_total is 0 for flat in {self.source.value} scraper")

        if floor > floors_total:
            return floors_total, floor

        return floor, floors_total

    def get_street_name(self) -> str:
        if self.flat["address"].get("house_number") is not None:
            return f'{self.flat["address"]["street_name"] or UNKNOWN} {self.flat["address"]["house_number"]}'
        return self.flat["address"]["street_name"] or UNKNOWN

    def get_series_type(self, unified_flat_series: Dict[str, str]) -> str:
        if self.flat["attributes"].get("HOUSE_TYPE") is None or len(self.flat["attributes"]["HOUSE_TYPE"]) <= 0:
            return UNKNOWN

        if self.flat["attributes"]["HOUSE_TYPE"][0] in unified_flat_series:
            return unified_flat_series[self.flat["attributes"]["HOUSE_TYPE"][0]]

        return UNKNOWN

    def get_coordinates(self) -> Coordinates:
        latitude = self.flat["latitude"] or 0
        longitude = self.flat["longitude"] or 0
        return Coordinates(latitude, longitude)

    def format_img_url(self) -> str:
        if self.flat["main_image"] is None:
            raise ValueError(
                f"Main image is missing for flat {self.id} in {self.source.value} scraper")
        if self.flat["main_image"]["url"] is None:
            raise ValueError(
                f"Main image url is missing for flat {self.id} in {self.source.value} scraper")
        url = self.flat["main_image"]["url"]
        return url.replace("{fmt:em}", "14")

    def format_url(self, id: str, deal_type: DealType) -> str:
        if deal_type == DealType.RENT:
            return f"https://www.city24.lv/real-estate/apartments-for-rent/riga/{id}"

        return f"https://www.city24.lv/real-estate/apartments-for-sale/riga/{id}"

    async def download_img(self, img_url: str, scraper: CloudScraper) -> bytes:
        if not img_url:
            return None

        headers = {
            "User-Agent": UserAgent().random,
            "Accept-Encoding": "gzip, deflate, br, zstd",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.city24.lv/",
            "Origin": "https://www.city24.lv",
            "Connection": "keep-alive",
        }

        response = await asyncio.to_thread(
            scraper.get,
            img_url,
            headers=headers,
            timeout=10,
            stream=True
        )

        if response.status_code != 200:
            raise ValueError(
                f"Failed to download image from {img_url}, status code: {response.status_code}")

        img_data = response.content

        # Image processing remains sync-safe
        image = pyvips.Image.new_from_buffer(img_data, "")
        image = image.thumbnail_image(303)
        resized_image_file = image.write_to_buffer(".jpg")

        return resized_image_file
