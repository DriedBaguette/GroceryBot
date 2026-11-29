"""Fill in prices by choosing a matching Kroger product (QFC, Fred Meyer) for every list item.

A product must contain every word of the item, must not look like a different product (chocolate milk
for "milk"), and should be the same size. Same-size matches are used as they are; a nearby size is
converted to the item's size and marked so it can be checked. Prices typed in or products picked by hand
are never replaced.
"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import requests

from .coupons import words
from .geo import haversine_miles
from .kroger import KrogerError

MAX_AGE = timedelta(hours=24)
WORKERS = 4
SEARCH_LIMIT = 50

# Words that turn a product into something else. Ignored when the item itself uses the word.
_OTHER = words(
    "chocolate strawberry vanilla almond oat soy coconut cashew rice juice sauce chip candy cookie cracker muffin noodle "
    "soup mix flavored dog cat baby toddler infant snack bar pie cake seasoning vinegar syrup powder sandwich "
    "substitute alternative vegan plant based meatless imitation dressing dip spread smoothie drink beverage soda ice cream "
    "popcorn peanut dried freeze canned paste puree jam jelly bread bun roll biscuit waffle pancake stick ring bite nugget patty "
    "jerky sausage broth stock bouillon salad kit creamer pod frozen pickled stuffed breaded fried bits "
    "shampoo lotion soap detergent cleaner candle toy costume holder dispenser napkin gravy marinade salsa "
    "ravioli lasagna macaroni burrito taco meal dinner entree pudding yogurt butter cheese milk egg oil "
    "sweet green turkey garlic banana apple orange lemon corn krispies evaporated condensed powdered buttermilk "
    "half liqueur wine beer vodka seltzer kombucha tea supplement tablet capsule gummy baking casserole")
# ...except where the word is normal for that kind of item ("Sweet Cream Butter Sticks", "12 Mega Rolls").
_ALLOW = {"butter": "stick sweet cream", "bread": "sandwich oat garlic", "paper": "roll", "towel": "roll", "tissue": "roll",
          "beef": "roll", "carrot": "baby", "potato": "baby", "spinach": "baby", "bean": "canned", "pizza": "cheese sausage",
          "cereal": "oat rice corn", "bacon": "apple", "tuna": "canned", "juice": "half", "cream": "ice half"}
_ALLOW = {k: words(v) for k, v in _ALLOW.items()}
_ALT = {"toilet paper": ["bath tissue"], "salad mix": ["garden salad", "salad blend"],
        "soda": ["cola"], "frozen vegetables": ["frozen mixed vegetable"], "bell pepper": ["pepper bell"]}

_WEIGHT = {"oz": 1.0, "ounce": 1.0, "lb": 16.0, "pound": 16.0, "g": 0.035274, "gram": 0.035274, "kg": 35.274}
_VOLUME = {"fl oz": 1.0, "floz": 1.0, "gal": 128.0, "gallon": 128.0, "qt": 32.0, "quart": 32.0, "pt": 16.0, "pint": 16.0,
           "l": 33.814, "liter": 33.814, "ml": 0.033814}
_COUNT = {"ct": 1.0, "count": 1.0, "ea": 1.0, "each": 1.0, "dozen": 12.0, "doz": 12.0, "roll": 1.0, "pk": 1.0, "pack": 1.0,
          "can": 1.0, "bottle": 1.0}
_UNITS = sorted([*_WEIGHT, *_VOLUME, *_COUNT], key=len, reverse=True)
_SIZE = re.compile(r"(?<![\w.])(\d+\s+\d+/\d+|\d+/\d+|\d*\.\d+|\d+)?\s*-?\s*(" + "|".join(map(re.escape, _UNITS))
                   + r")s?\b\.?", re.I)


def _number(s: str | None) -> float:
    if not s:
        return 1.0
    total = 0.0
    for part in s.split():
        if "/" in part:
            a, b = part.split("/")
            total += float(a) / float(b) if float(b) else 0.0
        else:
            total += float(part)
    return total


def parse_size(text: str) -> dict[str, float]:
    """'1 gal' -> {'volume': 128}; '6 pk / 12 fl oz' -> {'volume': 72, 'count': 6}; 'lb' -> {'weight': 16}."""
    text = re.sub(r"fl\.?\s*oz", "fl oz", text.lower())
    out: dict[str, float] = {}
    for number, unit in _SIZE.findall(text):
        unit = re.sub(r"\s+", " ", unit)
        for kind, table in (("weight", _WEIGHT), ("volume", _VOLUME), ("count", _COUNT)):
            if unit in table and kind not in out and _number(number) > 0:
                out[kind] = _number(number) * table[unit]
    if out.get("count", 0) > 1 and re.search(r"(pk|pack|ct|count|can|bottle)s?\.?\s*(?:/|x|of)\s*\d", text):
        for kind in ("weight", "volume"):  # "6 pk / 12 fl oz" is six of them
            if kind in out:
                out[kind] *= out["count"]
    return out


def size_ratio(want: dict[str, float], have: dict[str, float]) -> float | None:
    """How many of the wanted size the product holds (1.0 = same size), or None if they can't be compared."""
    for a, b in (("weight", "weight"), ("volume", "volume"), ("weight", "volume"), ("volume", "weight"), ("count", "count")):
        if want.get(a) and have.get(b):
            if a != b and want[a] >= 128:  # ounces are often written loosely; gallons and pounds aren't
                continue
            return have[b] / want[a]
    return None


def is_match(item: str, description: str, brand: str = "") -> bool:
    have, wanted = words(description), words(item)
    names = [wanted, *(words(alt) for key, alts in _ALT.items() if words(key) <= wanted for alt in alts)]
    for name in names:
        ok = name | set().union(*(_ALLOW.get(w, set()) for w in name))
        if name and name <= have | words(brand) and not (have & _OTHER) - ok:
            return True
    return False


def choose(item: str, offers: list[dict]) -> dict | None:
    """Best product for an item: {offer, price, quality}; quality is 'same size', 'converted' or 'no size'."""
    fits = [o for o in offers if not o.get("ship_only") and is_match(item, o["description"], o["brand"])]
    if not fits:
        return None
    want = parse_size(item)
    if not want:
        best = min(fits, key=lambda o: o["price"])
        return {"offer": best, "price": best["price"], "quality": "no size"}
    per_lb = bool(re.search(r"(?<!\d)(?<!\d )\blb\b", item.lower()))
    low, high = (0.25, 12.5) if per_lb else (0.6, 1.7)
    same, near = [], []
    for o in fits:
        ratio = size_ratio(want, parse_size(o["size"]))
        if ratio is None:
            continue
        if 0.9 <= ratio <= 1.1:
            same.append((o["price"], o))
        elif low <= ratio <= high:
            near.append((o["price"] / ratio, o))
    for found, quality in ((same, "same size"), (near, "converted")):
        if found:
            price, offer = min(found, key=lambda f: f[0])
            return {"offer": offer, "price": round(price, 2), "quality": quality}
    return None


def search(client, item: str, location_id: str) -> dict | None:
    """Search by name, then by the full text if no same-size product turned up."""
    name = " ".join(w for w in re.findall(r"[A-Za-z]+", item) if w.lower() not in _UNITS) or item
    best = choose(item, client.search_products(name, location_id, SEARCH_LIMIT))
    if (not best or best["quality"] == "converted") and name.lower() != item.lower():
        second = choose(item, client.search_products(item, location_id, SEARCH_LIMIT))
        if second and (not best or second["quality"] == "same size"):
            best = second
    return best


def family(chain: str | None) -> str | None:
    """Which Kroger chain a store is, if any. Kroger itself writes Fred Meyer as FRED or FRED MEYER."""
    c = (chain or "").strip().lower()
    return "qfc" if c.startswith(("qfc", "quality food")) else "fred" if c.startswith("fred") else None


def link(stores: list[dict], locations: list[dict], max_miles: float = 0.4) -> dict[int, str]:
    """Match stores added by address to Kroger's own list (same chain, same spot): {store id: Kroger location id}."""
    taken = {s["kroger_location_id"] for s in stores if s["kroger_location_id"]}
    pairs = []
    for s in stores:
        if s["kroger_location_id"] or s["lat"] is None or not family(s["chain"]):
            continue
        for loc in locations:
            name = (loc["name"] or "").lower()
            if loc["kroger_location_id"] in taken or loc["lat"] is None or loc["lon"] is None \
                    or any(w in name for w in ("fuel", "jewel", "pharmacy", "clinic")):
                continue
            if family(s["chain"]) in (family(loc["chain"]), family(loc["name"])):
                miles = haversine_miles(s["lat"], s["lon"], loc["lat"], loc["lon"])
                if miles <= max_miles:
                    pairs.append((miles, s["id"], loc["kroger_location_id"]))
    out: dict[int, str] = {}
    for _, sid, lid in sorted(pairs):
        if sid not in out and lid not in out.values():
            out[sid] = lid
    return out


def due(store_id: int, item: str, row: dict | None, tried: dict, now: datetime, force: bool) -> bool:
    if row:
        if row["source"] not in ("kroger", "kroger-auto"):
            return False  # typed in by hand
        return force or now - datetime.fromisoformat(row["updated_at"]) > MAX_AGE
    last = tried.get(f"{store_id}|{item}")
    return force or not last or now - datetime.fromisoformat(last) > MAX_AGE


def pull(client, stores: list[dict], items: list[str], prices: list[dict], tried: dict, force: bool = False,
         progress=None) -> list[dict]:
    """Look up every due item. Returns rows: store_id, item, status, and for matches the price and product.

    progress(share done, row) is called after each, so what's found so far can be saved if this is stopped.
    status: 'same size', 'converted', 'no size', 'refreshed' (a product you picked), 'none' or 'error'.
    """
    now = datetime.now()
    known = {(p["store_id"], p["item"]): p for p in prices}
    jobs = [(s, it) for s in stores for it in items
            if due(s["id"], it, known.get((s["id"], it)), tried, now, force)]
    if not jobs:
        return []
    client._get_token()  # sign in once, before the threads start

    def look_up(job):
        s, item = job
        row, out = known.get((s["id"], item)), {"store_id": s["id"], "item": item}
        try:
            if row and row["source"] == "kroger" and row["product_id"]:
                offer = client.get_product(row["product_id"], s["kroger_location_id"])
                if not offer:
                    return {**out, "status": "none"}
                return {**out, "status": "refreshed", "price": offer["price"], "regular_price": offer["regular_price"],
                        "product": row["product"], "product_id": row["product_id"], "source": "kroger"}
            best = search(client, item, s["kroger_location_id"])
        except (KrogerError, requests.RequestException, ValueError, KeyError, TypeError):
            return {**out, "status": "error"}
        if not best:
            return {**out, "status": "none"}
        o = best["offer"]
        return {**out, "status": best["quality"], "price": best["price"],
                "regular_price": o["regular_price"] if best["quality"] != "converted" else None,
                "product": f"{o['brand']} {o['description']} {o['size']}".strip(), "product_id": o["product_id"],
                "source": "kroger-auto"}

    results = []
    pool = ThreadPoolExecutor(WORKERS)
    try:
        for n, r in enumerate(pool.map(look_up, jobs), 1):
            results.append(r)
            if progress:
                progress(n / len(jobs), r)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return results
