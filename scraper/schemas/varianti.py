from typing import Optional
from typing_extensions import TypedDict, List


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
    date_create: Optional[int]
    date_update: Optional[int]


class Address(TypedDict):
    city_id: Optional[int]
    street: Optional[str]
    house: Optional[str]
    street_id: Optional[int]
    apartment: Optional[str]


class Flat(TypedDict, total=False):
    valid_from: Optional[int]
    id: Optional[int]
    valid_till: Optional[int]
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
