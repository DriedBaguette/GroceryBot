"""Kroger public API client (covers QFC and Fred Meyer).

Get a free client id/secret at https://developer.kroger.com (scope: product.compact).
This uses the app-only "client credentials" sign-in, so no Kroger account password is involved.
"""
from __future__ import annotations

import time

import requests

TOKEN_URL = "https://api.kroger.com/v1/connect/oauth2/token"
API = "https://api.kroger.com/v1"
TIMEOUT = 20


class KrogerError(RuntimeError):
    pass


class KrogerClient:
    def __init__(self, client_id: str, client_secret: str):
        self._auth = (client_id, client_secret)
        self._token: str | None = None
        self._expires = 0.0

    def _get_token(self) -> str:
        if self._token and time.time() < self._expires - 60:
            return self._token
        r = requests.post(
            TOKEN_URL,
            data={"grant_type": "client_credentials", "scope": "product.compact"},
            auth=self._auth,
            timeout=TIMEOUT,
        )
        if r.status_code != 200:
            raise KrogerError(f"Kroger sign-in failed ({r.status_code}). Check KROGER_CLIENT_ID / SECRET (.env or app Secrets).")
        body = r.json()
        self._token = body["access_token"]
        self._expires = time.time() + float(body.get("expires_in", 1800))
        return self._token

    def _get(self, path: str, params: dict | None = None) -> dict:
        r = requests.get(
            f"{API}{path}",
            params=params,
            headers={"Authorization": f"Bearer {self._get_token()}", "Accept": "application/json"},
            timeout=TIMEOUT,
        )
        if r.status_code != 200:
            raise KrogerError(f"Kroger API error {r.status_code}: {r.text[:200]}")
        return r.json()

    def find_locations(self, zip_code: str, radius_miles: int = 10, limit: int = 25) -> list[dict]:
        data = self._get("/locations", {
            "filter.zipCode.near": zip_code,
            "filter.radiusInMiles": radius_miles,
            "filter.limit": limit,
        }).get("data", [])
        out = []
        for loc in data:
            a = loc.get("address") or {}
            g = loc.get("geolocation") or {}
            out.append({
                "kroger_location_id": loc.get("locationId"),
                "name": loc.get("name"),
                "chain": loc.get("chain"),
                "address": ", ".join(x for x in (a.get("addressLine1"), a.get("city"), a.get("state"), a.get("zipCode")) if x),
                "lat": g.get("latitude"),
                "lon": g.get("longitude"),
            })
        return out

    @staticmethod
    def _offers(product: dict) -> list[dict]:
        out = []
        for it in product.get("items") or []:
            price = it.get("price") or {}
            regular = price.get("regular") or 0
            if not regular:  # no price means not sold at this store
                continue
            promo = price.get("promo") or 0
            effective = promo if 0 < promo < regular else regular
            ways = {str(k).lower(): bool(v) for k, v in (it.get("fulfillment") or {}).items()}
            out.append({
                "ship_only": ways.get("shiptohome", False) and not any(v for k, v in ways.items() if k != "shiptohome"),
                "product_id": product.get("productId"),
                "description": product.get("description") or "",
                "brand": product.get("brand") or "",
                "size": it.get("size") or "",
                "price": float(effective),
                "regular_price": float(regular),
                "on_sale": effective < regular,
            })
        return out

    def search_products(self, term: str, location_id: str, limit: int = 12) -> list[dict]:
        if len(term.strip()) < 3:
            return []
        data = self._get("/products", {
            "filter.term": term.strip(),
            "filter.locationId": location_id,
            "filter.limit": limit,
        }).get("data", [])
        offers = [o for p in data for o in self._offers(p)]
        return sorted(offers, key=lambda o: o["price"])

    def get_product(self, product_id: str, location_id: str) -> dict | None:
        data = self._get(f"/products/{product_id}", {"filter.locationId": location_id}).get("data") or {}
        offers = self._offers(data)
        return offers[0] if offers else None
