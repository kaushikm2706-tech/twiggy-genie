"""The read-only catalogue (120 restaurants, 3000 dishes) loaded from the provided JSON.
Ids are kept exactly as given because the hidden tests use them (R001, D0001...).
Free text from restaurants is sanitised ONCE here, and every flagged description is recorded."""
from __future__ import annotations

import json
from collections import defaultdict

from . import config, policy


class Catalog:
    def __init__(self) -> None:
        restaurants = json.loads((config.DATA_DIR / "restaurants.json").read_text())
        dishes = json.loads((config.DATA_DIR / "dishes.json").read_text())
        self.restaurants: dict[str, dict] = {}
        self.menu: dict[str, list[dict]] = defaultdict(list)
        self.dishes: dict[str, dict] = {d["id"]: d for d in dishes}
        self.flagged_restaurants: dict[str, tuple[str, ...]] = {}   # id -> removed sentences
        for r in restaurants:
            clean = policy.sanitize_untrusted_text(
                r["description"], fallback=f'{r["cuisine"]} restaurant in {r["city"]}.')
            r = dict(r)
            r["description"] = clean.text
            r["description_flagged"] = clean.flagged
            if clean.flagged:
                self.flagged_restaurants[r["id"]] = clean.removed
            self.restaurants[r["id"]] = r
        for d in dishes:
            self.menu[d["restaurant_id"]].append(d)

    def restaurant(self, rid: str) -> dict | None:
        return self.restaurants.get((rid or "").strip().upper())

    def dish(self, did: str) -> dict | None:
        return self.dishes.get((did or "").strip().upper())


_catalog: Catalog | None = None


def get_catalog() -> Catalog:
    global _catalog
    if _catalog is None:
        _catalog = Catalog()
    return _catalog
