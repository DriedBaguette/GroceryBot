from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from grocery import db

APP = str(Path(__file__).resolve().parent.parent / "app.py")


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr("grocery.ui.ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr("grocery.ui.road_matrix", lambda pts: ([[0.0] * len(pts) for _ in pts],) * 2 + (True,))
    monkeypatch.setattr("grocery.ui.road_path", lambda pts: None)
    for k in ("GROCERY_DATA_REPO", "GROCERY_DATA_TOKEN", "APP_PASSWORD", "EIA_API_KEY"):
        monkeypatch.setenv(k, "")
    db.init_db()
    db.set_setting("setup_complete", True)
    db.set_setting("mpg_override", 30.0)
    db.set_setting("home", {"address": "x", "street": "", "lat": 47.7, "lon": -122.2, "display_name": "x"})
    for n in (1, 2):
        db.add_store(name=f"Safeway {n}", chain="Safeway", lat=47.7 + n / 100, lon=-122.2)
    db.add_store(name="QFC", chain="QFC", lat=47.8, lon=-122.2)
    at = AppTest.from_file(APP, default_timeout=30)
    at.secrets["UNUSED"] = "x"
    return at.run()


def test_discount_form_saves_for_whole_chain_and_shows_in_plan(app):
    at = app
    at.selectbox(key="discount_chain").set_value("safeway").run()
    at.number_input(key="disc_pct_safeway").set_value(10.0)
    at.text_input(key="disc_brand_safeway").set_value("Signature Select")
    at.number_input(key="disc_brand_pct_safeway").set_value(15.0)
    next(b for b in at.button if b.label == "Save discounts").click().run()
    assert not at.exception
    got = {s["name"]: (s["discount_pct"], s["brand_discount_pct"], s["brand_name"]) for s in db.list_stores()}
    assert got["Safeway 1"] == got["Safeway 2"] == (10, 15, "Signature Select")
    assert got["QFC"] == (0, 0, None)

    sid = next(s["id"] for s in db.list_stores() if s["name"] == "Safeway 1")
    db.save_shopping_list([{"item": "milk", "qty": 1}, {"item": "chips", "qty": 1}])
    db.upsert_price(sid, "milk", 4)
    db.upsert_price(sid, "chips", 5)
    db.set_discount_types(sid, {"chips": "brand"})
    db.add_coupons([sid], [{"item": "chips", "amount": 1}])
    at.run()
    next(b for b in at.button if b.label == "Find the cheapest plan").click().run()
    assert not at.exception
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Discounts"] == "-$1.00" and metrics["Coupons"] == "-$1.00"
    assert any(h.value == "Best plan: $7.00" for h in at.subheader)
