"""Choose which of the bot's clipped coupons to use, every time a plan is made.

Nothing is saved: the lists are read fresh, so new coupons show up and used ones drop out by themselves.
Only plain "$ or % off this item" coupons are used. Ones with extra terms (buy two, spend $25...) or for
the whole order are left for the Coupons tab, where they can be read and ticked by hand.
"""
from __future__ import annotations

import re

from . import coupons
from .autoprice import is_match, parse_size, size_ratio

CHECK_BRAND = "check brand"
_LOOSE_SIZE = re.compile(r"\d\s*(?:-|\u2013|to)\s*\d|or (?:larger|more|bigger)", re.I)
_LIMIT = re.compile(r"limit\s+(?:of\s+)?\d+(?:\s*-?\s*(?:lbs?|ct|oz|ea)\b\.?)?", re.I)
# Different products that are worded like the plain one, seen in real coupons.
_NOT_IT = re.compile(r"\bnot butter\b|\bflour\b|\bmac (?:&|and|n) cheese\b|\bbakes?\b|\bshrimp\b", re.I)


def key(c: dict) -> str:
    """Identifies a coupon, so one that's been turned off stays off."""
    return "|".join(str(v) for v in coupons.same_deal(c))


def fits(c: dict, item: str, product: str | None) -> str | None:
    """'' if the coupon is for the priced product, CHECK_BRAND if that can't be told, None if it isn't."""
    text = c["description"]
    if not is_match(item, text) or any(m.lower() not in item for m in _NOT_IT.findall(text)):
        return None
    want, have = parse_size(item), {} if _LOOSE_SIZE.search(text) else parse_size(_LIMIT.sub("", text))
    ratio = size_ratio(want, have)
    if ratio is not None and not 0.9 <= ratio <= 1.1:
        return None
    # Weight and volume can't be compared exactly, but 20 oz is never a gallon.
    ounces = [s.get("volume") or s.get("weight") for s in (want, have)]
    if all(ounces) and not 0.5 <= ounces[1] / ounces[0] <= 2:
        return None
    if not product:
        return CHECK_BRAND  # typed-in price, so the brand isn't known
    brand = next(iter(re.findall(r"[a-z]+", product.lower())), "")
    return "" if coupons.words(brand) and coupons.words(brand) <= coupons.words(text) else None


def choose(found: list[dict], items: list[str], products: dict[str, str | None], skip: set[str]) -> list[dict]:
    """Coupons to use at one store: {item, check, key, **coupon}. products: priced item -> product name or None."""
    out, today = [], coupons.today()
    for c in found:
        if (c["expires"] and c["expires"] < today) or c["conditional"] or c["whole_order"] or c["min_spend"] \
                or key(c) in skip:
            continue
        item = coupons.match_item(c["description"], items)
        if not item or item not in products:
            continue
        check = fits(c, item, products[item])
        if check is not None:
            out.append({**c, "item": item, "check": check, "key": key(c)})
    return out


def label(c: dict) -> str:
    return f"{c['amount']:g}% off" if c["percent"] else f"${c['amount']:.2f} off"
