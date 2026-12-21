import hashlib
from zoneinfo import ZoneInfo
from datetime import datetime
from typing import Optional
from scraper.utils.config import Source
from decimal import ROUND_HALF_UP, Decimal
from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from scraper.parsers.base import UNKNOWN
from scraper.schemas.shared import Coordinates
from scraper.utils.meta import safe_decimal
from shared_models import Price, Flat


class FlatModel(BaseModel):
    id: str
    url: str
    source: Source
    deal_type: str
    price: int
    rooms: int
    city: str
    district: Optional[str]
    street: Optional[str]
    series: Optional[str]
    area: Decimal
    floor: Optional[int] = None
    floors_total: Optional[int] = None
    price_per_m2: Decimal
    coordinates: Coordinates = Field(
        default_factory=lambda: Coordinates(0.0, 0.0))
    image_data: Optional[bytes] = b""
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(ZoneInfo("UTC")))
    last_seen_at: Optional[datetime] = None
    removed_at: Optional[datetime] = None

    @field_validator("floor", "floors_total", mode="before")
    def check_positive_int(cls, v, info: ValidationInfo):
        if v is not None and v < 1:
            raise ValueError(f"{info.field_name} must be at least 1")
        return v

    @field_validator("area", mode="before")
    def check_area(cls, v):
        if v is not None:
            if v <= 0:
                raise ValueError("Area must be greater than 0")
            if v >= 1000:
                raise ValueError("Area must be less than 1000")
        return v

    @field_validator("rooms", "price", "price_per_m2", mode="before")
    def check_positive(cls, v, info: ValidationInfo):
        if v is not None and v <= 0:
            raise ValueError(f"{info.field_name} must be greater than 0")
        return v

    @field_validator("street", mode="before")
    def check_and_normalize_street(cls, v: str):
        if not v or v is None:
            return UNKNOWN
        return v.strip()

    @field_validator("series", mode="before")
    def check_and_normalize_series(cls, v: str):
        if not v:
            return UNKNOWN
        return v.strip()

    @field_validator("district", mode="before")
    def check_and_normalize_district(cls, v: str):
        if not v:
            return UNKNOWN
        return v.strip()

    @model_validator(mode="after")
    def check_floor_logic(self):
        if self.floor and self.floors_total and self.floor > self.floors_total:
            raise ValueError("Floor cannot be greater than total floors")
        return self

    def street_for_id(self) -> str:
        """Street as used in the id. Override to change how it is stored without changing ids."""
        return self.street

    @model_validator(mode="after")
    def generate_id(self):
        if len(self.id) > 0:
            return self
        key_fields = (
            f"{self.source.value}-"
            f"{self.deal_type}-"
            f"{self.district}-"
            f"{self.street_for_id()}-"
            f"{self.series}-"
            f"{self.rooms}-"
            f"{self.area}-"
            f"{self.floor}-"
            f"{self.floors_total}"
        )
        self.id = hashlib.md5(key_fields.encode()).hexdigest()

        return self

    @model_validator(mode="after")
    def validate_coordinates(self):
        if not isinstance(self.coordinates, Coordinates):
            raise ValueError(
                "Coordinates must be an instance of Coordinates")
        if self.coordinates.latitude is None or self.coordinates.longitude is None:
            raise ValueError(
                "Coordinates must have latitude and longitude")
        return self

    def to_orm(self) -> Flat:
        return Flat(
            flat_id=self.id,
            source=self.source.value,
            deal_type=self.deal_type,
            created_at=self.created_at,
            last_seen_at=datetime.now(ZoneInfo("UTC")),
            url=self.url,
            city=self.city,
            district=self.district,
            street=self.street,
            rooms=self.rooms,
            floors_total=self.floors_total,
            floor=self.floor,
            area=self.area,
            series=self.series,
            location=f"POINT({self.coordinates.longitude} {self.coordinates.latitude})",
            image_data=self.image_data,
        )

    @classmethod
    def from_orm(cls, flat: Flat) -> "FlatModel":
        last_update: Optional[Price] = max(
            flat.prices or [], key=lambda x: x.updated_at, default=None)

        price = last_update.price if last_update else 0
        area = flat.area or 0

        if price and area:
            price_per_m2 = (safe_decimal(price) / safe_decimal(area)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        else:
            price_per_m2 = None

        return cls(
            url=flat.url,
            district=flat.district,
            city=flat.city,
            source=Source(flat.source),
            deal_type=flat.deal_type,
            id=flat.flat_id,
            price=price,
            rooms=flat.rooms,
            street=flat.street,
            area=float(flat.area) if flat.area else None,
            floor=flat.floor,
            floors_total=flat.floors_total,
            series=flat.series,
            price_per_m2=price_per_m2,
            latitude=0,  # TODO: please adjust and use shapely if accordinates are available
            longitude=0,  # TODO: please adjust and use shapely if accordinates are available
            image_data=flat.image_data,
            created_at=flat.created_at,
            last_seen_at=flat.last_seen_at,
            removed_at=flat.removed_at,
        )

    def set_img_data(self, img_data: Optional[bytes]) -> None:
        """Set image data for the flat"""
        if img_data:
            self.image_data = img_data
