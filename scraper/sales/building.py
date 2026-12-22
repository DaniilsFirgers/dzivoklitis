"""Find registered sales in an advertised flat's building and describe them for Telegram."""
from dataclasses import dataclass, field
from datetime import date, timedelta
from html import escape
from statistics import median
from typing import Optional

from scraper.database.crud import find_sales_in_building, find_street_keys, get_last_sale_date
from scraper.sales.address import pick_street, split_address, without_initial
from shared_models import Flat, FlatSale

# The median covers only recent sales, the list also shows older ones
MEDIAN_MONTHS = 24
MIN_SALES_FOR_MEDIAN = 3
# Cheaper "sales" are mostly transfers between relatives and similar deals
MIN_PRICE_PER_M2 = 150
MAX_LISTED = 10


@dataclass
class BuildingSales:
    sales: list[FlatSale] = field(default_factory=list)  # newest first
    address_found: bool = False
    data_until: Optional[date] = None


def price_per_m2(sale: FlatSale) -> float:
    return sale.price / float(sale.area)


async def find_building_sales(flat: Flat) -> BuildingSales:
    result = BuildingSales(data_until=await get_last_sale_date())
    street, house = split_address(flat.street)
    if result.data_until is None or not street or not house:
        return result

    street_key = pick_street(street, await find_street_keys(without_initial(street)))
    if street_key:
        result.address_found = True
        result.sales = await find_sales_in_building(street_key, house, MIN_PRICE_PER_M2)
    return result


def _money(value: float) -> str:
    return f"{value:,.0f}".replace(",", " ")


def _sale_line(sale: FlatSale) -> str:
    parts = [f"<i>{sale.sold_at:%d.%m.%Y}</i>", f"{sale.rooms} ist.", f"{float(sale.area):g} m²"]
    if sale.floor:
        parts.append(f"{sale.floor}/{sale.floors_total or '?'} st.")
    return f"{', '.join(parts)}: <b>{_money(sale.price)} €</b> ({_money(price_per_m2(sale))} €/m²)"


def format_building_sales(flat: Flat, price: Optional[int], result: BuildingSales) -> str:
    if result.data_until is None:
        return "Darījumu dati vēl nav ielādēti. Lūdzu, mēģiniet vēlāk."

    lines = [
        "📊 <b>Pārdotie dzīvokļi šajā mājā</b>",
        f"{escape(flat.street)}, {flat.rooms} ist., {float(flat.area):g} m²",
        "",
    ]
    if not result.address_found:
        lines.append("Šī adrese darījumu datos nav atrasta.")
    elif not result.sales:
        lines.append("Šajā mājā reģistrētu pārdošanas darījumu nav.")
    else:
        lines += _price_summary(flat, price, result)
        lines.append(f"<b>Jaunākie darījumi</b> (kopā {len(result.sales)}):")
        lines += [_sale_line(sale) for sale in result.sales[:MAX_LISTED]]

    lines += ["", f"<i>Avots: Valsts zemes dienests (CC BY 4.0), darījumi līdz {result.data_until:%d.%m.%Y}</i>"]
    return "\n".join(lines)


def _price_summary(flat: Flat, price: Optional[int], result: BuildingSales) -> list[str]:
    """Compare the asking price with the median of recent sales, if there are enough of them."""
    # counted from the newest data, which is published with a delay
    since = result.data_until - timedelta(days=round(MEDIAN_MONTHS * 30.44))
    recent = [price_per_m2(sale) for sale in result.sales if sale.sold_at >= since]
    asking = price / float(flat.area) if price else None

    lines, difference = [], ""
    if len(recent) >= MIN_SALES_FOR_MEDIAN:
        middle = median(recent)
        lines.append(f"<b>Mediānas cena</b>: {_money(middle)} €/m² "
                     f"(darījumi {MEDIAN_MONTHS} mēnešos: {len(recent)})")
        if asking:
            difference = f" ({(asking / middle - 1) * 100:+.0f}% pret mediānu)"
    if asking:
        lines.append(f"<b>Šis sludinājums</b>: {_money(asking)} €/m²{difference}")
    return [*lines, ""] if lines else []
