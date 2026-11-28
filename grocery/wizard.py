"""Step-by-step first-run setup. Each step must be filled in before Next unlocks."""
from __future__ import annotations

import os
import re
from typing import Callable

import requests
import streamlit as st

from . import cloud, db, geo
from .kroger import KrogerClient, KrogerError
from .ui import (car_picker, cost_per_mile, gas_fetch_button, kroger_client, list_to_text, parse_list_text,
                 pick_and_add, save_env, save_home, search_center, setting, show_vehicle, where_saved)

StepResult = tuple[str | None, Callable[[], str | None] | None]  # (why Next is locked, action run on Next)

STEPS = ["Welcome", "API keys", "Home", "Car & gas", "Stores", "Preferences", "Shopping list", "Done"]


def _go(step: int) -> None:
    st.session_state.wizard_step = step
    db.set_setting("setup_step", step)
    st.rerun()


def render_wizard() -> None:
    if "wizard_step" not in st.session_state:
        st.session_state.wizard_step = min(int(setting("setup_step") or 0), len(STEPS) - 1)
    step = st.session_state.wizard_step

    st.title("🛒 Grocery Run Optimizer — setup")
    st.progress(step / (len(STEPS) - 1), text=f"Step {step + 1} of {len(STEPS)}: **{STEPS[step]}**")
    st.caption("  ›  ".join(f"**{n}**" if i == step else (f"✓ {n}" if i < step else n) for i, n in enumerate(STEPS)))
    st.divider()

    locked, on_next = RENDERERS[step]()

    st.divider()
    err = None
    with st.container(horizontal=True):  # stays side by side on a phone, unlike st.columns
        if step > 0 and st.button("← Back", key="wiz_back"):
            _go(step - 1)
        if step < len(STEPS) - 1 and st.button("Next →", type="primary", disabled=bool(locked), key="wiz_next"):
            err = on_next() if on_next else None
            if not err:
                _go(step + 1)
    if err:
        st.error(err)
    if locked and step < len(STEPS) - 1:
        st.caption(f"🔒 To continue: {locked}")


# ---------------------------------------------------------------- steps
def step_welcome() -> StepResult:
    st.subheader("Welcome!")
    st.write(
        "This app works out the cheapest way to buy your groceries — which stores to go to, in what order, "
        "or whether delivery is cheaper — counting item prices, coupons, gas and delivery fees."
    )
    st.markdown(
        "Setup takes about 5 minutes. You'll fill in:\n"
        "1. **API keys** *(optional)* — for automatic QFC / Fred Meyer prices and gas prices\n"
        "2. **Home** — where your trips start and end\n"
        "3. **Car & gas** — so fuel cost per mile is right\n"
        "4. **Stores** — which ones you're willing to shop at\n"
        "5. **Preferences** — how many stops you'll make, what your time is worth\n"
        "6. **Shopping list** — your usual items\n\n"
        f"Everything is saved {where_saved()}. You can come back and change any of it later."
    )
    return None, None


def step_keys() -> StepResult:
    st.subheader("API keys (optional)")
    if cloud.enabled():
        return _keys_from_secrets()
    st.write("You can skip this and enter prices by hand. Keys are saved in the `.env` file on this PC, "
             "which is never uploaded to GitHub.")
    with st.expander("How to get a Kroger key (QFC + Fred Meyer prices) — free", expanded=False):
        st.markdown(
            "1. Go to **developer.kroger.com** and create an account.\n"
            "2. Create an **application** (any name, environment *Production*).\n"
            "3. Tick the **Products** API (scope `product.compact`).\n"
            "4. Copy the **Client ID** and **Client Secret** below."
        )
    kid = st.text_input("Kroger Client ID", value=os.getenv("KROGER_CLIENT_ID", ""), key="wiz_kid")
    ksec = st.text_input("Kroger Client Secret", value=os.getenv("KROGER_CLIENT_SECRET", ""), type="password",
                         key="wiz_ksec")
    if kid and ksec and st.button("Test Kroger keys", key="wiz_ktest"):
        try:
            KrogerClient(kid.strip(), ksec.strip())._get_token()
            st.success("Kroger keys work.")
        except (KrogerError, requests.RequestException) as e:
            st.error(str(e))

    with st.expander("How to get an EIA key (weekly Seattle gas price) — free", expanded=False):
        st.markdown("Register at **eia.gov/opendata/register.php**; the key is emailed to you.")
    eia = st.text_input("EIA API key", value=os.getenv("EIA_API_KEY", ""), type="password", key="wiz_eia")

    locked = "enter both the Kroger Client ID and Secret, or leave both blank." if bool(kid) != bool(ksec) else None

    def save():
        save_env({"KROGER_CLIENT_ID": kid, "KROGER_CLIENT_SECRET": ksec, "EIA_API_KEY": eia})
    return locked, save


def _keys_from_secrets() -> StepResult:
    """Hosted copy: files don't survive restarts, so keys come from the app's Secrets instead."""
    st.write("You can skip this and enter prices by hand. On the hosted app, keys go in the app's **Secrets** "
             "(share.streamlit.io → your app → ⋮ → Settings → Secrets), not here.")
    have = {k: bool(os.getenv(k)) for k in ("KROGER_CLIENT_ID", "KROGER_CLIENT_SECRET", "EIA_API_KEY")}
    st.markdown("\n".join(f"- `{k}`: {'✅ set' if v else '— not set'}" for k, v in have.items()))
    st.code('KROGER_CLIENT_ID = "..."\nKROGER_CLIENT_SECRET = "..."\nEIA_API_KEY = "..."', language="toml")
    st.caption("After saving secrets, the app restarts by itself within a minute.")
    return None, None


def step_home() -> StepResult:
    st.subheader("Where do your trips start?")
    st.write(f"Used only to calculate driving distances, and saved {where_saved()}. "
             "A ZIP code is enough; add your street address for more accurate distances.")
    st.caption("To find it, the app sends what you type to free lookup services (US Census Bureau, OpenStreetMap), "
               "and its coordinates to the OSRM routing service.")
    home = setting("home") or {}
    zip_code = st.text_input("ZIP code", value=setting("zip") or "", max_chars=5, placeholder="98028", key="wiz_zip")
    street = st.text_input("Street address (optional)", value=home.get("street", ""),
                           placeholder="e.g. 6700 NE 181st St, Kenmore", key="wiz_addr")
    unchanged = (home.get("lat") is not None and street.strip() == home.get("street", "")
                 and zip_code.strip() == setting("zip"))
    if unchanged and home.get("display_name"):
        st.success(f"Found: {home['display_name']}")

    locked = None if re.fullmatch(r"\d{5}", zip_code.strip()) else "enter a 5-digit ZIP code."

    def save():
        return None if unchanged else save_home(street, zip_code)
    return locked, save


def step_car() -> StepResult:
    st.subheader("Your car")
    veh = setting("vehicle")
    show_vehicle(veh)
    st.write("Pick your car so the app knows its fuel economy" + (" — or choose a different one:" if veh else ":"))
    car_picker("wiz")

    st.divider()
    is_ev = (veh or {}).get("fuel") == "electric"
    c1, c2 = st.columns(2)
    mpg = c1.number_input("My real MPG (optional — 0 uses the EPA number)", value=float(setting("mpg_override")),
                          min_value=0.0, step=0.5, key="wiz_mpg",
                          help="Your dashboard average is usually more accurate than the EPA estimate.")
    if is_ev:
        rate = c2.number_input("Electricity price $/kWh", value=float(setting("electric_rate")), min_value=0.0,
                               step=0.01, format="%.3f", key="wiz_elec")
        price = float(setting("gas_price"))
    else:
        price = c2.number_input("Gas price $/gallon", value=float(setting("gas_price")), min_value=0.0, step=0.05,
                                key="wiz_gas")
        rate = float(setting("electric_rate"))
        with c2:
            gas_fetch_button((veh or {}).get("fuel", "regular"), "wiz")

    locked = None
    if not veh and not mpg:
        locked = "pick your car above (and click **Use this car**), or enter your MPG."
    elif is_ev and not rate:
        locked = "enter your electricity price."
    elif not is_ev and not price:
        locked = "enter a gas price."

    def save():
        if price != float(setting("gas_price")):
            db.set_setting("gas_price_note", "entered by hand")
        db.set_setting("gas_price", price)
        db.set_setting("mpg_override", mpg)
        db.set_setting("electric_rate", rate)
    return locked, save


def step_stores() -> StepResult:
    st.subheader("Which stores will you shop at?")
    c1, c2 = st.columns([1, 3])
    zip_code = c1.text_input("Search near ZIP", value=setting("zip") or "", max_chars=5, key="wiz_search_zip",
                             help="Defaults to your home ZIP. Change it to find stores somewhere else, e.g. Lynnwood 98036.")
    radius = c2.slider("Search radius (miles)", 1, 25, 5, key="wiz_r")
    t1, t2, t3 = st.tabs(["Grocery stores", "QFC / Fred Meyer", "Add by address"])
    with t1:
        if st.button("Search", key="wiz_osm_go"):
            with st.spinner("Searching OpenStreetMap…"):
                try:
                    center = search_center(zip_code)
                    if center:
                        st.session_state.wiz_osm = geo.find_grocery_stores(*center, radius)
                    else:
                        st.error("Couldn't find that ZIP code.")
                except requests.RequestException as e:
                    st.error(f"Search failed: {e}")
        pick_and_add("wiz_osm", ["name", "address", "miles_away"])
    with t2:
        client = kroger_client()
        if not client:
            st.info("Add Kroger keys in step 2 to search QFC / Fred Meyer with automatic prices. "
                    "You can still add them from *Grocery stores* and enter prices by hand.")
        else:
            if st.button("Search Kroger stores", key="wiz_kr_go"):
                try:
                    st.session_state.wiz_kr = client.find_locations(zip_code.strip(), radius)
                except (KrogerError, requests.RequestException) as e:
                    st.error(str(e))
            pick_and_add("wiz_kr", ["name", "chain", "address"])
    with t3:
        with st.form("wiz_add_store", clear_on_submit=True):
            name = st.text_input("Store name", placeholder="Trader Joe's Lynnwood")
            address = st.text_input("Address")
            if st.form_submit_button("Add store") and name and address:
                try:
                    g = geo.geocode(address)
                except requests.RequestException:
                    g = None
                if g:
                    db.add_store(name=name, chain=name.split()[0], address=address, lat=g["lat"], lon=g["lon"])
                    st.rerun()
                else:
                    st.error("Couldn't find that address.")

    stores = db.list_stores()
    st.markdown(f"**Your stores ({len(stores)})**")
    for s in stores:
        with st.container(horizontal=True, vertical_alignment="center", wrap=False):
            st.markdown(f"{s['name']} — {s['address'] or ''}" + (" · Kroger prices" if s["kroger_location_id"] else ""),
                        width="stretch")
            if st.button("✕", key=f"wiz_rm_{s['id']}", help="Remove this store"):
                db.delete_store(s["id"])
                st.rerun()
    st.caption("Delivery fees for each store can be set later on the Stores tab.")
    return (None if stores else "add at least one store."), None


def step_prefs() -> StepResult:
    st.subheader("How do you like to shop?")
    ms = st.slider("Most stores you'd visit in one trip", 1, 6, int(setting("max_stores")), key="wiz_ms")
    tv = st.number_input("What is an hour of your time worth? ($/hour, 0 = ignore time)",
                         value=float(setting("time_value_per_hour")), min_value=0.0, step=1.0, key="wiz_tv",
                         help="With 0, the app saves every cent even if it costs you an extra 30 minutes. "
                              "Something like $15–20 favors fewer stops unless the savings are real.")
    mps = st.number_input("Minutes you spend in each store", value=float(setting("minutes_per_stop")),
                          min_value=0.0, step=1.0, key="wiz_mps")
    extra = st.number_input("Extra car cost per mile beyond fuel ($, 0 = fuel only)",
                            value=float(setting("extra_cost_per_mile")), min_value=0.0, step=0.01, key="wiz_extra",
                            help="Tires, oil and wear. Roughly $0.10–0.15/mile for most cars.")

    def save():
        for k, v in {"max_stores": int(ms), "time_value_per_hour": tv, "minutes_per_stop": mps,
                     "extra_cost_per_mile": extra}.items():
            db.set_setting(k, v)
    return None, save


def step_list() -> StepResult:
    st.subheader("Your shopping list")
    st.write("One item per line. Include the size so prices compare fairly, and add **x2**, **x3** for quantity.")
    text = st.text_area("Items", value=list_to_text(db.get_shopping_list()), height=220, key="wiz_list",
                        placeholder="milk 1 gal x2\neggs 12ct\nbananas lb x3\nchicken breast lb x2")
    rows = parse_list_text(text)
    if rows:
        st.caption(f"{len(rows)} items: " + ", ".join(f"{r['item']} ×{r['qty']:g}" for r in rows))

    def save():
        db.save_shopping_list(rows)
    return (None if rows else "add at least one item."), save


def step_done() -> StepResult:
    st.subheader("You're set up 🎉")
    home = setting("home") or {}
    veh = setting("vehicle")
    cpm, note = cost_per_mile()
    stores = db.list_stores()
    items = db.get_shopping_list()
    st.markdown(
        f"- **Home:** {home.get('address', '—')}\n"
        f"- **Car:** {veh['label'] if veh else 'manual MPG'} — driving costs "
        f"{f'${cpm:.3f}/mile ({note})' if cpm is not None else '?'}\n"
        f"- **Stores:** {len(stores)} ({sum(1 for s in stores if s['kroger_location_id'])} with automatic Kroger prices)\n"
        f"- **Shopping list:** {len(items)} items\n"
        f"- **Up to** {setting('max_stores')} stores per trip"
    )
    st.info("**Next:** open the **Prices** tab and fill in prices (or pull them from Kroger), "
            "then hit **Find the cheapest plan** on the Plan tab.")
    if st.button("Start using the app →", type="primary", key="wiz_finish"):
        db.set_setting("setup_complete", True)
        st.session_state.pop("wizard_step", None)
        st.rerun()
    return None, None


RENDERERS = [step_welcome, step_keys, step_home, step_car, step_stores, step_prefs, step_list, step_done]
