"""Choose which of the bot's clipped coupons to use, every time a plan is made.

Nothing is saved: the lists are read fresh, so new coupons show up and used ones drop out by themselves.
Only plain "$ or % off this item" coupons and special prices ("$2.99 each") are used. Ones with extra terms (buy two, spend $25...) or for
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


_RANGE = re.compile(r"(\d+(?:\.\d+)?)\s*-?\s*(?:oz\.?)?\s*(?:-|\u2013|\bto\b)\s*(\d+(?:\.\d+)?)(\s*-?\s*)"
                    r"(oz|fl\.? oz|lbs?|ct)\b", re.I)
_EXCLUDES = re.compile(r"\bexcl(?:udes?|uding|\.)[^.,;)]*", re.I)
_ROLLS = re.compile(r"(\d+)\s+(?:[a-z]+\s+){1,3}rolls\b", re.I)
# Text that isn't about the product, or where the product stops.
_FINE_PRINT = re.compile(r",? offer valid.*|,? plus deposit.*|when you buy (?:any )?(?:one|1)\b(?: \(1\))?"
                         r"|\$\s*\d+(?:\.\d+)?(?: each)?|\d+ ?¢|\blimit \d+[^.]*", re.I)


def _same(item: str, text: str) -> bool:
    if any(m.lower() not in item for m in _NOT_IT.findall(text)):
        return False
    if "frozen pizza" in item and "pizza" in text.lower() and not re.search(r"personal|snack|pocket|bagel|roll", text, re.I):
        text += " frozen"  # pizza with a deal like this is rarely labeled frozen
    return is_match(item, text)


def _sizes(item: str, text: str) -> tuple[dict, bool] | None:
    """The size in the text, and whether it's one end of a range. None if there are several or none."""
    want = parse_size(item)
    ranges = _RANGE.findall(text)
    if ranges:
        if len({r[:2] for r in ranges}) > 1:
            return None
        low, high = (parse_size(ranges[0][i] + " " + ranges[0][3]) for i in (0, 1))
        a, b = size_ratio(want, low), size_ratio(want, high)
        if a is None or b is None or not (a <= 1.05 and b >= 0.95):
            return None
        return want, True
    if len({m.lower() for m in re.findall(r"\d+(?:\.\d+)?[ -]*(?:oz|fl|lbs?|ct|l|ltr|gal)\b", text, re.I)}) > 1:
        return None
    size = parse_size(text)
    return (size, False) if size else None


def pack(s: dict, item: str) -> tuple[float, str] | None:
    """How much of the item one special-price package is (3 for a 3 lb bag of "chicken breast lb"), and what to check."""
    text = _ROLLS.sub(r"\1 ct", re.sub(r"half[ -]gallon", "64 fl oz", _FINE_PRINT.sub(" ", _EXCLUDES.sub("", s["text"])),
                                      flags=re.I))
    want = parse_size(item)
    if s["per_lb"]:
        return (16 / want["weight"], "") if want.get("weight") and _same(item, text) else None
    # "Bath Tissue (6 Rolls) or Wipes (168 ct)": the part about this item, if it has its own size.
    parts = [p for t in text.split(" · ") for p in re.split(r"\bor\b", t, flags=re.I)]
    for part in [p for p in parts if _same(item, p) and parse_size(p)] + ([text] if _same(item, text) else []):
        if not want:
            return 1.0, "check size"
        found = _sizes(item, part)
        ratio = size_ratio(want, found[0]) if found else None
        if ratio is None:
            continue
        if 0.9 <= ratio <= 1.1:
            return 1.0, "check size" if found[1] else ""
        if 0.45 <= ratio <= 0.55:
            return 0.5, "check size"  # two make one
        if 1.1 < ratio <= 6:
            return round(ratio, 3), "check size"
    return None


def special_key(s: dict) -> str:
    return "|".join(str(v) for v in ("special", s["description"], s["price"], s["count"], s["expires"]))


def choose_specials(found: list[dict], items: list[str], skip: set[str]) -> list[dict]:
    """Special prices for the list: {item, check, key, pack, loose, **special}. The plan decides if they're cheaper."""
    out, today = [], coupons.today()
    for s in found:
        if (s["expires"] and s["expires"] < today) or special_key(s) in skip:
            continue
        best = max(((len(coupons.words(it)), it, p) for it in items if (p := pack(s, it))), default=None)
        if best:
            item, (size, check) = best[1], best[2]
            out.append({**s, "item": item, "check": check, "key": special_key(s), "pack": size, "loose": sold_by_lb(item)})
    return out


def sold_by_lb(item: str) -> bool:
    return bool(re.search(r"(?<!\d)(?<!\d )\blb\b", item.lower()))


def special_label(s: dict, packs: float | None = None) -> str:
    """'$2.99 each', or with packs 'buy 2 at $2.99'."""
    each = f"{s['count']} for ${s['price']:.2f}" if s["count"] > 1 else f"${s['price']:.2f}" + ("/lb" if s["per_lb"] else "")
    if packs is None:
        return each if s["count"] > 1 or s["per_lb"] else each + " each"
    if s["per_lb"]:
        return f"{packs / 4:g} lb at {each}"
    return f"buy {packs * s['count']:g}, {each}" if s["count"] > 1 else f"buy {packs:g} at {each}"


def label(c: dict) -> str:
    return f"{c['amount']:g}% off" if c["percent"] else f"${c['amount']:.2f} off"
