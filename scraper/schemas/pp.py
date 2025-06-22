from enum import Enum
from typing import Optional
from typing_extensions import TypedDict, List, Union


class AdFilter(TypedDict, total=False):
    id: int
    name: str


class FilterValue(TypedDict, total=False):
    id: int


class AdFilterValue(TypedDict, total=False):
    textValue: Optional[Union[int, str]]  # now can be int, str, or None
    value: Optional[FilterValue]          # value can be dict or None
    filter: Optional[AdFilter]            # filter can also be None or missing


class Parent(TypedDict, total=False):
    id: int
    name: str


class Region(TypedDict, total=False):
    id: int
    name: str
    parent: Optional[Parent]


class PublicLocation(TypedDict, total=False):
    coordinateX: Optional[float]
    coordinateY: Optional[float]
    address: Optional[str]
    region: Region


class PriceType(TypedDict):
    id: int
    name: str


class PriceHistory(TypedDict):
    value: str
    timestamp: str
    priceType: PriceType


class Price(TypedDict, total=False):
    value: str
    priceType: PriceType
    priceHistory: List[PriceHistory]


class Thumbnail(TypedDict):
    extension: str
    storageId: str


class Flat(TypedDict, total=False):
    publicLocation: PublicLocation
    frontUrl: str
    adFilterValues: List[AdFilterValue]
    prices: List[Price]
    publishDate: str
    thumbnail: Thumbnail


class Content(TypedDict, total=False):
    data: List[Flat]
    count: int


class City24ResFlatsDict(TypedDict, total=False):
    content: Content


class PriceType(Enum):
    SELL_FULL = 1
    SELL_SQUARE = 15
    RENT_MONTHLY = 5
    RENT_DAILY = 3
