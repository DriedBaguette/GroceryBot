"""Geocoding, store discovery, driving distances and map links.

Uses free OpenStreetMap services (Nominatim, Overpass) and the public OSRM router.
They're fine for light personal use; each has a fair-use policy, so don't hammer them.
"""
from __future__ import annotations

import math
import time
from urllib.parse import urlencode

import requests

UA = {"User-Agent": "personal-grocery-optimizer/0.1"}
NOMINATIM = "https://nominatim.openstreetmap.org/search"
OVERPASS_SERVERS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]
OSRM = "https://router.project-osrm.org"
TIMEOUT = 30

_last_nominatim = 0.0


def geocode(address: str) -> dict | None:
    """Return {'lat', 'lon', 'display_name'} or None."""
    global _last_nominatim
    wait = 1.1 - (time.time() - _last_nominatim)  # Nominatim allows 1 request/second
    if wait > 0:
        time.sleep(wait)
    _last_nominatim = time.time()
    r = requests.get(NOMINATIM, params={"q": address, "format": "jsonv2", "limit": 1, "countrycodes": "us"},
                     headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    rows = r.json()
    if not rows:
        return None
    return {"lat": float(rows[0]["lat"]), "lon": float(rows[0]["lon"]), "display_name": rows[0]["display_name"]}


def find_grocery_stores(lat: float, lon: float, radius_miles: float = 5) -> list[dict]:
    """Supermarkets and warehouse clubs (e.g. Costco) near a point, from OpenStreetMap."""
    radius_m = int(radius_miles * 1609.34)
    q = f"""
    [out:json][timeout:25];
    (
      nwr["shop"="supermarket"](around:{radius_m},{lat},{lon});
      nwr["shop"="wholesale"](around:{radius_m},{lat},{lon});
    );
    out center tags;
    """
    body, last_err = None, None
    for url in OVERPASS_SERVERS:  # public servers are often busy, so fall through to mirrors
        try:
            r = requests.post(url, data={"data": q}, headers=UA, timeout=60)
            r.raise_for_status()
            body = r.json()
            break
        except (requests.RequestException, ValueError) as e:
            last_err = e
    if body is None:
        raise requests.RequestException(f"All OpenStreetMap search servers failed: {last_err}")
    out = []
    for el in body.get("elements", []):
        tags = el.get("tags") or {}
        name = tags.get("name") or tags.get("brand")
        if not name:
            continue
        plat = el.get("lat") or (el.get("center") or {}).get("lat")
        plon = el.get("lon") or (el.get("center") or {}).get("lon")
        if plat is None:
            continue
        street = " ".join(x for x in (tags.get("addr:housenumber"), tags.get("addr:street")) if x)
        address = ", ".join(x for x in (street, tags.get("addr:city")) if x)
        where = tags.get("addr:city") or tags.get("addr:street")
        out.append({
            "name": f"{name} ({where})" if where else name,
            "chain": tags.get("brand") or name,
            "address": address,
            "lat": float(plat),
            "lon": float(plon),
            "miles_away": round(haversine_miles(lat, lon, plat, plon), 1),
        })
    out.sort(key=lambda s: s["miles_away"])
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
