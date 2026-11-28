import json
import sqlite3

import pytest

from grocery import coupons, db
from grocery.optimizer import Coupon, Delivery, Store, TripCosts, optimize

NEAR = ([[0, 0], [0, 0]], [[0, 0], [0, 0]])


def best(store, items, matrix=NEAR, trip=TripCosts(0.0)):
    return optimize(items, [store], *matrix, trip)[0][0]


# ---------------------------------------------------------------- discounts
def test_discount_comes_off_after_item_coupon():
    s = Store(1, "Safeway", {"milk": 4.0, "chips": 5.0, "wine": 10.0}, item_coupons={"chips": [Coupon(1.0)]},
              discounts={"milk": 10, "chips": 15, "wine": 0})
    p = best(s, {"milk": 1, "chips": 1, "wine": 1})
    # milk 4 -10% = 3.60; chips (5-1) -15% = 3.40; wine 10
    assert p.total == pytest.approx(17.0)
    assert p.discount_savings == pytest.approx(1.0)
    assert p.shelf_cost - p.coupon_savings - p.discount_savings == pytest.approx(p.total)


def test_discount_not_applied_to_delivery():
    s = Store(1, "S", {"milk": 10.0}, delivery=Delivery(), discounts={"milk": 10})
    plans, _ = optimize({"milk": 1}, [s], [[0, 100], [100, 0]], [[0, 0], [0, 0]], TripCosts(1.0))
    delivered = next(p for p in plans if p.visits[0].mode == "delivery")
    assert delivered.total == pytest.approx(10.0) and delivered.discount_savings == 0


def test_discount_changes_which_store_is_cheapest():
    a = Store(1, "Discounted", {"milk": 4.2}, discounts={"milk": 10})
    b = Store(2, "Other", {"milk": 4.0})
    zero = [[0] * 3 for _ in range(3)]
    assert optimize({"milk": 1}, [a, b], zero, zero, TripCosts(0.0))[0][0].visits[0].name == "Discounted"


def test_percent_and_minimum_item_coupons():
    s = Store(1, "S", {"milk": 4.0}, item_coupons={"milk": [Coupon(25, percent=True), Coupon(5, min_spend=20)]})
    assert best(s, {"milk": 1}).total == pytest.approx(3.0)   # $5 off needs $20 of milk
    assert best(s, {"milk": 5}).total == pytest.approx(15.0)  # both give $5


def test_coupon_never_exceeds_price():
    assert Coupon(5).value(3) == 3


# ---------------------------------------------------------------- database
@pytest.fixture
def database(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(db, "on_write", [])
    return tmp_path / "t.db"


def test_existing_database_is_upgraded_without_losing_data(database):
    c = sqlite3.connect(database)
    c.executescript(db.SCHEMA)  # the original tables, without the new columns
    c.execute("INSERT INTO stores(id, name) VALUES(1, 'Safeway')")
    c.execute("INSERT INTO prices(store_id, item, price, updated_at) VALUES(1, 'milk', 4, 'x')")
    c.execute("INSERT INTO coupons(store_id, item, amount) VALUES(1, 'milk', 0.5)")
    c.commit()
    c.close()
    db.init_db()
    db.init_db()  # safe to run every time
    assert db.list_stores()[0]["discount_pct"] == 0
    assert db.get_prices()[0]["discount_type"] == "normal"
    assert db.list_coupons()[0]["amount"] == 0.5 and db.list_coupons()[0]["percent"] == 0


def test_coupons_are_kept_per_store_and_not_duplicated(database):
    db.init_db()
    a, b = db.add_store(name="A", lat=1, lon=1), db.add_store(name="B", lat=2, lon=2)
    row = {"item": "Milk", "amount": 1, "percent": False, "min_spend": 0, "description": "x", "expires": None}
    assert db.add_coupons([a, b], [row]) == 2
    assert db.add_coupons([a, b], [row]) == 0
    db.save_store_coupons(a, [])
    assert [c["store_id"] for c in db.list_coupons()] == [b]


def test_discount_type_survives_price_update(database):
    db.init_db()
    a = db.add_store(name="A", lat=1, lon=1)
    db.upsert_price(a, "chips", 5)
    db.set_discount_types(a, {"chips": "brand"})
    db.upsert_price(a, "chips", 6)
    assert db.get_prices()[0]["discount_type"] == "brand"


def test_new_store_gets_its_chains_discount(database):
    db.init_db()
    a = db.add_store(name="Safeway 1", chain="Safeway", lat=1, lon=1)
    db.update_store(a, discount_pct=10, brand_discount_pct=15, brand_name="Signature Select")
    db.add_store(name="Safeway 2", chain="safeway ", lat=2, lon=2)
    db.add_store(name="QFC", chain="QFC", lat=3, lon=3)
    db.add_store(name="Corner shop", lat=4, lon=4)
    got = {s["name"]: (s["discount_pct"], s["brand_discount_pct"], s["brand_name"]) for s in db.list_stores()}
    assert got["Safeway 2"] == (10, 15, "Signature Select")
    assert got["QFC"] == got["Corner shop"] == (0, 0, None)


# ---------------------------------------------------------------- reading coupon files
@pytest.mark.parametrize("text,expected", [
    ("$1.00 OFF", (1.0, False)), ("Save $2 on eggs", (2.0, False)), ("50¢ off", (0.5, False)),
    ("20% off", (20.0, True)), ("$10 off $75", (10.0, False)), ("$2.99 each", None), ("100% juice", None),
    ("BOGO free", None), ("$1,000 off", (1000.0, False)),
])
def test_read_deal(text, expected):
    assert coupons.read_deal(text) == expected


@pytest.mark.parametrize("value,expected", [
    ("2026-12-05T23:59:59-08:00", "2026-12-05"), ("12/5/2026", "2026-12-05"), ("12/05/26 11:59 PM", "2026-12-05"),
    ("Dec 5, 2026", "2026-12-05"), ("1796543999000", "2026-12-05"), ("2026-12-06T07:59:59Z", "2026-12-05"), ("soon", None), ("", None),
])
def test_parse_date(value, expected):
    assert coupons.parse_date(value) == expected


def test_parse_csv():
    data = ("Title,Offer,Expiration Date,Account Email\n"
            "Lucerne Eggs 12 ct,$1.00 OFF,12/31/2026,me@example.com\n"
            "Your next order,$10 off $75,2026-12-31,me@example.com\n"
            "Chips,$2.99 each,2026-12-31,me@example.com\n"
            "Milk,Save $1 when you buy 2,2026-12-31,me@example.com\n").encode("utf-8-sig")
    found, skipped = coupons.parse("c.csv", data)
    assert skipped == 1 and len(found) == 3
    eggs, order, milk = found
    assert (eggs["amount"], eggs["expires"], eggs["min_spend"], eggs["whole_order"]) == (1.0, "2026-12-31", 0, False)
    assert (order["amount"], order["min_spend"], order["whole_order"]) == (10.0, 75.0, True)
    assert milk["conditional"] and not eggs["conditional"]
    assert "me@example.com" not in json.dumps(found)


def test_parse_nested_json_and_bare_amounts():
    data = json.dumps({"status": "ok", "data": {"coupons": [
        {"name": "Bananas", "amount": 0.5, "endDate": "1796500800000", "active": True},
        {"name": "Bread", "offerPrice": "20% OFF", "minSpend": "$5.00"}]}}).encode()
    found, skipped = coupons.parse("c.json", data)
    assert skipped == 0
    assert [(c["amount"], c["percent"], c["min_spend"]) for c in found] == [(0.5, False, 0), (20.0, True, 5.0)]


@pytest.mark.parametrize("text,terms,expected", [
    ("$4.00 OFF when you buy ONE(1) Example Cereal. Valid on 10 oz or larger.", "$4.00 OFF When Buy 1 Limit 1", False),
    ("6-count.", "$0.50 off", False), ("Gluten free. Limit 1.", "$0.75 off Limit 1", False),
    ("$1 off when you buy TWO (2)", "", True), ("13 oz.", "$1.00 off When Buy 2", True),
    ("Buy one get one 50% off", "", True), ("$2 off any 3", "", True), ("Must buy 10 items", "", True),
])
def test_only_real_extra_terms_are_flagged(text, terms, expected):
    data = json.dumps([{"title": "X", "offer": "$1.00 off", "description": text, "terms": terms}]).encode()
    assert coupons.parse("s.json", data)[0][0]["conditional"] is expected


def test_real_safeway_export_shape():
    data = json.dumps({"store": "Safeway", "exported_at": "2026-11-28T22:40:00+00:00", "coupons": [
        {"title": "Example Paper Towels", "offer": "$0.50 off", "description": "6-count.", "terms": "$0.50 off",
         "expires": "1797361200000"},
        {"title": "Example Peanut Butter", "offer": "$0.75 off", "description": "16-oz. Limit 1.",
         "terms": "$0.75 off Limit 1", "expires": "1795978800000"}]}).encode()
    found, skipped = coupons.parse("safeway.json", data)
    assert skipped == 0
    assert [(c["amount"], c["percent"], c["min_spend"], c["expires"], c["conditional"], c["whole_order"])
            for c in found] == [(0.5, False, 0, "2026-12-15", False, False), (0.75, False, 0, "2026-11-29", False, False)]
    assert coupons.match_item(found[1]["description"], ["peanut butter 16oz"]) == "peanut butter 16oz"


@pytest.mark.parametrize("name,data", [("a.json", b"{bad"), ("a.csv", b""), ("a.json", b"[]"),
                                       ("a.csv", b"x" * (coupons.MAX_BYTES + 1))])
def test_bad_files_give_a_readable_error(name, data):
    with pytest.raises(ValueError):
        coupons.parse(name, data)


def test_match_item_needs_every_word():
    items = ["eggs 12ct", "milk 1 gal", "chicken breast lb", "chocolate milk 1 gal"]
    assert coupons.match_item("Lucerne Large Egg, 12 ct", items) == "eggs 12ct"
    assert coupons.match_item("Chocolate Milk half gallon", items) == "chocolate milk 1 gal"
    assert coupons.match_item("Chicken Nuggets", items) is None
