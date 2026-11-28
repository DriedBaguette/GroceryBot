"""Car fuel economy from the EPA (fueleconomy.gov) and VIN decoding from NHTSA vPIC.

Both APIs are free and need no key.
"""
from __future__ import annotations

import requests

FE_BASE = "https://www.fueleconomy.gov/ws/rest"
VPIC_URL = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{vin}"
HEADERS = {"Accept": "application/json"}
TIMEOUT = 15

# Grocery runs are mostly surface streets, so weight city MPG more than the EPA's 55/45 mix.
CITY_SHARE = 0.7


def _menu(path: str, **params) -> list[dict]:
    r = requests.get(f"{FE_BASE}/vehicle/menu/{path}", params=params, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    if not r.text.strip():
        return []
    data = r.json() or {}
    items = data.get("menuItem", [])
    if isinstance(items, dict):  # a single result comes back as an object, not a list
        items = [items]
    return [{"text": str(i["text"]), "value": str(i["value"])} for i in items]


def years() -> list[str]:
    return [m["value"] for m in _menu("year")]


def makes(year: str) -> list[str]:
    return [m["value"] for m in _menu("make", year=year)]


def models(year: str, make: str) -> list[str]:
    return [m["value"] for m in _menu("model", year=year, make=make)]


def options(year: str, make: str, model: str) -> list[dict]:
    """Trims/engines for a model. Each option's 'value' is the EPA vehicle id."""
    return _menu("options", year=year, make=make, model=model)


def _num(d: dict, key: str) -> float:
    try:
        return float(d.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def _fuel_kind(fuel_type: str) -> str:
    f = fuel_type.lower()
    if "electric" in f:
        return "electric"
    if "diesel" in f:
        return "diesel"
    if "premium" in f:
        return "premium"
    if "midgrade" in f:
        return "midgrade"
    return "regular"


def details(vehicle_id: str) -> dict:
    r = requests.get(f"{FE_BASE}/vehicle/{vehicle_id}", headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    d = r.json()
    city, hwy, comb = _num(d, "city08"), _num(d, "highway08"), _num(d, "comb08")
    fuel = _fuel_kind(d.get("fuelType1") or d.get("fuelType") or "")
    errand_mpg = None
    if fuel != "electric":
        if city and hwy:
            errand_mpg = 1 / (CITY_SHARE / city + (1 - CITY_SHARE) / hwy)
        else:
            errand_mpg = comb or None
    extra = ", ".join(x for x in (d.get("trany"), f"{d['displ']}L" if d.get("displ") else None) if x)
    label = f"{d.get('year')} {d.get('make')} {d.get('model')}" + (f" ({extra})" if extra else "")
    return {
        "id": str(vehicle_id),
        "label": label,
        "city_mpg": city or None,
        "hwy_mpg": hwy or None,
        "comb_mpg": comb or None,
        "errand_mpg": round(errand_mpg, 1) if errand_mpg else None,
        "fuel": fuel,
        "kwh_per_100mi": _num(d, "combE") or None,
    }


def decode_vin(vin: str) -> dict:
    """Return {'year', 'make', 'model', 'trim'} for a VIN."""
    r = requests.get(VPIC_URL.format(vin=vin.strip().upper()), params={"format": "json"}, timeout=TIMEOUT)
    r.raise_for_status()
    res = (r.json().get("Results") or [{}])[0]
    out = {
        "year": res.get("ModelYear") or "",
        "make": res.get("Make") or "",
        "model": res.get("Model") or "",
        "trim": res.get("Trim") or "",
    }
    if not (out["year"] and out["make"] and out["model"]):
        raise ValueError(res.get("ErrorText") or "Could not decode that VIN")
    return out


def match_vin_options(decoded: dict, limit: int = 30) -> list[dict]:
    """Find EPA vehicle options matching a decoded VIN. Returns [{'text', 'value'}]."""
    year = decoded["year"]
    make = next((m for m in makes(year) if m.lower() == decoded["make"].lower()), None)
    if not make:
        return []
    want = decoded["model"].lower()
    cands = [m for m in models(year, make) if m.lower().startswith(want) or want in m.lower()]
    out: list[dict] = []
    for model in cands:
        for opt in options(year, make, model):
            out.append({"text": f"{year} {make} {model} – {opt['text']}", "value": opt["value"]})
            if len(out) >= limit:
                return out
    return out
