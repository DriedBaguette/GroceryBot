"""Weekly retail fuel prices from the U.S. EIA (free API key: https://www.eia.gov/opendata/)."""
from __future__ import annotations

from dataclasses import dataclass

import requests

EIA_URL = "https://api.eia.gov/v2/petroleum/pri/gnd/data/"
PRODUCT_CODES = {"regular": "EPMR", "midgrade": "EPMM", "premium": "EPMP", "diesel": "EPD2D"}
AREAS = [("Y48SE", "Seattle"), ("SWA", "Washington")]  # try Seattle first, then the state average


@dataclass
class GasPrice:
    price: float
    week: str
    area: str


def latest_price(api_key: str, fuel: str = "regular") -> GasPrice | None:
    code = PRODUCT_CODES.get(fuel, "EPMR")
    for area, label in AREAS:
        params = {
            "api_key": api_key,
            "frequency": "weekly",
            "data[0]": "value",
            "facets[duoarea][]": area,
            "facets[product][]": code,
            "sort[0][column]": "period",
            "sort[0][direction]": "desc",
            "length": 1,
        }
        r = requests.get(EIA_URL, params=params, timeout=15)
        r.raise_for_status()
        rows = (r.json().get("response") or {}).get("data") or []
        if rows and rows[0].get("value") not in (None, ""):
            return GasPrice(float(rows[0]["value"]), rows[0]["period"], label)
    return None
