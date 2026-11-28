from pathlib import Path

import pytest
import requests
from streamlit.testing.v1 import AppTest

from grocery import db, gas

APP = str(Path(__file__).resolve().parent.parent / "app.py")


@pytest.fixture
def app(monkeypatch, tmp_path):
    """The app on a throwaway database, with no real keys, sync or password."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr("grocery.ui.ENV_PATH", tmp_path / ".env")
    for k in ("GROCERY_DATA_REPO", "GROCERY_DATA_TOKEN", "APP_PASSWORD"):
        monkeypatch.setenv(k, "")
    monkeypatch.setenv("EIA_API_KEY", "SECRETKEY")
    monkeypatch.setattr(gas, "latest_price", lambda key, fuel: gas.GasPrice(4.812, "2026-11-23", "Seattle"))
    db.init_db()
    db.set_setting("mpg_override", 30.0)

    def start(**settings):
        for k, v in settings.items():
            db.set_setting(k, v)
        at = AppTest.from_file(APP, default_timeout=30)
        at.secrets["UNUSED"] = "x"  # keeps a real secrets.toml from being read
        return at.run()
    return start


def test_wizard_fetch_fills_box_and_next_keeps_it(app):
    at = app(setup_step=3)
    at.number_input(key="wiz_gas").set_value(3.0).run()  # typed something first
    at.button(key="wiz_eia").click().run()
    assert at.number_input(key="wiz_gas").value == 4.81
    at.button(key="wiz_next").click().run()
    assert not at.exception
    assert db.get_setting("gas_price") == 4.81
    assert db.get_setting("gas_price_note").startswith("EIA Seattle")


def test_car_tab_fetch_fills_box(app):
    at = app(setup_complete=True)
    at.number_input(key="tab_gas").set_value(3.0)
    at.button(key="tab_eia").click().run()
    assert not at.exception
    assert at.number_input(key="tab_gas").value == 4.81
    next(b for b in at.button if b.label == "Save").click().run()
    assert db.get_setting("gas_price") == 4.81
    assert db.get_setting("gas_price_note").startswith("EIA Seattle")


def test_typed_price_still_saves(app):
    at = app(setup_complete=True)
    at.number_input(key="tab_gas").set_value(3.25)
    next(b for b in at.button if b.label == "Save").click().run()
    assert db.get_setting("gas_price") == 3.25
    assert db.get_setting("gas_price_note") == "entered by hand"


def test_error_hides_key_and_keeps_price(app, monkeypatch):
    def fail(key, fuel):
        raise requests.HTTPError(f"403 for url: https://api.eia.gov/?api_key={key}")
    monkeypatch.setattr(gas, "latest_price", fail)
    at = app(setup_step=3, gas_price=4.5)
    at.button(key="wiz_eia").click().run()
    assert "EIA request failed" in at.error[0].value and "SECRETKEY" not in at.error[0].value
    assert at.number_input(key="wiz_gas").value == 4.5
