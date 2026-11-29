import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests
from streamlit.testing.v1 import AppTest

from grocery import cloud, coupons, db

APP = str(Path(__file__).resolve().parent.parent / "app.py")


def bot_list(days_old=0, offers=(("Lucerne Large Eggs", "$1.00 OFF"), ("Dog Food", "$3.00 OFF"))):
    when = datetime.now(timezone.utc) - timedelta(days=days_old)
    return json.dumps({"store": "Safeway", "exported_at": when.isoformat(timespec="seconds"), "coupons": [
        {"title": t, "offer": o, "description": "", "expires": "1893455999000"} for t, o in offers]}).encode()


@pytest.fixture
def app(monkeypatch, tmp_path):
    """start(data) runs the app with the bot's list = data. GitHub is never contacted."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(db, "on_write", [])
    monkeypatch.setattr("grocery.ui.ENV_PATH", tmp_path / ".env")
    for k in ("GROCERY_DATA_REPO", "GROCERY_DATA_TOKEN", "APP_PASSWORD", "EIA_API_KEY"):
        monkeypatch.setenv(k, "")
    db.init_db()
    db.set_setting("setup_complete", True)
    for n in (1, 2):
        db.add_store(name=f"Safeway {n}", chain="Safeway", lat=47.7 + n / 100, lon=-122.2)
    db.add_store(name="QFC", chain="QFC", lat=47.8, lon=-122.2)
    db.add_store(name="Fred Meyer", chain="Fred Meyer", lat=47.81, lon=-122.2)
    db.save_shopping_list([{"item": "eggs 12ct", "qty": 1}])
    ids = {s["name"]: s["id"] for s in db.list_stores()}

    def start(data, store="Safeway 1"):
        def fetch(path):
            start.paths.append(path)
            if isinstance(data, Exception):
                raise data
            return data
        monkeypatch.setattr(cloud, "enabled", lambda: True)
        monkeypatch.setattr(cloud, "start", lambda: None)
        monkeypatch.setattr(cloud, "refresh", lambda: None)
        monkeypatch.setattr(cloud, "fetch", fetch)
        import streamlit as st
        st.cache_data.clear()
        at = AppTest.from_file(APP, default_timeout=30)
        at.secrets["UNUSED"] = "x"
        at.run()
        at.selectbox(key="coupon_store").set_value(ids[store]).run()
        assert not at.exception
        return at
    start.ids, start.paths = ids, []
    return start


def texts(at):
    return " | ".join(e.value for kind in (at.markdown, at.caption, at.warning, at.subheader) for e in kind)


def test_bot_list_is_matched_to_shopping_list(app):
    t = texts(app(bot_list()))
    assert "Clipped by your bot" in t and "Updated today." in t
    assert "**1** of 2 current coupons match" in t


def test_already_added_coupons_are_not_offered_again(app):
    found, _ = coupons.parse("x.json", bot_list())
    db.add_coupons([app.ids["Safeway 1"]], [{**found[0], "item": "eggs 12ct", "source": "bot"}])
    t = texts(app(bot_list()))
    assert "1 already added." in t and "no longer on your account" not in t


def test_used_coupons_can_be_removed_from_every_safeway_but_not_manual_ones(app):
    found, _ = coupons.parse("x.json", bot_list())
    both = [app.ids["Safeway 1"], app.ids["Safeway 2"]]
    db.add_coupons(both, [{**found[0], "item": "eggs 12ct", "source": "bot"}])
    db.add_coupons(both, [{"item": "eggs 12ct", "amount": 2, "description": "typed in"}])
    at = app(bot_list(offers=[("Dog Food", "$3.00 OFF")]))
    assert "no longer on your account" in texts(at)
    next(b for b in at.button if b.label == "Remove them").click().run()
    assert not at.exception
    assert [(c["description"], c["source"]) for c in db.list_coupons()] == [("typed in", None)] * 2


def test_old_list_warns_and_never_offers_removal(app):
    found, _ = coupons.parse("x.json", bot_list())
    db.add_coupons([app.ids["Safeway 1"]], [{**found[0], "item": "eggs 12ct", "source": "bot"}])
    t = texts(app(bot_list(days_old=10, offers=[("Dog Food", "$3.00 OFF")])))
    assert "10 days old" in t and "no longer on your account" not in t


@pytest.mark.parametrize("data,expected", [
    (None, "hasn't sent a coupon list yet"), (b"{broken", "Couldn't read"),
    (requests.ConnectionError("x"), "Couldn't read")])
def test_missing_or_broken_list_is_explained(app, data, expected):
    assert expected in texts(app(data))


def test_chains_without_a_bot_show_no_list(app):
    assert "Clipped by your bot" not in texts(app(bot_list(), store="Fred Meyer"))
    assert not app.paths


@pytest.mark.parametrize("store,path", [("Safeway 2", "coupons/safeway.json"), ("QFC", "coupons/qfc.json")])
def test_each_chain_reads_only_its_own_list(app, store, path):
    assert "Clipped by your bot" in texts(app(bot_list(), store=store))
    assert set(app.paths) == {path}


@pytest.mark.parametrize("text,amount,percent,conditional", [
    ("Save $1.00 on Lucky Farms Eggs", 1.0, False, False), ("Save 20% on Lucky Farms Eggs", 20.0, True, False),
    ("Save $2.00 on TWO (2) Lucky Farms Eggs", 2.0, False, True),
    ("Save $5 when you buy 3 Lucky Farms Eggs", 5.0, False, True), ("Save 50¢ on Lucky Farms Eggs", 0.5, False, False)])
def test_qfc_coupon_wording(text, amount, percent, conditional):
    data = json.dumps({"coupons": [{"title": "Lucky Farms", "offer": "", "description": text, "terms": "",
                                    "expires": "2027-01-31T23:59:59Z"}]}).encode()
    (c,), skipped = coupons.parse("qfc.json", data)
    assert (c["amount"], c["percent"], c["conditional"], skipped) == (amount, percent, conditional, 0)
    assert coupons.match_item(c["description"], ["eggs 12ct"]) == "eggs 12ct"


@pytest.mark.parametrize("text", ["$2.99 each with coupon", "Earn 4X Fuel Points on Gift Cards"])
def test_qfc_deals_that_are_not_a_discount_are_skipped(text):
    data = json.dumps({"coupons": [{"title": "", "offer": "", "description": text, "terms": "", "expires": ""}]}).encode()
    assert coupons.parse("qfc.json", data) == ([], 1)


def test_bot_coupons_survive_a_manual_save(app):
    sid = app.ids["Safeway 1"]
    db.add_coupons([sid], [{"item": "eggs 12ct", "amount": 1, "description": "x", "source": "bot"}])
    at = app(bot_list())
    next(b for b in at.button if b.label == "Save coupons").click().run()
    assert not at.exception
    assert [c["source"] for c in db.list_coupons()] == ["bot"]
