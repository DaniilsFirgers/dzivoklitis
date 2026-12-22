"""The filter form (docs/filters, a Telegram Mini App): what it is opened with and what it sends back."""
import os
from decimal import Decimal
from html import escape
from typing import Literal, Optional
from urllib.parse import quote

from pydantic import BaseModel, field_validator, model_validator
from sqlalchemy.dialects.postgresql import Range

from scraper.schemas.shared import DealType
from shared_models import Filter

CITY = "Rīga"
DEAL_TYPES = {"sell": DealType.SELL, "rent": DealType.RENT}
# The form checks the same limits
MAX_VALUES = {"rooms": 20, "price": 100_000_000, "area": 999, "floor": 100}

Bounds = tuple[Optional[int], Optional[int]]


def form_url(flats_filter: Optional[Filter] = None) -> Optional[str]:
    """Address of the form, filled with a filter if one is given. None if it is not hosted yet."""
    base = os.getenv("FILTERS_APP_URL")
    if not base or flats_filter is None:
        return base or None
    return f"{base}?f={quote(FilterForm.from_orm_filter(flats_filter).model_dump_json())}"


class FilterForm(BaseModel):
    id: Optional[int] = None
    deal: Literal["sell", "rent"]
    district: str
    rooms: Bounds
    price: Bounds
    area: Bounds
    floor: Bounds

    @field_validator("rooms", "price", "area", "floor")
    @classmethod
    def check_order(cls, value: Bounds) -> Bounds:
        low, high = value
        if low is not None and high is not None and low > high:
            raise ValueError("lower bound is above the upper one")
        return value

    @model_validator(mode="after")
    def check_limits(self):
        for name, limit in MAX_VALUES.items():
            if any(v is not None and not 1 <= v <= limit for v in getattr(self, name)):
                raise ValueError(f"{name} is out of limits")
        return self

    @classmethod
    def from_orm_filter(cls, flats_filter: Filter) -> "FilterForm":
        # model_construct: filters added with SQL may be outside the form's limits
        return cls.model_construct(
            id=flats_filter.id,
            deal="sell" if flats_filter.deal_type == DealType.SELL.value else "rent",
            district=flats_filter.district,
            rooms=_to_bounds(flats_filter.room_range, whole=True),
            price=_to_bounds(flats_filter.price_range),
            area=_to_bounds(flats_filter.area_range),
            floor=_to_bounds(flats_filter.floor_range, whole=True))

    def to_columns(self) -> dict:
        return {
            "city": CITY,
            "deal_type": DEAL_TYPES[self.deal].value,
            "district": self.district,
            "room_range": _to_range(self.rooms),
            "price_range": _to_range(self.price),
            "area_range": _to_range(self.area),
            "floor_range": _to_range(self.floor),
        }


def _to_range(bounds: Bounds) -> Range:
    low, high = (None if v is None else Decimal(v) for v in bounds)
    return Range(low, high, bounds="[]")


def _to_bounds(value: Optional[Range], whole: bool = False) -> Bounds:
    if value is None or value.isempty:
        return None, None
    low, high = (None if v is None else int(v) for v in (value.lower, value.upper))
    # [2,4) means 2 or 3 rooms
    if whole and high is not None and not value.upper_inc:
        high -= 1
    return low, high


def filter_title(flats_filter: Filter) -> str:
    return f"{flats_filter.district}, {flats_filter.deal_type.lower()}"


def describe_filter(flats_filter: Filter) -> str:
    """One HTML line with the filter's limits."""
    form = FilterForm.from_orm_filter(flats_filter)
    parts = [
        _describe(form.rooms, "ist."),
        _describe(form.price, "€"),
        _describe(form.area, "m²"),
        _describe(form.floor, "stāvs"),
    ]
    return escape(", ".join(p for p in parts if p)) or "bez ierobežojumiem"


def _describe(bounds: Bounds, unit: str) -> str:
    low, high = (None if v is None else f"{v:,}".replace(",", " ") for v in bounds)
    if low is None and high is None:
        return ""
    if low == high:
        return f"{low} {unit}"
    if high is None:
        return f"no {low} {unit}"
    if low is None:
        return f"līdz {high} {unit}"
    return f"{low}–{high} {unit}"
