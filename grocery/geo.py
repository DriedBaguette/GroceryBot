"""Geocoding, store discovery, driving distances and map links.

Uses the US Census geocoder, Zippopotam (ZIPs), free OpenStreetMap services (Nominatim, Photon,
Overpass) and the public OSRM router.
They're fine for light personal use; each has a fair-use policy, so don't hammer them.
"""
from __future__ import annotations

import math
import re
import time
from urllib.parse import quote, urlencode

import requests

UA = {"User-Agent": "personal-grocery-optimizer/0.1"}
NOMINATIM = "https://nominatim.openstreetmap.org/search"
CENSUS = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"
ZIPPOPOTAM = "https://api.zippopotam.us/us"
PHOTON = "https://photon.komoot.io"
OVERPASS = "https://overpass-api.de/api/interpreter"
OSRM = "https://router.project-osrm.org"
TIMEOUT = 30

_last_nominatim = 0.0


def _nominatim(params: dict) -> list[dict]:
    global _last_nominatim
    wait = 1.1 - (time.time() - _last_nominatim)  # Nominatim allows 1 request/second
    if wait > 0:
        time.sleep(wait)
    _last_nominatim = time.time()
    r = requests.get(NOMINATIM, params={"format": "jsonv2", "countrycodes": "us", **params}, headers=UA,
                     timeout=15)
    r.raise_for_status()
    return r.json()


def _first(lookups) -> dict | None:
    """Try lookups in order and return the first match.

    Any one service may be down or refuse a hosted server (shared addresses get rate-limited), so an
    error just moves on to the next. Raises only if every one of them failed.
    """
    errors, answered = [], False
    for fn in lookups:
        try:
            found = fn()
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as e:
            errors.append(f"{fn.__name__.strip('_')}: {type(e).__name__}")
            continue
        answered = True
        if found:
            return found
    if not answered:
        raise requests.RequestException("no lookup service is reachable right now (" + ", ".join(errors) + ")")
    return None


def _get(url: str, params: dict | None = None) -> dict:
    r = requests.get(url, params=params, headers=UA, timeout=15)
    r.raise_for_status()
    return r.json()


def _nominatim_one(params: dict) -> dict | None:
    rows = _nominatim({**params, "limit": 1})
    if not rows:
        return None
    return {"lat": float(rows[0]["lat"]), "lon": float(rows[0]["lon"]), "display_name": rows[0]["display_name"]}


def geocode(address: str) -> dict | None:
    """Return {'lat', 'lon', 'display_name'} or None."""
    address = address.strip()

    def census():
        matches = _get(CENSUS, {"address": address, "benchmark": "Public_AR_Current",
                                "format": "json"})["result"]["addressMatches"]
        if not matches:
            return None
        c = matches[0]["coordinates"]
        return {"lat": float(c["y"]), "lon": float(c["x"]), "display_name": matches[0]["matchedAddress"]}

    def nominatim():
        return _nominatim_one({"q": address})

    def photon():
        house = re.match(r"\d+", address)
        for f in _get(f"{PHOTON}/api/", {"q": address, "limit": 5})["features"]:
            p = f["properties"]
            # Photon guesses when unsure, so a street address must match on the house number.
            if p.get("countrycode") != "US" or (house and p.get("housenumber") != house.group()):
                continue
            lon, lat = f["geometry"]["coordinates"]
            street = " ".join(x for x in (p.get("housenumber"), p.get("street")) if x)
            name = ", ".join(x for x in (p.get("name"), street, p.get("city"), p.get("state"), p.get("postcode")) if x)
            return {"lat": float(lat), "lon": float(lon), "display_name": name}
        return None

    return _first([census, nominatim, photon])


def geocode_zip(zip_code: str) -> dict | None:
    """Center of a US ZIP code."""
    zip_code = zip_code.strip()

    def zippopotam():
        r = requests.get(f"{ZIPPOPOTAM}/{quote(zip_code, safe='')}", headers=UA, timeout=15)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        place = r.json()["places"][0]
        return {"lat": float(place["latitude"]), "lon": float(place["longitude"]),
                "display_name": f"{place['place name']}, {place['state']}, {zip_code}"}

    def nominatim():
        return _nominatim_one({"postalcode": zip_code})

    return _first([zippopotam, nominatim])


def _store(name, brand, street, city, plat, plon, lat, lon) -> dict:
    where = city or street
    return {
        "name": f"{name} ({where})" if where else name,
        "chain": brand or name,
        "address": ", ".join(x for x in (street, city) if x),
        "lat": float(plat),
        "lon": float(plon),
        "miles_away": round(haversine_miles(lat, lon, float(plat), float(plon)), 1),
    }


def find_grocery_stores(lat: float, lon: float, radius_miles: float = 5) -> list[dict]:
    """Supermarkets and warehouse clubs (e.g. Costco) near a point, from OpenStreetMap.

    Tries the Overpass API first (most complete); it's often overloaded, so falls back to Photon, then Nominatim.
    """
    def overpass():
        return _overpass_stores(lat, lon, radius_miles)

    def photon():
        return _photon_stores(lat, lon, radius_miles)

    def nominatim():
        return _nominatim_stores(lat, lon, radius_miles)

    out = _first([overpass, photon, nominatim]) or []
    out.sort(key=lambda s: s["miles_away"])
    return out


def _photon_stores(lat: float, lon: float, radius_miles: float) -> list[dict]:
    out = []
    for tag in ("shop:supermarket", "shop:wholesale"):
        for f in _get(f"{PHOTON}/reverse", {"lat": lat, "lon": lon, "radius": radius_miles * 1.60934,
                                            "limit": 50, "osm_tag": tag})["features"]:
            p = f["properties"]
            if not p.get("name"):
                continue
            plon, plat = f["geometry"]["coordinates"]
            street = " ".join(x for x in (p.get("housenumber"), p.get("street")) if x)
            s = _store(p["name"], p["name"], street, p.get("city"), plat, plon, lat, lon)
            if s["miles_away"] <= radius_miles:
                out.append(s)
    return out


def _nominatim_stores(lat: float, lon: float, radius_miles: float) -> list[dict]:
    dlat = radius_miles / 69.0
    dlon = radius_miles / (69.0 * math.cos(math.radians(lat)))
    box = f"{lon - dlon},{lat + dlat},{lon + dlon},{lat - dlat}"
    out, seen = [], set()
    for q in ("supermarket", "Costco"):
        for x in _nominatim({"q": q, "limit": 40, "bounded": 1, "addressdetails": 1, "viewbox": box}):
            if x.get("osm_id") in seen or not x.get("name"):
                continue
            seen.add(x.get("osm_id"))
            a = x.get("address") or {}
            street = " ".join(v for v in (a.get("house_number"), a.get("road")) if v)
            city = a.get("city") or a.get("town") or a.get("village") or a.get("suburb")
            s = _store(x["name"], x["name"], street, city, x["lat"], x["lon"], lat, lon)
            if s["miles_away"] <= radius_miles:
                out.append(s)
    return out


def _overpass_stores(lat: float, lon: float, radius_miles: float) -> list[dict]:
    radius_m = int(radius_miles * 1609.34)
    q = f"""
    [out:json][timeout:25];
    (
      nwr["shop"="supermarket"](around:{radius_m},{lat},{lon});
      nwr["shop"="wholesale"](around:{radius_m},{lat},{lon});
    );
    out center tags;
    """
    r = requests.post(OVERPASS, data={"data": q}, headers=UA, timeout=15)
    r.raise_for_status()
    out = []
    for el in r.json().get("elements", []):
        tags = el.get("tags") or {}
        name = tags.get("name") or tags.get("brand")
        plat = el.get("lat") or (el.get("center") or {}).get("lat")
        plon = el.get("lon") or (el.get("center") or {}).get("lon")
        if not name or plat is None:
            continue
        street = " ".join(x for x in (tags.get("addr:housenumber"), tags.get("addr:street")) if x)
        out.append(_store(name, tags.get("brand"), street, tags.get("addr:city"), plat, plon, lat, lon))
    return out


def haversine_miles(lat1, lon1, lat2, lon2) -> float:
    r = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _coords(points: list[tuple[float, float]]) -> str:
    return ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in points)


def driving_matrix(points: list[tuple[float, float]]) -> tuple[list[list[float]], list[list[float]], bool]:
    """Miles and minutes between every pair of (lat, lon) points.

    Returns (miles, minutes, used_real_roads). Falls back to straight-line distance
    x1.35 at 28 mph if the router can't be reached.
    """
    n = len(points)
    miles = [[0.0] * n for _ in range(n)]
    minutes = [[0.0] * n for _ in range(n)]
    real = False
    try:
        r = requests.get(f"{OSRM}/table/v1/driving/{_coords(points)}",
                         params={"annotations": "distance,duration"}, headers=UA, timeout=TIMEOUT)
        r.raise_for_status()
        body = r.json()
        if body.get("code") == "Ok":
            dist, dur = body["distances"], body["durations"]
            real = True
            for i in range(n):
                for j in range(n):
                    if dist[i][j] is not None and dur[i][j] is not None:
                        miles[i][j] = dist[i][j] / 1609.34
                        minutes[i][j] = dur[i][j] / 60
                    else:
                        miles[i][j] = minutes[i][j] = -1
    except (requests.RequestException, KeyError, ValueError):
        pass
    for i in range(n):
        for j in range(n):
            if i != j and (not real or miles[i][j] < 0):
                d = haversine_miles(*points[i], *points[j]) * 1.35
                miles[i][j] = d
                minutes[i][j] = d / 28 * 60
    return miles, minutes, real


def route_path(points: list[tuple[float, float]]) -> list[list[float]] | None:
    """Road geometry [[lon, lat], ...] through the points in order, or None."""
    if len(points) < 2:
        return None
    try:
        r = requests.get(f"{OSRM}/route/v1/driving/{_coords(points)}",
                         params={"overview": "full", "geometries": "geojson"}, headers=UA, timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()["routes"][0]["geometry"]["coordinates"]
    except (requests.RequestException, KeyError, IndexError, ValueError):
        return None


def google_maps_link(home: tuple[float, float], stops: list[tuple[float, float]]) -> str:
    params = {
        "api": "1",
        "origin": f"{home[0]},{home[1]}",
        "destination": f"{home[0]},{home[1]}",
        "travelmode": "driving",
    }
    if stops:
        params["waypoints"] = "|".join(f"{lat},{lon}" for lat, lon in stops)
    return "https://www.google.com/maps/dir/?" + urlencode(params)
