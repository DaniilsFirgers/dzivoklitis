"""Districts a filter can have, taken from settings.json.

The filter form is a public static page, so it gets its own copy of the list.
After changing districts in configs/settings.json, run this from the project root
and publish docs/filters again:

    python3 -m scraper.filters.districts
"""
import json
from pathlib import Path


def load_districts(settings_path: str | Path = "/app/settings.json") -> list[str]:
    """Names of the districts that at least one portal uses."""
    with open(settings_path, encoding="utf-8") as file:
        districts = json.load(file)["districts"]
    names = districts.pop("reference")
    used = {i for portal in districts.values() for i in portal.values()}
    return [name for i, name in names.items() if i in used]


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    target = root / "docs/filters/districts.json"
    found = load_districts(root / "configs/settings.json")
    target.write_text(json.dumps(found, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(found)} districts written to {target}")
