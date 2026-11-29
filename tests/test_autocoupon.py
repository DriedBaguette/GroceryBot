import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests
from streamlit.testing.v1 import AppTest

from grocery import autocoupon, cloud, coupons, db

APP = str(Path(__file__).resolve().parent.parent / "app.py")


def bot_list(*offers, days_old=0):
    when = datetime.now(timezone.utc) - timedelta(days=days_old)
    return json.dumps({"exported_at": when.isoformat(timespec="seconds"), "coupons": [
        {"title": t, "offer": o, "description": "", "terms": terms, "expires": "2099-01-31"}
        for t, o, terms in offers]}).encode()


def pick(title, offer, products, terms="", items=("eggs 12ct", "milk 1 gal"), skip=()):
    found, _ = coupons.parse("x.json", bot_list((title, offer, terms)))
    return [(c["item"], c["check"]) for c in autocoupon.choose(found, list(items), products, set(skip))]


@pytest.mark.parametrize("title,offer,products,terms,expected", [
    ("Lucerne Large Eggs", "$1.00 OFF", {"eggs 12ct": "Lucerne Large Eggs 12 ct"}, "", [("eggs 12ct", "")]),
    ("Lucerne Large Eggs", "$1.00 OFF", {"eggs 12ct": None}, "", [("eggs 12ct", "check brand")]),
    ("Lucerne Large Eggs", "$1.00 OFF", {"eggs 12ct": "Kroger Large Eggs 12 ct"}, "", []),  # another brand
    ("Lucerne Large Eggs 18 ct", "$1.00 OFF", {"eggs 12ct": None}, "", []),                 # another size
    ("Lucerne Large Eggs 12-18 ct", "$1.00 OFF", {"eggs 12ct": None}, "", [("eggs 12ct", "check brand")]),
    ("Lucerne Chocolate Milk", "$1.00 OFF", {"milk 1 gal": None}, "", []),                  # another product
    ("Lucerne Large Eggs", "$1.00 OFF", {"eggs 12ct": None}, "Must buy 2", []),             # extra terms
    ("Lucerne Large Eggs", "$5 off $25", {"eggs 12ct": None}, "", []),
    ("Lucerne Large Eggs", "$1.00 OFF", {"milk 1 gal": None}, "", []),                      # not priced here
    ("Protein Milk 19.7-oz. Limit 1.", "$1.00 OFF", {"milk 1 gal": None}, "", []),
    ("Lucerne Eggs 12-ct. Limit 2.", "$1.00 OFF", {"eggs 12ct": None}, "", [("eggs 12ct", "check brand")]),
    ("Lucerne Eggs", "$1.00 OFF when you buy any ONE (1)", {"eggs 12ct": None}, "", [("eggs 12ct", "check brand")]),
    ("Lucerne Eggs PICKUP OR DELIVERY ONLY", "20% off", {"eggs 12ct": None}, "", []),
    ("Lucerne Eggs", "20% off", {"eggs 12ct": None}, "for Boost Members", []),
])
def test_choose(title, offer, products, terms, expected):
    assert pick(title, offer, products, terms) == expected


@pytest.mark.parametrize("item,text", [
    ("butter 16oz", "It's Not Butter!"), ("bread 20oz", "King Bread Flour"), ("cheese 16oz", "Mac & Cheese"),
    ("cheese 16oz", "Cheese Bakes"), ("chips", "Shrimp Chips")])
def test_look_alike_products_are_not_chosen(item, text):
    assert pick(text, "$1.00 OFF", {item: None}, items=[item]) == []


def test_turned_off_and_expired_coupons_are_not_chosen():
    found, _ = coupons.parse("x.json", bot_list(("Lucerne Eggs", "$1.00 OFF", "")))
    assert pick("Lucerne Eggs", "$1.00 OFF", {"eggs 12ct": None}, skip=[autocoupon.key(found[0])]) == []
    found[0]["expires"] = "2020-01-01"
    assert autocoupon.choose(found, ["eggs 12ct"], {"eggs 12ct": None}, set()) == []


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(db, "on_write", [])
    monkeypatch.setattr("grocery.ui.ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr("grocery.ui.road_matrix", lambda pts: ([[0.0] * len(pts) for _ in pts],) * 2 + (True,))
    monkeypatch.setattr("grocery.ui.road_path", lambda pts: None)
    for k in ("GROCERY_DATA_REPO", "GROCERY_DATA_TOKEN", "APP_PASSWORD", "EIA_API_KEY", "KROGER_CLIENT_ID",
              "KROGER_CLIENT_SECRET"):
        monkeypatch.setenv(k, "")
    db.init_db()
    db.set_setting("setup_complete", True)
    db.set_setting("mpg_override", 30.0)
    db.set_setting("home", {"address": "x", "street": "", "lat": 47.7, "lon": -122.2, "display_name": "x"})
    db.add_store(name="Safeway", chain="Safeway", lat=47.71, lon=-122.2)
    db.save_shopping_list([{"item": "eggs 12ct", "qty": 1}])
    sid = db.list_stores()[0]["id"]
    db.upsert_price(sid, "eggs 12ct", 4)
    current = {}

    def fetch(path):
        if isinstance(current["data"], Exception):
            raise current["data"]
        return current["data"] if path == "coupons/safeway.json" else None
    monkeypatch.setattr(cloud, "enabled", lambda: True)
    monkeypatch.setattr(cloud, "start", lambda: None)
    monkeypatch.setattr(cloud, "refresh", lambda: None)
    monkeypatch.setattr(cloud, "fetch", fetch)
    at = AppTest.from_file(APP, default_timeout=30)
    at.secrets["UNUSED"] = "x"

    def plan(data=None):
        if data is not None:
            current["data"] = data
        at.run()
        next(b for b in at.button if b.label == "Find the cheapest plan").click().run()
        assert not at.exception
        return {m.label: m.value for m in at.metric}["Coupons"]
    import streamlit as st
    st.cache_data.clear()
    plan.at, plan.sid = at, sid
    return plan


EGGS = ("Lucerne Large Eggs", "$1.00 OFF", "")


def test_every_plan_reads_the_latest_list(app):
    assert app(bot_list(EGGS)) == "-$1.00"
    assert any("Coupons used from your bot (1)" in m.value for m in app.at.markdown)
    assert app(bot_list(("Lucerne Large Eggs", "$1.50 OFF", ""))) == "-$1.50"  # new coupon, nothing to import
    assert app(bot_list(("Dog Food", "$3.00 OFF", ""))) == "-$0.00"            # used, so it's gone
    assert db.list_coupons() == []


def test_best_of_several_is_used_and_they_do_not_add_up(app):
    assert app(bot_list(EGGS, ("Eggland Eggs", "$0.75 OFF", ""))) == "-$1.00"


def test_hand_added_bot_coupon_stops_counting_once_used(app):
    found, _ = coupons.parse("x.json", bot_list(EGGS))
    db.add_coupons([app.sid], [{**found[0], "item": "eggs 12ct", "source": "bot"}])
    assert app(bot_list(EGGS)) == "-$1.00"
    assert app(bot_list(("Dog Food", "$3.00 OFF", ""))) == "-$0.00"


@pytest.mark.parametrize("data,note", [
    (bot_list(EGGS, days_old=10), "out of date"), (requests.ConnectionError("x"), "Couldn't read"), (b"{bad", "Couldn't read")])
def test_old_or_unreadable_list_is_not_used(app, data, note):
    assert app(data) == "-$0.00"
    assert any(note in w.value for w in app.at.warning)


def test_can_be_turned_off(app):
    db.set_setting("auto_coupons", False)
    assert app(bot_list(EGGS)) == "-$0.00"


def test_coupon_turned_off_stays_off_until_turned_on_again(app):
    found, _ = coupons.parse("x.json", bot_list(EGGS))
    db.set_setting("skip_coupons", [autocoupon.key(found[0])])
    assert app(bot_list(EGGS)) == "-$0.00"
    next(b for b in app.at.button if b.label == "Use the 1 you turned off again").click().run()
    assert not app.at.exception
    assert app() == "-$1.00"
