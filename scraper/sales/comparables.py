"""Find registered sales comparable to an advertised flat and describe them for Telegram."""
from dataclasses import dataclass, field
from datetime import date, timedelta
from html import escape
from statistics import median, quantiles
from typing import Optional

from scraper.database.crud import (
    find_sales_in_building, find_sales_near, find_street_buildings, find_street_keys,
    get_flat_coordinates, get_last_sale_date)
from scraper.sales.address import nearest_house, pick_street, split_address, without_initial
from shared_models import Flat, FlatSale

MONTHS = 24
AREA_TOLERANCE = 0.2
# Widen the circle only until there are enough sales to compare with
RADII_M = (500, 1000, 2000)
ENOUGH_SALES = 5
# Cheaper "sales" are mostly transfers between relatives and similar deals
MIN_PRICE_PER_M2 = 150
MAX_LISTED_NEARBY = 7
MAX_LISTED_IN_BUILDING = 5

# Prices differ a lot between these, even on the same street
BUILD_PERIODS = {"prewar": (0, 1944), "soviet": (1945, 1995), "new": (1996, 9999)}
SERIES_PERIODS = {
    "Pirmskara ēka": "prewar",
    "Jaunbūve": "new",
    **dict.fromkeys(("103", "104", "119", "467", "602", "Čehu projekts", "Hruščovka",
                     "Mazģimeņu projekts", "Lietuviešu projekts", "Staļinka", "Brežņevka"), "soviet"),
}


@dataclass
class Comparables:
    nearby: list[FlatSale] = field(default_factory=list)
    radius: int = 0
    in_building: list[FlatSale] = field(default_factory=list)
    # flats of any size, empty if there are too few to compare with
    building_recent: list[FlatSale] = field(default_factory=list)
    located: bool = True
    approximate: bool = False
    data_until: Optional[date] = None


def price_per_m2(sale: FlatSale) -> float:
    return sale.price / float(sale.area)


def _period(build_year: Optional[int], series: str) -> Optional[tuple[int, int]]:
    if build_year:
        return next(p for p in BUILD_PERIODS.values() if p[0] <= build_year <= p[1])
    return BUILD_PERIODS.get(SERIES_PERIODS.get(series, ""))


async def find_comparables(flat: Flat) -> Comparables:
    result = Comparables(data_until=await get_last_sale_date())
    if result.data_until is None:
        return result

    # counted from the newest data, which is published with a delay
    sold_after = result.data_until - timedelta(days=round(MONTHS * 30.44))
    point, build_year, neighbour = None, None, None
    street, house = split_address(flat.street)
    street_key = pick_street(street, await find_street_keys(without_initial(street))) if street else None
    if street_key and house:
        buildings = await find_street_buildings(street_key)
        if house in buildings:
            point, build_year = buildings[house]
            result.in_building = await find_sales_in_building(
                street_key, house, MIN_PRICE_PER_M2)
            recent = [s for s in result.in_building if s.sold_at >= sold_after]
            if len(recent) >= ENOUGH_SALES:
                result.building_recent = recent
        elif nearest := nearest_house(house, buildings):
            neighbour = buildings[nearest][0]

    point = point or await get_flat_coordinates(flat.flat_id)
    if point is None:
        point, result.approximate = neighbour, True
    if point is None:
        result.located = False
        return result

    area = float(flat.area)
    sales = await find_sales_near(
        point, max(RADII_M),
        rooms=flat.rooms,
        area_range=(area * (1 - AREA_TOLERANCE), area * (1 + AREA_TOLERANCE)),
        build_period=_period(build_year, flat.series),
        sold_after=sold_after,
        min_price_per_m2=MIN_PRICE_PER_M2)
    for radius in RADII_M:
        result.radius = radius
        result.nearby = [sale for sale, distance in sales if distance <= radius]
        if len(result.nearby) >= ENOUGH_SALES:
            break
    return result


def _money(value: float) -> str:
    return f"{value:,.0f}".replace(",", " ")


def _difference(asking: float, middle: float) -> str:
    return f"{(asking / middle - 1) * 100:+.0f}%"


def _sale_line(sale: FlatSale, show_address: bool) -> str:
    parts = [f"<i>{sale.sold_at:%d.%m.%Y}</i>"]
    if show_address:
        parts.append(escape(sale.address))
    else:
        parts.append(f"{sale.rooms} ist.")
    parts.append(f"{float(sale.area):g} m²")
    if sale.floor:
        parts.append(f"{sale.floor}/{sale.floors_total or '?'} st.")
    return f"{', '.join(parts)}: <b>{_money(sale.price)} €</b> ({_money(price_per_m2(sale))} €/m²)"


def format_comparables(flat: Flat, price: Optional[int], result: Comparables) -> str:
    if result.data_until is None:
        return "Darījumu dati vēl nav ielādēti. Lūdzu, mēģiniet vēlāk."

    lines = [
        "📊 <b>Līdzīgu dzīvokļu pārdošanas darījumi</b>",
        f"{escape(flat.street)}, {flat.rooms} ist., {float(flat.area):g} m²",
        "",
    ]
    asking = price / float(flat.area) if price else None
    if result.building_recent:
        middle = median(price_per_m2(sale) for sale in result.building_recent)
        lines.append(f"<b>Šajā mājā</b>: mediāna {_money(middle)} €/m² "
                     f"({len(result.building_recent)} darījumi {MONTHS} mēnešos)")
        if asking:
            lines.append(
                f"<b>Šis sludinājums</b>: {_money(asking)} €/m² ({_difference(asking, middle)} pret šo māju)")
        lines += ["", "<b>Apkārtnē:</b>"]
    if not result.located:
        lines.append("Neizdevās noteikt dzīvokļa atrašanās vietu, tāpēc darījumus nevar atlasīt.")
    elif not result.nearby:
        lines.append(f"Pēdējos {MONTHS} mēnešos {max(RADII_M)} m rādiusā līdzīgu darījumu nav.")
    else:
        prices = [price_per_m2(sale) for sale in result.nearby]
        middle = median(prices)
        lines.append(f"<b>Darījumi</b>: {len(prices)} ({result.radius} m rādiusā, {MONTHS} mēnešos)")
        lines.append(f"<b>Mediānas cena</b>: {_money(middle)} €/m²")
        if len(prices) >= ENOUGH_SALES:
            low, _, high = quantiles(prices, n=4, method="inclusive")
            lines.append(f"<b>Puse darījumu</b>: {_money(low)}–{_money(high)} €/m²")
        if asking:
            lines.append(
                f"<b>Šis sludinājums</b>: {_money(asking)} €/m² ({_difference(asking, middle)} pret mediānu)")
        lines += ["", "<b>Jaunākie darījumi:</b>"]
        newest = sorted(result.nearby, key=lambda s: s.sold_at, reverse=True)
        lines += [_sale_line(sale, show_address=True) for sale in newest[:MAX_LISTED_NEARBY]]

        if result.approximate:
            lines.append("<i>Vieta noteikta aptuveni, pēc tuvākā mājas numura.</i>")

    if result.in_building:
        lines += ["", "<b>Šajā mājā (visi dzīvokļi):</b>"]
        lines += [_sale_line(sale, show_address=False) for sale in result.in_building[:MAX_LISTED_IN_BUILDING]]

    lines += ["", f"<i>Avots: Valsts zemes dienests (CC BY 4.0), darījumi līdz {result.data_until:%d.%m.%Y}</i>"]
    return "\n".join(lines)
