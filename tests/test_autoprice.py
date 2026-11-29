from datetime import datetime, timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from grocery import autoprice as ap
from grocery import db
from grocery.kroger import KrogerError
from grocery.ui import save_grid_edits

APP = str(Path(__file__).resolve().parent.parent / "app.py")


def offer(desc, size, price, brand="Kroger", pid=None, **kw):
    return {"product_id": pid or desc, "description": desc, "brand": brand, "size": size, "price": price,
            "regular_price": price, "on_sale": False, **kw}


@pytest.mark.parametrize("text,expected", [
    ("1 gal", {"volume": 128}), ("1/2 gal", {"volume": 64}), ("milk 1 gal", {"volume": 128}), ("16 oz", {"weight": 16}),
    ("52 fl oz", {"volume": 52}), ("2 lb", {"weight": 32}), ("bananas lb", {"weight": 16}), ("eggs 12ct", {"count": 12}),
    ("6 pk / 12 fl oz", {"volume": 72, "count": 6}), ("1 dozen", {"count": 12}), ("frozen pizza", {}),
    ("12 ct", {"count": 12}), ("1 1/2 lb", {"weight": 24}), ("bread 20oz", {"weight": 20}), ("potatoes 5lb", {"weight": 80}),
])
def test_parse_size(text, expected):
    assert ap.parse_size(text) == pytest.approx(expected)


@pytest.mark.parametrize("item,good,bad", [
    ("milk 1 gal", "2% Reduced Fat Milk", "Chocolate Milk"), ("butter 16oz", "Salted Butter", "Creamy Peanut Butter"),
    ("apples lb", "Fuji Apples", "100% Apple Juice"), ("eggs 12ct", "Grade A Large Eggs", "Wide Egg Noodles"),
    ("potatoes 5lb", "Russet Potatoes", "Classic Potato Chips"), ("pasta 16oz", "Penne Pasta", "Traditional Pasta Sauce"),
    ("peanut butter 16oz", "Creamy Peanut Butter", "Peanut Butter Cookies"), ("rice 5lb", "Long Grain White Rice", "Rice Noodles"),
    ("toilet paper 12ct", "Ultra Soft Bath Tissue", "Toilet Paper Holder"), ("orange juice 52oz", "Orange Juice No Pulp", "Orange Soda"),
    ("tomatoes lb", "Tomato on the Vine", "Tomato Paste"), ("broccoli lb", "Broccoli Crowns", "Frozen Broccoli Florets"),
    ("chicken breast lb", "Boneless Skinless Chicken Breasts", "Breaded Chicken Breast Nuggets"),
    ("frozen vegetables 12oz", "Frozen Mixed Vegetables", "Vegetable Soup"), ("coffee 12oz", "Ground Coffee Medium Roast", "Coffee Creamer"),
    ("pasta sauce 24oz", "Traditional Pasta Sauce", "Penne Pasta"), ("onions lb", "Yellow Onions", "Onion Rings"),
    ("yogurt 32oz", "Plain Greek Yogurt", "Yogurt Smoothie"), ("bacon 16oz", "Hickory Smoked Bacon", "Turkey Bacon"),
])
def test_is_match(item, good, bad):
    assert ap.is_match(item, good) and not ap.is_match(item, bad)


@pytest.mark.parametrize("item,description", [
    ("milk 1 gal", "Vitamin D Whole Milk Gallon"), ("butter 16oz", "Sweet Cream Salted Butter Sticks"),
    ("bread 20oz", "White Sandwich Bread"), ("toilet paper 12ct", "Ultra Strong Toilet Paper 12 Mega Rolls"),
    ("paper towels 6ct", "Select-A-Size Paper Towels 6 Double Rolls"), ("carrots 2lb", "Baby-Cut Carrots"),
    ("eggs 12ct", "Cage Free Large White Eggs"), ("ground beef lb", "80/20 Ground Beef Roll"),
    ("frozen pizza", "Four Cheese Frozen Pizza"), ("black beans 15oz", "Canned Black Beans"),
    ("orange juice 52oz", "Orange Juice with Calcium and Vitamin D"), ("yogurt 32oz", "High Protein Plain Yogurt"),
])
def test_common_product_names_are_not_rejected(item, description):
    assert ap.is_match(item, description)


def test_same_size_beats_a_cheaper_other_size():
    best = ap.choose("milk 1 gal", [offer("2% Milk", "1/2 gal", 2.0), offer("2% Milk", "1 gal", 3.5), offer("Whole Milk", "1 gal", 3.9)])
    assert best["price"] == 3.5 and best["quality"] == "same size"


def test_other_size_is_converted_and_marked():
    best = ap.choose("cereal 12oz", [offer("Corn Flakes Cereal" .replace("Corn ", ""), "18 oz", 4.5)])
    assert best["price"] == 3.0 and best["quality"] == "converted"
    assert ap.choose("cereal 12oz", [offer("Flakes Cereal", "60 oz", 9.0)]) is None


def test_per_pound_items_use_bags_only_if_nothing_is_sold_by_the_pound():
    bag, loose = offer("Gala Apples Bag", "3 lb", 4.5), offer("Gala Apples", "1 lb", 1.99)
    assert ap.choose("apples lb", [bag, loose])["price"] == 1.99
    assert ap.choose("apples lb", [bag])["price"] == 1.5
    assert ap.choose("apples lb", [offer("Gala Apple", "1 each", 0.9)]) is None


def test_ship_to_home_products_are_ignored():
    assert ap.choose("milk 1 gal", [offer("Milk", "1 gal", 1.0, ship_only=True)]) is None


class Fake:
    def __init__(self, products, fail=()):
        self.products, self.fail, self.searches = products, fail, 0

    def _get_token(self):
        pass

    def search_products(self, term, loc, limit=12):
        self.searches += 1
        if any(f in term for f in self.fail):
            raise KrogerError("boom")
        return self.products

    def get_product(self, pid, loc):
        return offer("picked", "1 gal", 9.99)


STORE = {"id": 1, "kroger_location_id": "L1"}


def row(item, source, hours_old=100):
    return {"store_id": 1, "item": item, "source": source, "product": "P", "product_id": "X",
            "updated_at": (datetime.now() - timedelta(hours=hours_old)).isoformat(timespec="seconds")}


def test_pull_keeps_typed_prices_and_refreshes_picked_ones():
    got = ap.pull(Fake([offer("2% Milk", "1 gal", 3.5)]), [STORE], ["milk 1 gal", "eggs 12ct", "tea"],
                  [row("eggs 12ct", "manual"), row("tea", "kroger")], {}, force=True)
    by = {r["item"]: r for r in got}
    assert set(by) == {"milk 1 gal", "tea"}
    assert by["milk 1 gal"]["source"] == "kroger-auto" and by["milk 1 gal"]["price"] == 3.5
    assert by["tea"]["status"] == "refreshed" and by["tea"]["source"] == "kroger" and by["tea"]["price"] == 9.99


def test_daily_refresh_skips_fresh_prices_and_recent_misses():
    client = Fake([])
    now = datetime.now().isoformat()
    assert ap.pull(client, [STORE], ["milk 1 gal", "caviar"], [row("milk 1 gal", "kroger-auto", 1)], {"1|caviar": now}) == []
    assert client.searches == 0
    assert len(ap.pull(client, [STORE], ["milk 1 gal", "caviar"], [row("milk 1 gal", "kroger-auto", 30)], {})) == 2


def test_one_failed_lookup_does_not_stop_the_rest():
    got = ap.pull(Fake([offer("2% Milk", "1 gal", 3.5)], fail=["egg"]), [STORE], ["eggs 12ct", "milk 1 gal"], [], {})
    assert {r["item"]: r["status"] for r in got} == {"eggs 12ct": "error", "milk 1 gal": "same size"}


def test_button_fills_prices_then_plan_works(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(db, "on_write", [])
    monkeypatch.setattr("grocery.ui.ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr("grocery.ui.road_matrix", lambda pts: ([[0.0] * len(pts) for _ in pts],) * 2 + (True,))
    monkeypatch.setattr("grocery.ui.road_path", lambda pts: None)
    monkeypatch.setattr("grocery.ui.kroger_client", lambda: Fake([offer("2% Milk", "1 gal", 3.5), offer("Grade A Eggs", "12 ct", 2.5)]))
    for k in ("GROCERY_DATA_REPO", "GROCERY_DATA_TOKEN", "APP_PASSWORD", "EIA_API_KEY"):
        monkeypatch.setenv(k, "")
    db.init_db()
    db.set_setting("setup_complete", True)
    db.set_setting("mpg_override", 30.0)
    db.set_setting("home", {"address": "x", "street": "", "lat": 47.7, "lon": -122.2, "display_name": "x"})
    db.add_store(name="QFC", chain="QFC", lat=47.8, lon=-122.2, kroger_location_id="L1")
    db.save_shopping_list([{"item": "milk 1 gal", "qty": 2}, {"item": "eggs 12ct", "qty": 1}, {"item": "caviar", "qty": 1}])
    at = AppTest.from_file(APP, default_timeout=30)
    at.secrets["UNUSED"] = "x"
    at.run()
    at.button(key="auto_prices_prices").click().run()
    assert not at.exception
    assert {p["item"]: p["price"] for p in db.get_prices()} == {"milk 1 gal": 3.5, "eggs 12ct": 2.5}
    assert any("Filled 2 of 3 prices" in s.value for s in at.success)
    next(b for b in at.button if b.label == "Find the cheapest plan").click().run()
    assert not at.exception
    assert any(h.value == "Best plan: $9.50" for h in at.subheader)


def loc(lid, chain, lat, name="x", lon=-122.2):
    return {"kroger_location_id": lid, "chain": chain, "name": name, "lat": lat, "lon": lon, "address": ""}


def test_stores_added_by_address_are_linked_to_kroger():
    def store(i, chain, lat, lid=None):
        return {"id": i, "chain": chain, "lat": lat, "lon": -122.2, "kroger_location_id": lid}
    stores = [store(1, "QFC", 47.700), store(2, "Fred Meyer", 47.750), store(3, "Safeway", 47.700), store(4, "QFC", 47.9),
              store(5, "QFC", 47.8, "taken")]
    locs = [loc("q1", "QFC", 47.7005), loc("fuel", "FRED MEYER", 47.750, "Fred Meyer Fuel Center"),
            loc("f1", "FRED", 47.7502), loc("taken", "QFC", 47.8)]
    assert ap.link(stores, locs) == {1: "q1", 2: "f1"}
    assert ap.link([store(1, "QFC", 47.700), store(2, "QFC", 47.7004)], [loc("q1", "QFC", 47.7003)]) == {2: "q1"}


class LinkFake:
    def _get_token(self):
        pass

    def find_locations(self, zip_code, radius, limit):
        return [loc("L1", "QFC", 47.8)]

    def search_products(self, term, location, limit):
        assert location == "L1"
        return [offer("2% Milk", "1 gal", 3.5)]


def test_pull_links_stores_first(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(db, "on_write", [])
    monkeypatch.setattr("grocery.ui.ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr("grocery.ui.kroger_client", lambda: LinkFake())
    for k in ("GROCERY_DATA_REPO", "GROCERY_DATA_TOKEN", "APP_PASSWORD", "EIA_API_KEY"):
        monkeypatch.setenv(k, "")
    db.init_db()
    db.set_setting("setup_complete", True)
    db.add_store(name="QFC", chain="QFC", lat=47.8, lon=-122.2)
    db.add_store(name="Far QFC", chain="QFC", lat=48.2, lon=-122.2)
    db.save_shopping_list([{"item": "milk 1 gal", "qty": 1}])
    at = AppTest.from_file(APP, default_timeout=30)
    at.secrets["UNUSED"] = "x"
    at.run()
    at.button(key="auto_prices_prices").click().run()
    assert not at.exception
    assert {s["name"]: s["kroger_location_id"] for s in db.list_stores()} == {"QFC": "L1", "Far QFC": None}
    assert [p["price"] for p in db.get_prices()] == [3.5]
    assert any("Far QFC" in w.value for w in at.warning)


@pytest.fixture
def opened(monkeypatch, tmp_path):
    """Opens the app with a QFC, a Fake Kroger and no prices. Nothing has been tapped."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(db, "on_write", [])
    monkeypatch.setattr("grocery.ui.ENV_PATH", tmp_path / ".env")
    fake = Fake([offer("2% Milk", "1 gal", 3.5), offer("Grade A Eggs", "12 ct", 2.5)], fail=["tea"])
    monkeypatch.setattr("grocery.ui.kroger_client", lambda: fake)
    for k in ("GROCERY_DATA_REPO", "GROCERY_DATA_TOKEN", "APP_PASSWORD", "EIA_API_KEY"):
        monkeypatch.setenv(k, "")
    db.init_db()
    db.set_setting("setup_complete", True)
    db.add_store(name="QFC", chain="QFC", lat=47.8, lon=-122.2, kroger_location_id="L1")
    db.save_shopping_list([{"item": "milk 1 gal", "qty": 2}])
    at = AppTest.from_file(APP, default_timeout=30)
    at.secrets["UNUSED"] = "x"
    at.fake = fake
    return at


def prices():
    return {p["item"]: p["price"] for p in db.get_prices()}


def test_prices_fill_in_when_the_app_opens_and_when_the_list_changes(opened):
    at = opened.run()
    assert not at.exception
    assert prices() == {"milk 1 gal": 3.5}
    n = at.fake.searches
    at.run()
    assert at.fake.searches == n  # up to date
    db.save_shopping_list([{"item": "milk 1 gal", "qty": 2}, {"item": "eggs 12ct", "qty": 1}])
    at.run()
    assert prices() == {"milk 1 gal": 3.5, "eggs 12ct": 2.5}
    assert at.fake.searches == n + 1  # only the new item
    assert any("Filled 2 of 2 prices" in x.value for x in at.success)


def test_typed_prices_are_not_replaced(opened):
    db.upsert_price(db.list_stores()[0]["id"], "milk 1 gal", 9)
    opened.run()
    assert prices() == {"milk 1 gal": 9} and opened.fake.searches == 0


def test_failed_lookups_are_not_retried_on_every_tap(opened):
    db.save_shopping_list([{"item": "tea", "qty": 1}])
    at = opened.run()
    assert not at.exception and prices() == {}
    n = at.fake.searches
    at.run()
    at.run()
    assert at.fake.searches == n


def test_stopping_partway_keeps_what_was_found():
    class Stop(BaseException):
        pass
    got = []

    def progress(done, r):
        got.append(r["item"])
        raise Stop
    with pytest.raises(Stop):
        ap.pull(Fake([offer("2% Milk", "1 gal", 3.5)]), [STORE], ["milk 1 gal", "milk 2 gal"], [], {}, progress=progress)
    assert got == ["milk 1 gal"]


def test_grid_edits_are_saved_once(opened):
    sid = db.list_stores()[0]["id"]
    items, cols, saved = ["milk 1 gal"], {"QFC": sid}, {}
    assert save_grid_edits({0: {"QFC": 4}}, saved, items, cols) == 1
    assert prices() == {"milk 1 gal": 4}
    db.upsert_price(sid, "milk 1 gal", 5)  # changed on another device
    assert save_grid_edits({0: {"QFC": 4}}, saved, items, cols) == 0
    assert prices() == {"milk 1 gal": 5}
    assert save_grid_edits({0: {"QFC": None}}, saved, items, cols) == 1
    assert prices() == {}


def test_cleared_price_stays_cleared_until_the_button_is_tapped(opened):
    at = opened.run()
    sid = db.list_stores()[0]["id"]
    save_grid_edits({0: {"QFC": None}}, {}, ["milk 1 gal"], {"QFC": sid})
    db.save_shopping_list([{"item": "milk 1 gal", "qty": 1}, {"item": "eggs 12ct", "qty": 1}])
    at.run()
    assert prices() == {"eggs 12ct": 2.5}
    at.button(key="auto_prices_prices").click().run()
    assert prices() == {"milk 1 gal": 3.5, "eggs 12ct": 2.5}
