from typing_extensions import TypedDict, Optional


class MainImageDict(TypedDict):
    url:  Optional[str]


class AddressDict(TypedDict, total=False):  # `total=False` makes fields optional
    house_number: Optional[str]
    street_name: Optional[str]
    district_name: Optional[str]


class AttributesDict(TypedDict, total=False):
    HOUSE_TYPE: Optional[list[str]]
    FLOOR: Optional[int]
    TOTAL_FLOORS: Optional[int]
    ON_LAST_FLOOR:  Optional[bool]


class Flat(TypedDict, total=False):
    main_image: MainImageDict
    date_published: str
    latitude: Optional[float]
    longitude: Optional[float]
    price:  Optional[str]
    price_per_unit: Optional[float]
    property_size: Optional[float]
    friendly_id:  Optional[str]
    address: AddressDict
    room_count:  Optional[int]
    attributes: AttributesDict
