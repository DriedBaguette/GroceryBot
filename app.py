"""Grocery Run Optimizer — run with:  streamlit run app.py"""
from __future__ import annotations

import os
from collections import defaultdict
from datetime import date
from pathlib import Path

import pandas as pd
import pydeck as pdk
import requests
import streamlit as st
from dotenv import load_dotenv

from grocery import db, gas, geo, vehicle
from grocery.kroger import KrogerClient, KrogerError
from grocery.optimizer import MAX_STORES, Delivery, Store, TripCosts, optimize

load_dotenv(Path(__file__).parent / ".env")
st.set_page_config(page_title="Grocery Run Optimizer", page_icon="🛒", layout="wide")
db.init_db()

DEFAULTS = {
    "home": None,              # {"address", "lat", "lon"}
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


def kroger_client() -> KrogerClient | None:
    cid, secret = os.getenv("KROGER_CLIENT_ID"), os.getenv("KROGER_CLIENT_SECRET")
    if not cid or not secret:
        return None
    if "kroger" not in st.session_state:
        st.session_state.kroger = KrogerClient(cid, secret)
    return st.session_state.kroger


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


# =====================================================================
# Plan
# =====================================================================
def build_inputs():
    items = {r["item"]: r["qty"] for r in db.get_shopping_list()}
    store_rows = [s for s in db.list_stores(enabled_only=True) if s["lat"] is not None]
    prices = defaultdict(dict)
    for p in db.get_prices():
        prices[p["store_id"]][p["item"]] = p["price"]
    today = date.today().isoformat()
    item_coupons, order_coupons = defaultdict(dict), defaultdict(list)
    for c in db.list_coupons():
        if c["expires"] and str(c["expires"]) < today:
            continue
        if c["item"]:
            cur = item_coupons[c["store_id"]].get(c["item"], 0)
            item_coupons[c["store_id"]][c["item"]] = max(cur, c["amount"])
        else:
            order_coupons[c["store_id"]].append((c["amount"], c["min_spend"] or 0))
    # Only consider stores that sell something on the list.
    store_rows = [s for s in store_rows if any(it in prices[s["id"]] for it in items)]
    stores = []
    for s in store_rows:
        d = None
        if s["delivery_available"]:
            d = Delivery(s["delivery_fee"], s["service_fee_pct"], s["price_markup_pct"],
                         s["delivery_tip"], s["delivery_min_order"])
        stores.append(Store(s["id"], s["name"], dict(prices[s["id"]]), dict(item_coupons[s["id"]]),
                            order_coupons[s["id"]], d))
    return items, store_rows, stores


def render_plan():
    home = setting("home")
    items, store_rows, stores = build_inputs()
    cpm, cpm_note = cost_per_mile()

    problems = []
    if not home:
        problems.append("Set your home address on the **Stores** tab.")
    if not items:
        problems.append("Add items on the **Shopping list** tab.")
    if not stores:
        problems.append("Add stores and enter prices for your list (**Stores** and **Prices** tabs).")
    if cpm is None:
        problems.append(cpm_note)
    if problems:
        st.info("To get a plan:\n\n" + "\n".join(f"- {p}" for p in problems))
        return
    if len(stores) > MAX_STORES:
        st.error(f"{len(stores)} stores have prices for your list. Turn some off on the Stores tab (max {MAX_STORES}).")
        return

    st.caption(f"Driving cost: **${cpm:.3f}/mile** ({cpm_note}) · {len(stores)} stores · {len(items)} items")
    if not st.button("Find the cheapest plan", type="primary"):
        if "plan_result" not in st.session_state:
            return
    else:
        points = tuple([(home["lat"], home["lon"])] + [(s["lat"], s["lon"]) for s in store_rows])
        with st.spinner("Getting driving distances and checking every combination…"):
            miles, minutes, real = road_matrix(points)
            trip = TripCosts(cpm, float(setting("time_value_per_hour")), float(setting("minutes_per_stop")))
            plans, unpriced = optimize(items, stores, miles, minutes, trip, int(setting("max_stores")))
        st.session_state.plan_result = (plans, unpriced, real, {s["id"]: s for s in store_rows})

    plans, unpriced, real, by_id = st.session_state.plan_result
    if not real:
        st.warning("Couldn't reach the routing service, so distances are straight-line estimates.")
    if unpriced:
        st.warning("No price at any store yet (left out of the totals): " + ", ".join(unpriced))
    if not plans:
        st.error("No plan covers every priced item. Try allowing more stores per trip on the Car & gas tab.")
        return

    best = plans[0]
    one_stop = next((p for p in plans if len(p.visits) == 1), None)
    st.subheader(f"Best plan: ${best.total:.2f}")
    if one_stop and one_stop is not best and one_stop.total > best.total:
        st.success(f"Saves **${one_stop.total - best.total:.2f}** vs. the best single store "
                   f"({one_stop.summary}, ${one_stop.total:.2f}).")

    c = st.columns(6)
    c[0].metric("Groceries", f"${best.shelf_cost:.2f}")
    c[1].metric("Coupons", f"-${best.coupon_savings:.2f}")
    c[2].metric("Fuel", f"${best.fuel_cost:.2f}")
    c[3].metric("Delivery", f"${best.delivery_cost:.2f}")
    c[4].metric("Time cost", f"${best.time_cost:.2f}")
    c[5].metric(f"Driving · {best.drive_minutes:.0f} min", f"{best.miles:.1f} mi")

    left, right = st.columns([1, 1])
    with left:
        driven = [v for v in best.visits if v.mode == "drive"]
        delivered = [v for v in best.visits if v.mode == "delivery"]
        if driven:
            st.markdown("**Route:** Home → " + " → ".join(f"{k}. {v.name}" for k, v in enumerate(driven, 1)) + " → Home")
            stops = [(by_id[v.store_id]["lat"], by_id[v.store_id]["lon"]) for v in driven]
            st.link_button("Open route in Google Maps", geo.google_maps_link((home["lat"], home["lon"]), stops))
        for k, v in enumerate(driven, 1):
            render_visit(f"{k}. {v.name}", by_id[v.store_id].get("address"), v)
        for v in delivered:
            render_visit(f"🚚 Delivery: {v.name}", None, v)
    with right:
        render_map(home, best, by_id)

    st.markdown("**Other options**")
    st.dataframe(pd.DataFrame([{
        "Plan": p.summary,
        "Total": f"${p.total:.2f}",
        "vs. best": f"+${p.total - best.total:.2f}",
        "Miles": p.miles,
        "Delivery fees": f"${p.delivery_cost:.2f}",
    } for p in plans[1:8]]), hide_index=True)


def render_visit(title, address, v):
    with st.expander(f"{title} — ${v.subtotal - v.order_coupon + v.delivery_cost:.2f}", expanded=True):
        if address:
            st.caption(address)
        st.dataframe(pd.DataFrame([{
            "Item": ln.item, "Qty": ln.qty, "Each": f"${ln.unit_price:.2f}",
            "Coupon": f"-${ln.coupon:.2f}" if ln.coupon else "", "Line": f"${ln.cost:.2f}",
        } for ln in v.lines]), hide_index=True)
        if v.order_coupon:
            st.write(f"Order coupon: -${v.order_coupon:.2f}")
        if v.delivery_cost:
            st.write(f"Delivery fees + tip: ${v.delivery_cost:.2f}")


def render_map(home, plan, by_id):
    driven = [by_id[sid] for sid in plan.route]
    pts = [(home["lat"], home["lon"])] + [(s["lat"], s["lon"]) for s in driven] + [(home["lat"], home["lon"])]
    path = road_path(tuple(pts)) if driven else None
    if not path and driven:
        path = [[lon, lat] for lat, lon in pts]
    markers = [{"lat": home["lat"], "lon": home["lon"], "label": "Home", "color": [220, 60, 60]}]
    markers += [{"lat": s["lat"], "lon": s["lon"], "label": f"{k}. {s['name']}", "color": [30, 120, 220]}
                for k, s in enumerate(driven, 1)]
    layers = [pdk.Layer("ScatterplotLayer", data=markers, get_position="[lon, lat]", get_fill_color="color",
                        get_radius=120, radius_min_pixels=7, pickable=True)]
    if path:
        layers.insert(0, pdk.Layer("PathLayer", data=[{"path": path}], get_path="path",
                                   get_color=[30, 120, 220], width_min_pixels=4))
    lats = [m["lat"] for m in markers]
    lons = [m["lon"] for m in markers]
    view = pdk.ViewState(latitude=sum(lats) / len(lats), longitude=sum(lons) / len(lons), zoom=11)
    st.pydeck_chart(pdk.Deck(layers=layers, initial_view_state=view, tooltip={"text": "{label}"}))


# =====================================================================
# Shopping list
# =====================================================================
def render_list():
    st.caption("Name items the same way every time and include the size, e.g. **milk 1 gal** or **eggs 12ct**. "
               "Prices are per one of these.")
    df = pd.DataFrame(db.get_shopping_list(), columns=["item", "qty"])
    edited = st.data_editor(
        df, num_rows="dynamic", hide_index=True, key="list_editor",
        column_config={
            "item": st.column_config.TextColumn("Item", required=True),
            "qty": st.column_config.NumberColumn("Qty", min_value=0, step=1, default=1),
        },
    )
    if st.button("Save list", type="primary"):
        db.save_shopping_list(edited.to_dict("records"))
        st.session_state.pop("plan_result", None)
        st.rerun()


# =====================================================================
# Stores
# =====================================================================
def render_stores():
    st.subheader("Home")
    home = setting("home")
    c1, c2 = st.columns([3, 1])
    addr = c1.text_input("Home address (only used for routing)", value=(home or {}).get("address", ""))
    zip_code = c2.text_input("ZIP (for store search)", value=setting("zip"))
    if st.button("Save home"):
        try:
            g = geo.geocode(addr) if addr else None
        except requests.RequestException as e:
            g = None
            st.error(f"Lookup failed: {e}")
        if g:
            db.set_setting("home", {"address": addr, "lat": g["lat"], "lon": g["lon"]})
            db.set_setting("zip", zip_code)
            st.success(f"Found: {g['display_name']}")
            st.rerun()
        else:
            st.error("Couldn't find that address.")
    if home:
        st.caption(f"Saved: {home['address']} ({home['lat']:.4f}, {home['lon']:.4f})")

    st.divider()
    st.subheader("Add stores")
    t1, t2, t3 = st.tabs(["QFC / Fred Meyer (Kroger API)", "Other stores nearby (OpenStreetMap)", "Add by address"])
    with t1:
        client = kroger_client()
        if not client:
            st.info("Add `KROGER_CLIENT_ID` and `KROGER_CLIENT_SECRET` to `.env` to search QFC and Fred Meyer "
                    "and pull their prices automatically. See README.")
        else:
            radius = st.slider("Radius (miles)", 2, 25, 8, key="kr_radius")
            if st.button("Search Kroger stores"):
                try:
                    st.session_state.kroger_locs = client.find_locations(zip_code or setting("zip"), radius)
                except (KrogerError, requests.RequestException) as e:
                    st.error(str(e))
            pick_and_add("kroger_locs", ["name", "chain", "address"])
    with t2:
        if not home:
            st.info("Save your home address first.")
        else:
            radius = st.slider("Radius (miles)", 1, 15, 5, key="osm_radius")
            if st.button("Search nearby stores"):
                try:
                    st.session_state.osm_stores = geo.find_grocery_stores(home["lat"], home["lon"], radius)
                except requests.RequestException as e:
                    st.error(f"Search failed: {e}")
            st.caption("Tip: if you have Kroger API keys, add QFC and Fred Meyer from the first tab instead "
                       "so their prices can be pulled automatically.")
            pick_and_add("osm_stores", ["name", "address", "miles_away"])
    with t3:
        with st.form("add_store"):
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

    st.divider()
    st.subheader("Your stores")
    stores = db.list_stores()
    if not stores:
        st.caption("No stores yet.")
        return
    st.caption("Turn delivery on for stores you'd consider getting delivered (e.g. via Instacart), and fill in "
               "the fees. Markup % is how much more items cost through the delivery service.")
    df = pd.DataFrame(stores)[["id", "enabled", "name", "address", "delivery_available", "delivery_fee",
                               "service_fee_pct", "price_markup_pct", "delivery_tip", "delivery_min_order"]]
    df["enabled"] = df["enabled"].astype(bool)
    df["delivery_available"] = df["delivery_available"].astype(bool)
    df["delete"] = False
    edited = st.data_editor(
        df, hide_index=True, key="stores_editor", disabled=["id"],
        column_config={
            "id": st.column_config.NumberColumn("ID", width="small"),
            "enabled": st.column_config.CheckboxColumn("Use"),
            "delivery_available": st.column_config.CheckboxColumn("Delivery?"),
            "delivery_fee": st.column_config.NumberColumn("Delivery $", format="$%.2f", min_value=0),
            "service_fee_pct": st.column_config.NumberColumn("Service %", min_value=0),
            "price_markup_pct": st.column_config.NumberColumn("Markup %", min_value=0),
            "delivery_tip": st.column_config.NumberColumn("Tip $", format="$%.2f", min_value=0),
            "delivery_min_order": st.column_config.NumberColumn("Min order $", format="$%.2f", min_value=0),
            "delete": st.column_config.CheckboxColumn("Delete"),
        },
    )
    if st.button("Save stores", type="primary"):
        for row in edited.to_dict("records"):
            if row["delete"]:
                db.delete_store(int(row["id"]))
                continue
            db.update_store(int(row["id"]), **{k: (int(v) if isinstance(v, bool) else v)
                                                for k, v in row.items() if k not in ("id", "delete")})
        st.session_state.pop("plan_result", None)
        st.rerun()


def pick_and_add(state_key: str, show_cols: list[str]):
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
    if st.button("Add selected", key=f"{state_key}_add"):
        for i in edited.index[edited["add"]]:
            db.add_store(**results[i])
        st.session_state.pop(state_key)
        st.rerun()


# =====================================================================
# Prices
# =====================================================================
def render_prices():
    items = [r["item"] for r in db.get_shopping_list()]
    stores = db.list_stores(enabled_only=True)
    if not items or not stores:
        st.info("Add a shopping list and some stores first.")
        return

    client = kroger_client()
    kroger_stores = [s for s in stores if s["kroger_location_id"]]
    if client and kroger_stores:
        render_kroger_lookup(client, kroger_stores, items)
        st.divider()

    st.subheader("Price grid")
    st.caption("Enter the price for one of each item. Leave blank if the store doesn't carry it. "
               "Use the sale price if it's on sale; put digital coupons on the Coupons tab.")
    existing = {(p["store_id"], p["item"]): p["price"] for p in db.get_prices()}
    cols = {store_label(s): s["id"] for s in stores}
    grid = pd.DataFrame({"item": items})
    for label, sid in cols.items():
        grid[label] = [existing.get((sid, it)) for it in items]
    edited = st.data_editor(
        grid, hide_index=True, key="price_grid", disabled=["item"],
        column_config={label: st.column_config.NumberColumn(label, format="$%.2f", min_value=0) for label in cols},
    )
    if st.button("Save prices", type="primary"):
        for _, row in edited.iterrows():
            for label, sid in cols.items():
                new, old = row[label], existing.get((sid, row["item"]))
                new = None if pd.isna(new) else float(new)
                if new == old:
                    continue
                if new is None:
                    db.delete_price(sid, row["item"])
                else:
                    db.upsert_price(sid, row["item"], new)
        st.session_state.pop("plan_result", None)
        st.rerun()

    with st.expander("Price details"):
        names = {s["id"]: s["name"] for s in db.list_stores()}
        rows = [{"Store": names.get(p["store_id"]), "Item": p["item"], "Price": p["price"],
                 "Regular": p["regular_price"], "Product": p["product"], "Source": p["source"],
                 "Updated": p["updated_at"]} for p in db.get_prices()]
        st.dataframe(pd.DataFrame(rows), hide_index=True)


def render_kroger_lookup(client: KrogerClient, kroger_stores: list[dict], items: list[str]):
    st.subheader("Pull prices from QFC / Fred Meyer")
    labels = {store_label(s): s for s in kroger_stores}
    store = labels[st.selectbox("Store", list(labels))]
    loc = store["kroger_location_id"]
    c1, c2 = st.columns(2)
    if c1.button("Search every list item"):
        found, bar = {}, st.progress(0.0)
        try:
            for k, it in enumerate(items, 1):
                found[it] = client.search_products(it, loc)
                bar.progress(k / len(items))
        except (KrogerError, requests.RequestException) as e:
            st.error(str(e))
        st.session_state[f"kr_found_{loc}"] = found
    if c2.button("Refresh prices I already picked"):
        n = 0
        try:
            for p in db.get_prices():
                if p["store_id"] == store["id"] and p["source"] == "kroger" and p["product_id"]:
                    offer = client.get_product(p["product_id"], loc)
                    if offer:
                        db.upsert_price(store["id"], p["item"], offer["price"], regular_price=offer["regular_price"],
                                        product=p["product"], product_id=p["product_id"], source="kroger")
                        n += 1
            st.success(f"Updated {n} prices.")
        except (KrogerError, requests.RequestException) as e:
            st.error(str(e))

    found = st.session_state.get(f"kr_found_{loc}")
    if not found:
        return
    st.caption("Pick the product that matches each list item. Cheapest results are listed first.")
    with st.form(f"kr_pick_{loc}"):
        picks = {}
        for it, offers in found.items():
            opts = ["(skip)"] + [
                f"{o['brand']} {o['description']} {o['size']} — ${o['price']:.2f}" + (" (sale)" if o["on_sale"] else "")
                for o in offers
            ]
            if len(opts) == 1:
                st.caption(f"**{it}**: no results")
                continue
            picks[it] = (st.selectbox(it, range(len(opts)), format_func=lambda i, o=opts: o[i], key=f"kr_{loc}_{it}"),
                         offers)
        if st.form_submit_button("Save picked prices", type="primary"):
            for it, (idx, offers) in picks.items():
                if idx == 0:
                    continue
                o = offers[idx - 1]
                db.upsert_price(store["id"], it, o["price"], regular_price=o["regular_price"],
                                product=f"{o['brand']} {o['description']} {o['size']}".strip(),
                                product_id=o["product_id"], source="kroger")
            st.session_state.pop(f"kr_found_{loc}", None)
            st.session_state.pop("plan_result", None)
            st.rerun()


# =====================================================================
# Coupons
# =====================================================================
def render_coupons():
    stores = db.list_stores()
    if not stores:
        st.info("Add stores first.")
        return
    st.caption("Item coupons take $ off that item. Leave Item as *(whole order)* for things like "
               "\"$10 off $75\". Expiry is YYYY-MM-DD; expired coupons are ignored.")
    WHOLE = "(whole order)"
    labels = {s["id"]: store_label(s) for s in stores}
    ids = {v: k for k, v in labels.items()}
    items = [WHOLE] + [r["item"] for r in db.get_shopping_list()]
    rows = [{"store": labels.get(c["store_id"]), "item": c["item"] or WHOLE, "amount": c["amount"],
             "min_spend": c["min_spend"], "description": c["description"], "expires": c["expires"]}
            for c in db.list_coupons()]
    df = pd.DataFrame(rows, columns=["store", "item", "amount", "min_spend", "description", "expires"])
    edited = st.data_editor(
        df, num_rows="dynamic", hide_index=True, key="coupon_editor",
        column_config={
            "store": st.column_config.SelectboxColumn("Store", options=list(labels.values()), required=True),
            "item": st.column_config.SelectboxColumn("Item", options=items, default=WHOLE),
            "amount": st.column_config.NumberColumn("$ off", format="$%.2f", min_value=0, required=True),
            "min_spend": st.column_config.NumberColumn("Min spend", format="$%.2f", min_value=0, default=0),
            "description": st.column_config.TextColumn("Note"),
            "expires": st.column_config.TextColumn("Expires"),
        },
    )
    if st.button("Save coupons", type="primary"):
        out = []
        for r in edited.to_dict("records"):
            if not r.get("store") or pd.isna(r.get("amount")):
                continue
            out.append({
                "store_id": ids[r["store"]],
                "item": None if not r.get("item") or r["item"] == WHOLE else r["item"],
                "amount": float(r["amount"]),
                "min_spend": 0.0 if pd.isna(r.get("min_spend")) else float(r["min_spend"]),
                "description": r.get("description") or None,
                "expires": (r.get("expires") or "").strip() or None,
            })
        db.save_coupons(out)
        st.session_state.pop("plan_result", None)
        st.rerun()


# =====================================================================
# Car & gas
# =====================================================================
def render_car():
    veh = setting("vehicle")
    if veh:
        st.success(f"**{veh['label']}**")
        if veh["fuel"] == "electric":
            st.write(f"Electric · {veh.get('kwh_per_100mi') or '?'} kWh/100mi")
        else:
            st.write(f"EPA: {veh['city_mpg']:.0f} city / {veh['hwy_mpg']:.0f} hwy / {veh['comb_mpg']:.0f} combined · "
                     f"errand estimate **{veh['errand_mpg']} mpg** (70% city) · fuel: {veh['fuel']}")

    st.subheader("Find your car")
    mode = st.radio("Look up by", ["Year / make / model", "VIN"], horizontal=True)
    try:
        if mode == "VIN":
            vin = st.text_input("VIN (17 characters)")
            if st.button("Decode VIN") and vin:
                dec = vehicle.decode_vin(vin)
                st.session_state.vin_decoded = dec
                st.session_state.vin_options = vehicle.match_vin_options(dec)
            dec = st.session_state.get("vin_decoded")
            opts = st.session_state.get("vin_options")
            if dec:
                st.caption(f"VIN says: {dec['year']} {dec['make']} {dec['model']} {dec['trim']}")
                if not opts:
                    st.warning("No EPA match found. Try Year / make / model instead.")
                else:
                    pick = st.selectbox("Closest EPA match", opts, format_func=lambda o: o["text"])
                    if st.button("Use this car", type="primary"):
                        db.set_setting("vehicle", vehicle.details(pick["value"]))
                        st.rerun()
        else:
            c = st.columns(4)
            year = c[0].selectbox("Year", fe_years())
            make = c[1].selectbox("Make", fe_makes(year)) if year else None
            model = c[2].selectbox("Model", fe_models(year, make)) if make else None
            opts = fe_options(year, make, model) if model else []
            opt = c[3].selectbox("Engine / trim", opts, format_func=lambda o: o["text"]) if opts else None
            if opt and st.button("Use this car", type="primary"):
                db.set_setting("vehicle", vehicle.details(opt["value"]))
                st.rerun()
    except (requests.RequestException, ValueError) as e:
        st.error(f"Car lookup failed: {e}")

    st.divider()
    st.subheader("Fuel price")
    fuel = (veh or {}).get("fuel", "regular")
    key = os.getenv("EIA_API_KEY")
    if fuel != "electric":
        if key and st.button(f"Fetch this week's {fuel} price (EIA)"):
            try:
                gp = gas.latest_price(key, fuel)
                if gp:
                    db.set_setting("gas_price", gp.price)
                    db.set_setting("gas_price_note", f"EIA {gp.area} average, week of {gp.week}")
                    st.rerun()
                st.warning("EIA returned no price.")
            except requests.RequestException as e:
                st.error(f"EIA request failed: {e}")
        elif not key:
            st.caption("Add `EIA_API_KEY` to `.env` to fetch weekly Seattle prices automatically.")
        st.caption(f"Current: ${float(setting('gas_price')):.2f}/gal ({setting('gas_price_note')})")

    with st.form("trip_settings"):
        c = st.columns(3)
        gas_price = c[0].number_input("Gas price $/gal", value=float(setting("gas_price")), min_value=0.0, step=0.05)
        mpg = c[1].number_input("My real MPG (0 = use EPA)", value=float(setting("mpg_override")), min_value=0.0, step=0.5)
        elec = c[2].number_input("Electric rate $/kWh (EVs)", value=float(setting("electric_rate")), min_value=0.0,
                                 step=0.01, format="%.3f")
        c = st.columns(4)
        extra = c[0].number_input("Extra cost per mile $ (wear, tires)", value=float(setting("extra_cost_per_mile")),
                                  min_value=0.0, step=0.01, help="0 counts fuel only.")
        tv = c[1].number_input("Value of my time $/hour", value=float(setting("time_value_per_hour")), min_value=0.0,
                               step=1.0, help="0 ignores time. Higher numbers favor fewer stops.")
        mps = c[2].number_input("Minutes per store stop", value=float(setting("minutes_per_stop")), min_value=0.0, step=1.0)
        ms = c[3].number_input("Max stores per trip", value=int(setting("max_stores")), min_value=1, max_value=6, step=1)
        if st.form_submit_button("Save", type="primary"):
            if gas_price != float(setting("gas_price")):
                db.set_setting("gas_price_note", "entered by hand")
            for k, v in {"gas_price": gas_price, "mpg_override": mpg, "electric_rate": elec,
                         "extra_cost_per_mile": extra, "time_value_per_hour": tv, "minutes_per_stop": mps,
                         "max_stores": int(ms)}.items():
                db.set_setting(k, v)
            st.session_state.pop("plan_result", None)
            st.rerun()
    cpm, note = cost_per_mile()
    if cpm is not None:
        st.caption(f"Driving costs **${cpm:.3f}/mile** ({note}).")


# =====================================================================
st.title("🛒 Grocery Run Optimizer")
tabs = st.tabs(["🧭 Plan", "📝 Shopping list", "🏪 Stores", "💲 Prices", "🏷️ Coupons", "🚗 Car & gas"])
for tab, fn in zip(tabs, [render_plan, render_list, render_stores, render_prices, render_coupons, render_car]):
    with tab:
        fn()
