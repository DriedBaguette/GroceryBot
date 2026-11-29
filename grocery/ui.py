"""Streamlit helpers shared by the main app and the setup wizard."""
from __future__ import annotations

import hmac
import os
import re
import time
from pathlib import Path

import pandas as pd
import requests
import streamlit as st
from dotenv import load_dotenv

from . import cloud, db, gas, geo, vehicle
from .kroger import KrogerClient

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"

DEFAULTS = {
    "auto_coupons": True,
    "setup_complete": False,
    "setup_step": 0,
    "home": None,              # {"address", "lat", "lon", "display_name"}
    "zip": "98028",            # Kenmore
    "vehicle": None,           # dict from vehicle.details()
    "mpg_override": 0.0,
    "gas_price": 4.50,
    "gas_price_note": "entered by hand",
    "electric_rate": 0.13,
    "extra_cost_per_mile": 0.0,
    "time_value_per_hour": 0.0,
    "minutes_per_stop": 10.0,
    "max_stores": 3,
}


def setting(key):
    return db.get_setting(key, DEFAULTS.get(key))


# ---------- .env / Streamlit secrets (API keys) ----------
def load_env() -> None:
    load_dotenv(ENV_PATH, override=True)
    # Hosted: keys live in Streamlit secrets (app settings → Secrets). Expose them like .env values.
    try:
        for k, v in st.secrets.items():
            if isinstance(v, (str, int, float)) and not os.getenv(k):
                os.environ[k] = str(v)
    except Exception:  # no secrets file: running locally with .env only
        pass


def on_streamlit_cloud() -> bool:
    return str(ROOT).replace("\\", "/").startswith("/mount/src/")


def where_saved() -> str:
    return "in your private GitHub data repo" if cloud.enabled() else "on this computer only"


def require_password() -> None:
    """If APP_PASSWORD is set, show a login box until it's entered. Stops the page otherwise."""
    pw = os.getenv("APP_PASSWORD", "")
    if not pw or st.session_state.get("authed"):
        return
    st.title("🛒 Grocery Run Optimizer")
    with st.form("login"):
        entered = st.text_input("Password", type="password")
        if st.form_submit_button("Unlock", type="primary"):
            if hmac.compare_digest(entered.encode(), pw.encode()):
                st.session_state.authed = True
                st.rerun()
            st.error("Wrong password.")
    st.stop()


def start_storage() -> None:
    """Load saved data from GitHub (if set up) and stop with a clear message if that failed."""
    cloud.start()
    s = cloud.status()
    if s["blocked"]:
        st.error(s["blocked"] + "\n\nSaving is switched off so nothing gets overwritten. Fix the "
                 "`GROCERY_DATA_*` secrets, then reboot the app (⋮ → Reboot app on share.streamlit.io).")
        st.stop()
    if s["enabled"] and not st.session_state.get("_synced"):
        cloud.refresh()
        st.session_state._synced = True
    db.init_db()


def sync_status() -> None:
    s = cloud.status()
    if not s["enabled"]:
        return
    if s["error"]:
        st.warning(f"☁️ {s['error']}")
    elif s["pending"]:
        st.caption("☁️ Saving to GitHub…")
    elif s["last_sync"]:
        mins = int((time.time() - s["last_sync"]) // 60)
        st.caption(f"☁️ Synced with GitHub {'just now' if mins < 1 else f'{mins} min ago'}")


def save_env(values: dict[str, str]) -> None:
    """Write keys into .env (kept on this PC, git-ignored) and apply them now."""
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    remaining = {k: (v or "").strip() for k, v in values.items()}
    out = []
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if key in remaining:
            out.append(f"{key}={remaining.pop(key)}")
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in remaining.items()]
    ENV_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")
    for k, v in values.items():
        v = (v or "").strip()
        if v:
            os.environ[k] = v
        else:
            os.environ.pop(k, None)
    st.session_state.pop("kroger", None)


def kroger_client() -> KrogerClient | None:
    cid, secret = os.getenv("KROGER_CLIENT_ID"), os.getenv("KROGER_CLIENT_SECRET")
    if not cid or not secret:
        return None
    if "kroger" not in st.session_state:
        st.session_state.kroger = KrogerClient(cid, secret)
    return st.session_state.kroger


# ---------- phone / small-screen support ----------
_MOBILE_CSS = """
<style>
@media (max-width: 640px) {
  [data-testid="stMainBlockContainer"] { padding: 2.5rem 0.75rem 3rem; }
  h1 { font-size: 1.6rem !important; }
  h2, h3 { font-size: 1.2rem !important; }
  [data-testid="stMetricValue"] { font-size: 1.3rem; }
  [data-testid="stMetricLabel"] p { font-size: 0.8rem; }
  /* Bigger tap targets */
  button[kind] { min-height: 2.75rem; }
}
</style>
"""


def mobile_css() -> None:
    """Tighter spacing and smaller headings on phone-sized screens."""
    st.html(_MOBILE_CSS)


def lan_url() -> str | None:
    """The address other devices on your Wi-Fi can open, e.g. http://192.168.1.20:8501."""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # no packet is sent; this just picks the outgoing interface
            ip = s.getsockname()[0]
    except OSError:
        return None
    if ip.startswith("127."):
        return None
    return f"http://{ip}:{st.get_option('server.port')}"


def phone_access() -> None:
    """Sidebar box with the URL and a QR code for opening the app on a phone."""
    url = lan_url()
    st.markdown("**📱 Open on your phone**")
    if not url:
        st.caption("Connect this PC to Wi-Fi or Ethernet to use the app from your phone.")
        return
    try:
        import io

        import segno
        png = io.BytesIO()
        segno.make(url).save(png, kind="png", scale=6, border=2)
        st.image(png.getvalue(), width=180)
    except ImportError:
        pass
    st.code(url, language=None)
    st.caption("Scan with your phone's camera while it's on the same Wi-Fi as this PC. "
               "This PC has to stay on with the app running.")


# ---------- small helpers ----------
def store_label(s: dict) -> str:
    return f"{s['name']} #{s['id']}"


def cost_per_mile() -> tuple[float | None, str]:
    veh = setting("vehicle")
    extra = float(setting("extra_cost_per_mile") or 0)
    if veh and veh.get("fuel") == "electric":
        kwh, rate = veh.get("kwh_per_100mi"), float(setting("electric_rate"))
        if not kwh:
            return None, "No kWh/100mi for this EV."
        return kwh / 100 * rate + extra, f"{kwh:.0f} kWh/100mi × ${rate:.3f}/kWh"
    mpg = float(setting("mpg_override") or 0) or (veh or {}).get("errand_mpg")
    price = float(setting("gas_price") or 0)
    if not mpg:
        return None, "Pick your car (or enter your MPG) on the Car & gas tab."
    if not price:
        return None, "Enter a gas price on the Car & gas tab."
    return price / mpg + extra, f"${price:.2f}/gal ÷ {mpg:.1f} mpg"


_QTY = re.compile(r"^(.*?)\s*[x×]\s*(\d+(?:\.\d+)?)$", re.IGNORECASE)


def parse_list_text(text: str) -> list[dict]:
    """'milk 1 gal x2' -> {'item': 'milk 1 gal', 'qty': 2}. One item per line."""
    rows = []
    for line in text.splitlines():
        line = line.strip(" -•\t")
        if not line:
            continue
        m = _QTY.match(line)
        if m and m.group(1).strip():
            rows.append({"item": m.group(1).strip(), "qty": float(m.group(2))})
        else:
            rows.append({"item": line, "qty": 1.0})
    return rows


def list_to_text(rows: list[dict]) -> str:
    return "\n".join(r["item"] + (f" x{r['qty']:g}" if r["qty"] != 1 else "") for r in rows)


def save_home(address: str, zip_code: str) -> str | None:
    """Geocode and save home from a street address and/or ZIP. Returns an error message, or None."""
    address, zip_code = (address or "").strip(), (zip_code or "").strip()
    try:
        if address:
            g = geo.geocode(f"{address}, {zip_code}" if zip_code and zip_code not in address else address)
            g = g or geo.geocode(address)
        else:
            g = geo.geocode_zip(zip_code) if zip_code else None
    except requests.RequestException as e:
        return f"Address lookup failed: {e}"
    if not g:
        return "Couldn't find that address. Check the ZIP, or add the city and state." if address \
            else "Couldn't find that ZIP code."
    db.set_setting("home", {"address": address or f"ZIP {zip_code}", "street": address, "lat": g["lat"],
                            "lon": g["lon"], "display_name": g["display_name"]})
    db.set_setting("zip", zip_code)
    return None


def search_center(zip_code: str) -> tuple[float, float] | None:
    """Where to search for stores: home if the ZIP matches it, otherwise the ZIP's center."""
    home = setting("home")
    zip_code = (zip_code or "").strip()
    if home and (not zip_code or zip_code == setting("zip")):
        return home["lat"], home["lon"]
    g = geo.geocode_zip(zip_code) if zip_code else None
    return (g["lat"], g["lon"]) if g else None


def save_grid_edits(edits: dict, saved: dict, items: list[str], cols: dict[str, int]) -> int:
    """Save what was just typed in the price grid. edits: {row: {store label: price}}; saved: edits saved earlier."""
    n = 0
    for row, cells in edits.items():
        for label, value in cells.items():
            spot = (int(row), label)
            if label not in cols or (spot in saved and saved[spot] == value):
                continue
            saved[spot] = value
            if value is None:
                db.delete_price(cols[label], items[int(row)])
                # Not looked up again by itself, or a wrong match would come straight back.
                tried = db.get_setting("auto_tried", {}) or {}
                db.set_setting("auto_tried", {**tried, f"{cols[label]}|{items[int(row)]}": "9999-12-31T00:00:00"})
            else:
                db.upsert_price(cols[label], items[int(row)], float(value))
            n += 1
    return n


# ---------- cached API calls ----------
@st.cache_data(ttl=86400, show_spinner=False)
def fe_years():
    return vehicle.years()


@st.cache_data(ttl=86400, show_spinner=False)
def fe_makes(year):
    return vehicle.makes(year)


@st.cache_data(ttl=86400, show_spinner=False)
def fe_models(year, make):
    return vehicle.models(year, make)


@st.cache_data(ttl=86400, show_spinner=False)
def fe_options(year, make, model):
    return vehicle.options(year, make, model)


@st.cache_data(ttl=3600, show_spinner=False)
def road_matrix(points: tuple):
    return geo.driving_matrix(list(points))


@st.cache_data(ttl=3600, show_spinner=False)
def road_path(points: tuple):
    return geo.route_path(list(points))


# ---------- reusable widgets ----------
def show_vehicle(veh: dict | None) -> None:
    if not veh:
        return
    st.success(f"**{veh['label']}**")
    if veh["fuel"] == "electric":
        st.write(f"Electric · {veh.get('kwh_per_100mi') or '?'} kWh/100mi")
    else:
        st.write(f"EPA: {veh['city_mpg']:.0f} city / {veh['hwy_mpg']:.0f} hwy / {veh['comb_mpg']:.0f} combined · "
                 f"errand estimate **{veh['errand_mpg']} mpg** (70% city) · fuel: {veh['fuel']}")


def car_picker(prefix: str) -> None:
    """Year/make/model or VIN lookup. Saves the chosen car and reruns."""
    mode = st.radio("Look up by", ["Year / make / model", "VIN"], horizontal=True, key=f"{prefix}_mode")
    try:
        if mode == "VIN":
            vin = st.text_input("VIN (17 characters, on your registration or driver-side dash)", key=f"{prefix}_vin")
            if st.button("Decode VIN", key=f"{prefix}_decode") and vin:
                dec = vehicle.decode_vin(vin)
                st.session_state[f"{prefix}_dec"] = dec
                st.session_state[f"{prefix}_opts"] = vehicle.match_vin_options(dec)
            dec = st.session_state.get(f"{prefix}_dec")
            opts = st.session_state.get(f"{prefix}_opts")
            if dec:
                st.caption(f"VIN says: {dec['year']} {dec['make']} {dec['model']} {dec['trim']}")
                if not opts:
                    st.warning("No EPA match found. Try Year / make / model instead.")
                else:
                    pick = st.selectbox("Closest EPA match", opts, format_func=lambda o: o["text"], key=f"{prefix}_pick")
                    if st.button("Use this car", type="primary", key=f"{prefix}_use_vin"):
                        db.set_setting("vehicle", vehicle.details(pick["value"]))
                        st.rerun()
        else:
            c = st.columns(4)
            pick = dict(index=None, placeholder="Choose…")
            year = c[0].selectbox("Year", fe_years(), key=f"{prefix}_year", **pick)
            make = c[1].selectbox("Make", fe_makes(year) if year else [], key=f"{prefix}_make", **pick)
            model = c[2].selectbox("Model", fe_models(year, make) if make else [], key=f"{prefix}_model", **pick)
            opts = fe_options(year, make, model) if model else []
            opt = c[3].selectbox("Engine / trim", opts, format_func=lambda o: o["text"], key=f"{prefix}_opt", **pick)
            if opt and st.button("Use this car", type="primary", key=f"{prefix}_use"):
                db.set_setting("vehicle", vehicle.details(opt["value"]))
                st.rerun()
    except (requests.RequestException, ValueError) as e:
        st.error(f"Car lookup failed: {e}")


def gas_price_box(label: str, prefix: str) -> float:
    """Gas price input that gas_fetch_button(…, prefix) can fill in."""
    key = f"{prefix}_gas"
    st.session_state.setdefault(key, float(setting("gas_price")))
    return st.number_input(label, min_value=0.0, step=0.05, key=key)


def _fetch_gas(api_key: str, fuel: str, prefix: str) -> None:
    # Runs as a button callback: a box's value can only be set before the box is drawn.
    try:
        gp = gas.latest_price(api_key, fuel)
    except (requests.RequestException, ValueError) as e:
        # Request errors include the URL, which contains the key.
        st.session_state[f"{prefix}_gas_error"] = f"EIA request failed: {e}".replace(api_key, "(key hidden)")
        return
    if not gp:
        st.session_state[f"{prefix}_gas_error"] = "EIA returned no price."
        return
    price = round(gp.price, 2)  # what the box shows
    db.set_setting("gas_price", price)
    db.set_setting("gas_price_note", f"EIA {gp.area} average, week of {gp.week}")
    st.session_state[f"{prefix}_gas"] = price
    st.session_state.pop("plan_result", None)


def gas_fetch_button(fuel: str, prefix: str) -> None:
    """Fetch this week's EIA price for the car's fuel, if a key is set."""
    if fuel == "electric":
        return
    key = os.getenv("EIA_API_KEY")
    if not key:
        st.caption("Tip: add an EIA_API_KEY (setup step 2) to fetch the weekly Seattle price automatically.")
    else:
        st.button(f"Fetch this week's Seattle {fuel} price", key=f"{prefix}_eia",
                  on_click=_fetch_gas, args=(key, fuel, prefix))
        error = st.session_state.pop(f"{prefix}_gas_error", None)
        if error:
            st.error(error)
    st.caption(f"Current: ${float(setting('gas_price')):.2f}/gal ({setting('gas_price_note')})")


def pick_and_add(state_key: str, show_cols: list[str]) -> None:
    """Show search results with checkboxes and add the ticked stores."""
    results = st.session_state.get(state_key)
    if results is None:
        return
    if not results:
        st.caption("No stores found.")
        return
    df = pd.DataFrame(results)
    df.insert(0, "add", False)
    edited = st.data_editor(df[["add"] + show_cols], hide_index=True, key=f"{state_key}_editor",
                            disabled=show_cols, column_config={"add": st.column_config.CheckboxColumn("Add")})
    if st.button("Add selected", key=f"{state_key}_add", type="primary"):
        for i in edited.index[edited["add"]]:
            db.add_store(**results[i])
        st.session_state.pop(state_key)
        st.rerun()
