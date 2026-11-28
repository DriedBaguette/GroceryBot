import pytest
import requests

from grocery import geo

CENSUS_HIT = {"result": {"addressMatches": [
    {"coordinates": {"x": -122.33, "y": 47.60}, "matchedAddress": "600 4TH AVE, SEATTLE, WA, 98104"}]}}
CENSUS_MISS = {"result": {"addressMatches": []}}


class Fake:
    def __init__(self, body=None, status=200):
        self.body, self.status_code = body, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))

    def json(self):
        if self.body is None:  # an HTML "blocked" page with status 200
            raise requests.exceptions.JSONDecodeError("Expecting value", "\n<html>", 1)
        return self.body


def use(monkeypatch, **by_host):
    """by_host: census / zippopotam / nominatim / photon -> Fake. Anything else acts blocked."""
    def get(url, **kw):
        return next((f for host, f in by_host.items() if host in url), Fake(None))
    monkeypatch.setattr(geo.requests, "get", get)
    monkeypatch.setattr(geo.requests, "post", lambda *a, **k: Fake(status=504))
    monkeypatch.setattr(geo.time, "sleep", lambda s: None)


def photon(house, cc="US"):
    return Fake({"features": [{"properties": {"countrycode": cc, "housenumber": house, "street": "4th Avenue",
                                              "city": "Seattle", "name": "X"},
                               "geometry": {"coordinates": [-122.3, 47.6]}}]})


def test_address_found_when_nominatim_blocked(monkeypatch):
    use(monkeypatch, census=Fake(CENSUS_HIT))
    assert geo.geocode("600 4th Ave, Seattle")["lat"] == 47.60


def test_falls_through_to_photon(monkeypatch):
    use(monkeypatch, census=Fake(CENSUS_MISS), photon=photon("600"))
    assert geo.geocode("600 4th Ave, Seattle")["lon"] == -122.3


def test_photon_guess_with_wrong_house_number_rejected(monkeypatch):
    use(monkeypatch, census=Fake(CENSUS_MISS), photon=photon("999"))
    assert geo.geocode("600 4th Ave, Seattle") is None


def test_all_services_down_raises_readable_error(monkeypatch):
    use(monkeypatch)
    with pytest.raises(requests.RequestException, match="no lookup service"):
        geo.geocode("600 4th Ave, Seattle")


def test_zip_found_when_nominatim_blocked(monkeypatch):
    use(monkeypatch, zippopotam=Fake({"places": [{"place name": "Seattle", "state": "Washington",
                                                  "latitude": "47.60", "longitude": "-122.33"}]}))
    assert geo.geocode_zip("98104")["lat"] == 47.60


def test_unknown_zip_is_none(monkeypatch):
    use(monkeypatch, zippopotam=Fake(status=404), nominatim=Fake([]))
    assert geo.geocode_zip("00000") is None


def test_stores_found_when_overpass_and_nominatim_blocked(monkeypatch):
    use(monkeypatch, photon=photon("600"))
    stores = geo.find_grocery_stores(47.6, -122.3, 5)
    assert stores and stores[0]["name"] == "X (Seattle)"


def test_no_stores_anywhere_is_empty_list(monkeypatch):
    use(monkeypatch, photon=Fake({"features": []}), nominatim=Fake([]))
    assert geo.find_grocery_stores(47.6, -122.3, 5) == []
