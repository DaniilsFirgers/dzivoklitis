from typing import Optional, Union
from typing_extensions import TypedDict, List

# the API sends dates as ISO strings; older versions sent unix timestamps
Date = Union[str, int]


class Image(TypedDict):
    small: Optional[str]
    original: Optional[str]


class Object(TypedDict, total=False):
    area:  Optional[float]
    price: Optional[float]
    price_per_m: Optional[float]
    floor:  Optional[int]
    floors_count: Optional[int]
    rooms_count:  Optional[int]
    flat_building_type: Optional[int]
    date_create: Optional[Date]
    date_update: Optional[Date]


class Address(TypedDict):
    city_id: Optional[int]
    street: Optional[str]
    house: Optional[str]
    street_id: Optional[int]
    apartment: Optional[str]


class Flat(TypedDict, total=False):
    valid_from: Optional[Date]
    id: Optional[int]
    valid_till: Optional[Date]
    address_name: Optional[str]
    address: Optional[Address]
    latitude: Optional[float]
    longitude: Optional[float]
    deal_type: Optional[int]
    category_type: Optional[int]
    object: Optional[Object]
    images: Optional[List[Image]]


class Result(TypedDict, total=False):
    pages: int
    total: int
    list: List[Flat] | None


class VariantiRes(TypedDict, total=False):
    statusCode: str
    errorCodes: List[str]
    errorDescriptions: List[str]
    result: Result
