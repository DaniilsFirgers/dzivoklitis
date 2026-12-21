"""Match the short addresses used in ads ("Barona 129") with official ones ("Krišjāņa Barona iela 129")."""
import re
from typing import Iterable, Optional

STREET_TYPES = {
    "iela", "ielas", "gatve", "prospekts", "bulvāris", "dambis", "aleja",
    "laukums", "krastmala", "šoseja", "gāte",
}
# "Mazā Nometņu iela" is a different street from "Nometņu iela", not its full name
DISTINCT_PREFIXES = {"mazā", "lielā", "jaunā", "vecā"}

# "12", "12B", "8-A", "41/43", and blocks: "5 k-1", "1k2", "108 k. 6", "108 6" (SS ads lose the "k.")
HOUSE = re.compile(
    r"^(?P<street>.*?\S)\s+(?P<number>\d+(?:[\s-]?[a-zāčēģīķļņšūž](?![\w.-]))?(?:/\d+[a-zāčēģīķļņšūž]?)*)"
    r"(?:(?:\s*k[-.]?\s*|\s+)(?P<block>\d+[a-z]?))?$")
# Neighbouring numbers further apart than this can be far away from each other
MAX_NUMBER_GAP = 10
ABBREVIATION = re.compile(r"\b[^\W\d]+\.\s*")
# "M." and "L." can be "Mazā" and "Lielā", which tell two streets apart, or a first name
INITIAL = re.compile(r"^([ml])\.\s*(?=\S)")


def split_address(address: Optional[str]) -> tuple[str, str]:
    """Return comparable (street, house) keys. A part that is missing is an empty string."""
    text = " ".join((address or "").split(",")[0].lower().split())
    match = HOUSE.match(text)
    street, house = text, ""
    if match:
        street = match["street"]
        house = re.sub(r"[\s-]", "", match["number"])
        if match["block"]:
            house += f"k{match['block']}"
    initial = INITIAL.match(street)
    street = ABBREVIATION.sub("", street)
    street = " ".join(w for w in street.split() if w not in STREET_TYPES)
    if initial and street:
        street = f"{initial[1]}. {street}"
    return street, house


def without_initial(street: str) -> str:
    return INITIAL.sub("", street)


def pick_street(street: str, candidates: Iterable[str]) -> Optional[str]:
    """Pick the official street an ad means, or None if there is no match or several."""
    candidates = set(candidates)
    if initial := INITIAL.match(street):
        name = without_initial(street)
        full = [c for c in candidates
                if c.startswith(initial[1]) and c.endswith(f" {name}")]
        return full[0] if len(full) == 1 else None
    if street in candidates:
        return street
    longer = [c for c in candidates
              if c.endswith(f" {street}") and c.split()[0] not in DISTINCT_PREFIXES]
    return longer[0] if len(longer) == 1 else None


def nearest_house(house: str, candidates: Iterable[str]) -> Optional[str]:
    """Pick the closest house number on the same side of the street, or None if all are too far."""
    number = _house_number(house)
    gaps = {c: abs(_house_number(c) - number) for c in candidates}
    nearby = [c for c, gap in gaps.items() if gap <= MAX_NUMBER_GAP and gap % 2 == 0]
    return min(nearby, key=lambda c: (gaps[c], c), default=None)


def _house_number(house: str) -> int:
    return int(re.match(r"\d+", house)[0])
