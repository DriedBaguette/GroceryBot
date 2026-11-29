"""Read a coupon export (CSV or JSON) from any store and match it to the shopping list.

Exports differ from store to store, so columns are recognized by name and the deal is read from the
text ("$1.00 off", "20% off", "$10 off $75"). Only the deal, its description and its expiry are kept;
anything else in the file (account details etc.) is ignored.
"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

LOCAL = ZoneInfo("America/Los_Angeles")  # stores are in Washington; the hosted app's clock is UTC
MAX_BYTES = 5_000_000
WHOLE = "(whole order)"

_AMOUNT_KEYS = ("amount", "value", "savings", "discount", "dollarsoff", "off", "offeramount", "couponvalue")
_DEAL_KEYS = ("offer", "offerprice", "deal", "offertext", "savingstext", "valuetext")
_TEXT_KEYS = ("title", "name", "brand", "item", "product", "description", "offerdescription", "details",
              "headline", "summary", "coupon", "text")
_MIN_KEYS = ("minspend", "minimum", "minpurchase", "minimumpurchase", "minimumspend")
_DATE_KEYS = ("expires", "expiry", "expiration", "expirationdate", "expirydate", "expiresat", "enddate",
              "offerenddate", "validuntil", "validthrough", "validto", "end")

_NUM = r"(\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)"
_PERCENT = re.compile(_NUM + r"\s*%")
_DOLLARS_OFF = re.compile(r"\$\s*" + _NUM + r"\s*off|(?:save|off)\s+\$\s*" + _NUM, re.I)
_CENTS_OFF = re.compile(r"(\d+)\s*¢\s*off|save\s+(\d+)\s*¢", re.I)
_MIN_SPEND = re.compile(r"off\s+(?:\w+\s+){0,4}?\$\s*" + _NUM + r"|spend(?:ing)?\s+(?:at least\s+)?\$\s*" + _NUM
                        + r"|(?:minimum|min\.?)\s+(?:\w+\s+){0,3}?\$\s*" + _NUM
                        + r"|purchases? of\s+\$\s*" + _NUM, re.I)
_WHOLE_ORDER = re.compile(r"(?:entire|total|whole|your|next)\s+(?:\w+\s+){0,2}?(?:order|purchase|basket|transaction)"
                          r"|storewide|off\s+\$\s*\d", re.I)
# "Buy one" is just buying the item, unless it's "buy one, get one".
_CONDITIONAL = re.compile(r"\bbuy\b(?!\s*(?:any\s+)?(?:one\b|1\b))|\bbogo\b|\bget (?:one|two|\d|a )|(?<![\w-] )(?<!-)\bfree (?:with|when|item)"
                          r"|\bany (?:[2-9]|two|three)|\bpurchase of (?:[2-9]|two|three)"
                          r"|\bon (?:two|three|[2-9])\b|\bwhen you purchase (?:[2-9]|two|three)"
                          r"|\b(?:pickup|delivery)(?: (?:or|and|&) (?:pickup|delivery))? only\b|\bboost members?\b", re.I)
# A special price: "$2.99 each", "99¢", "2 for $5.00". The whole text, so "$1.00 each Coca-Cola" isn't one.
_SPECIAL = re.compile(r"(?:(\d{1,2})\s*(?:for|/)\s*)?(?:\$\s*" + _NUM + r"|(\d{1,2})\s*¢)\s*(?:each|ea\.?|per lb\.?|/\s*lb\.?)?", re.I)
_TIMES = re.compile(r"up to (\d+) times|limit\s+(?:of\s+)?(\d+)", re.I)
_FROM = re.compile(r"\bfrom ([a-z]{3,9}) (\d{1,2})\b", re.I)
_WORD = re.compile(r"[a-z]+")
_UNITS = {"oz", "lb", "lbs", "ct", "gal", "gallon", "pk", "pack", "qt", "pt", "ml", "l", "g", "kg", "ea", "each",
          "dozen", "doz", "fl", "count", "bag", "box", "can"}


def _key(k) -> str:
    return re.sub(r"[^a-z]", "", str(k).lower())


def _num(s) -> float:
    return float(str(s).replace(",", ""))


def _first_group(m) -> str | None:
    return next((g for g in m.groups() if g), None) if m else None


def _rows(name: str, data: bytes) -> list[dict]:
    if len(data) > MAX_BYTES:
        raise ValueError("That file is over 5 MB.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    if name.lower().endswith(".json") or text.lstrip()[:1] in ("[", "{"):
        try:
            rows = _largest_list(json.loads(text))
        except (json.JSONDecodeError, RecursionError) as e:
            raise ValueError("That isn't valid JSON.") from e
    else:
        rows = [dict(r) for r in csv.DictReader(io.StringIO(text))]
    if not rows:
        raise ValueError("No coupons found in that file. It should be a CSV with a header row, or a JSON list.")
    return rows


def _largest_list(node) -> list[dict]:
    """The longest list of objects anywhere in the JSON (exports often wrap it in other fields)."""
    best: list[dict] = []
    if isinstance(node, list):
        best = [x for x in node if isinstance(x, dict)]
        children = node
    elif isinstance(node, dict):
        children = list(node.values())
        # {"id1": {...}, "id2": {...}} is also a list of coupons
        if len(children) > 1 and all(isinstance(x, dict) for x in children):
            best = children
    else:
        return []
    for child in children:
        found = _largest_list(child)
        if len(found) > len(best):
            best = found
    return best


def today() -> str:
    return datetime.now(LOCAL).date().isoformat()


def parse_date(value) -> str | None:
    """Expiry as YYYY-MM-DD, from ISO dates, 12/31/2026, 'Dec 31, 2026' or Unix timestamps."""
    s = str(value or "").strip()
    if not s:
        return None
    if re.match(r"\d{4}-\d{2}-\d{2}T.*(Z|\+00:?00)$", s):  # UTC; 11:59 pm here is the next day there
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(LOCAL).date().isoformat()
        except ValueError:
            pass
    m = re.match(r"\d{4}-\d{2}-\d{2}", s)
    if m:
        return m.group()
    if re.fullmatch(r"\d{10}|\d{13}", s):
        return datetime.fromtimestamp(int(s[:10]), timezone.utc).astimezone(LOCAL).date().isoformat()
    m = re.match(r"\d{1,2}/\d{1,2}/\d{4}|\d{1,2}/\d{1,2}/\d{2}(?!\d)", s)
    if m:
        s = m.group()
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def read_deal(text: str) -> tuple[float, bool] | None:
    """('$1.00 off') -> (1.0, False); ('20% off') -> (20.0, True). None if it isn't a simple $ or % off."""
    dollars = _first_group(_DOLLARS_OFF.search(text))
    if dollars:
        return _num(dollars), False
    cents = _first_group(_CENTS_OFF.search(text))
    if cents:
        return _num(cents) / 100, False
    percent = _PERCENT.search(text)
    if percent and re.search(r"off|save|discount", text, re.I) and _num(percent.group(1)) <= 100:
        return _num(percent.group(1)), True
    return None


def parse(name: str, data: bytes) -> tuple[list[dict], int]:
    """Return (coupons, how many rows weren't a simple $ or % off).

    Each coupon: description, amount, percent, min_spend, expires, conditional, whole_order.
    """
    out, skipped = [], 0
    for c in _read(name, data):
        if c.pop("special"):
            skipped += 1
        elif c["amount"]:
            out.append(c)
        else:
            skipped += 1
    return out, skipped


def specials(name: str, data: bytes) -> list[dict]:
    """Coupons that set a price instead of taking money off, and have no other terms.

    Each: description, text (with the fine print), price, count (2 in "2 for $5"), per_lb, limit (items, or None),
    expires.
    """
    return [{k: c[k] for k in ("description", "expires")} | c["special"] for c in _read(name, data)
            if c["special"] and not c["conditional"] and not c["min_spend"]]


def _read_special(deal_text: str, about: str, terms: str, expires: str | None) -> dict | None:
    m = next((m for part in deal_text.split(" · ") if (m := _SPECIAL.fullmatch(part.strip()))), None)
    if not m:
        return None
    price = _num(m.group(2)) if m.group(2) else _num(m.group(3)) / 100
    if price <= 0:
        return None
    starts = _FROM.search(terms)
    if starts and expires:  # clipped ahead of time: "redeem from November 27-December 1 only"
        for fmt in ("%B %d %Y", "%b %d %Y"):
            try:
                begin = datetime.strptime(f"{starts[1]} {starts[2]} {expires[:4]}", fmt).date().isoformat()
            except ValueError:
                continue
            if today() < begin <= expires:
                return None
    limit = _first_group(_TIMES.search(f"{about} · {terms}"))
    if not limit and re.search(r"\bredeem\b", terms, re.I) and len(terms) >= 195:
        limit = 1  # the fine print was cut off before saying how many
    return {"price": round(price, 2), "count": max(1, int(m.group(1) or 1)), "limit": int(limit) if limit else None,
            "per_lb": bool(re.search(r"\bper lb|/\s*lb\b", f"{deal_text} {about}", re.I)), "text": f"{about} · {terms}"}


def _read(name: str, data: bytes) -> list[dict]:
    """Every row as a coupon. amount is 0 if it isn't a simple $ or % off; special is set if it's a special price."""
    out = []
    for row in _rows(name, data):
        r = {_key(k): v for k, v in row.items() if isinstance(v, (str, int, float)) and not isinstance(v, bool)}

        def pick(keys):
            return [str(r[k]).strip() for k in keys if str(r.get(k, "")).strip()]

        deal_text = " · ".join(dict.fromkeys(pick(_DEAL_KEYS) + pick(_AMOUNT_KEYS)))
        about = " · ".join(dict.fromkeys(pick(_TEXT_KEYS)))
        everything = f"{deal_text} · {about} · {r.get('terms', '')}".strip(" ·")

        deal = read_deal(deal_text)
        if not deal:
            # A bare number (or "$1.50") in an amount column means dollars off.
            bare = next((v for v in pick(_AMOUNT_KEYS) if re.fullmatch(r"\$?\s*" + _NUM, v)), None)
            deal = (_num(bare.strip("$ ")), False) if bare else None
        deal = deal or read_deal(about)
        expires = next((d for d in map(parse_date, pick(_DATE_KEYS)) if d), None)
        special = None
        if not deal or deal[0] <= 0:
            special = _read_special(deal_text, about, str(r.get("terms", "")), expires)
            deal = (0.0, False)

        min_spend = next((_num(v.strip("$ ")) for v in pick(_MIN_KEYS) if re.fullmatch(r"\$?\s*" + _NUM, v)), None)
        if min_spend is None:
            min_spend = _num(_first_group(_MIN_SPEND.search(everything)) or 0)
        out.append({
            "description": (about or deal_text)[:200],
            "amount": round(deal[0], 2),
            "percent": deal[1],
            "min_spend": min_spend,
            "expires": expires,
            "special": special,
            "conditional": bool(_CONDITIONAL.search(everything)),
            "whole_order": bool(_WHOLE_ORDER.search(everything)),
        })
    return out


def _singular(w: str) -> str:
    if len(w) > 4 and w.endswith("oes"):
        return w[:-2]  # potatoes
    if len(w) > 4 and w.endswith(("shes", "ches", "xes")):
        return w[:-2]  # radishes
    if w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        w = w[:-1]
    return w[:-2] + "y" if len(w) > 3 and w.endswith("ie") else w  # berries, cookie


def words(text: str) -> set[str]:
    """The meaningful words in a name, singular and without sizes."""
    return {_singular(w) for w in _WORD.findall(text.lower()) if w not in _UNITS and len(w) > 1}


def match_item(text: str, items: list[str]) -> str | None:
    """The shopping-list item whose words all appear in the coupon text (most specific wins)."""
    have = words(text)
    hits = [(len(words(it)), it) for it in items if words(it) and words(it) <= have]
    return max(hits)[1] if hits else None


# ---------------------------------------------------------------- lists sent by the coupon clippers
# chain -> file in the private data repo
BOT_FILES = {"safeway": "coupons/safeway.json", "qfc": "coupons/qfc.json"}
STALE_DAYS = 3


def exported_age_days(data: bytes) -> float | None:
    """How long ago the clipper saved this list, or None if the file doesn't say."""
    try:
        when = datetime.fromisoformat(json.loads(data)["exported_at"])
        return (datetime.now(timezone.utc) - when).total_seconds() / 86400
    except (ValueError, KeyError, TypeError):
        return None


def same_deal(c: dict) -> tuple:
    """Identifies a coupon whatever shopping-list item it was put on."""
    return c["description"], round(float(c["amount"]), 2), bool(c["percent"]), c["expires"] or None
