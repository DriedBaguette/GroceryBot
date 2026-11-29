"""Grocery Run Optimizer — run with:  streamlit run app.py"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime

import pandas as pd
import pydeck as pdk
import requests
import streamlit as st

from grocery import autocoupon, autoprice, cloud, coupons, db, geo
from grocery.kroger import KrogerClient, KrogerError
from grocery.optimizer import MAX_STORES, Coupon, Delivery, Special, Store, TripCosts, optimize
from grocery.ui import (car_picker, cost_per_mile, gas_fetch_button, gas_price_box, kroger_client, load_env,
                        mobile_css, on_streamlit_cloud, phone_access, pick_and_add, require_password, road_matrix, road_path,
                        save_grid_edits, save_home, search_center, setting, show_vehicle, start_storage, store_label, sync_status)
from grocery.wizard import render_wizard

load_env()
st.set_page_config(page_title="Grocery Run Optimizer", page_icon="🛒", layout="wide")
mobile_css()
require_password()
start_storage()


# =====================================================================
# Plan
# =====================================================================
def build_inputs(bot=None):
    """bot: what read_bot_coupons returned, when making a plan."""
    items = {r["item"]: r["qty"] for r in db.get_shopping_list()}
    store_rows = [s for s in db.list_stores(enabled_only=True) if s["lat"] is not None]
    prices, kinds = defaultdict(dict), defaultdict(dict)
    for p in db.get_prices():
        prices[p["store_id"]][p["item"]] = p["price"]
        kinds[p["store_id"]][p["item"]] = p["discount_type"]
    today = coupons.today()
    item_coupons, order_coupons = defaultdict(lambda: defaultdict(list)), defaultdict(list)
    for c in db.list_coupons():
        if c["expires"] and str(c["expires"]) < today:
            continue
        if bot and c["source"] == "bot" and c["store_id"] in bot["current"] \
                and coupons.same_deal(c) not in bot["current"][c["store_id"]]:
            continue  # used, or dropped off the account
        coupon = Coupon(c["amount"], c["min_spend"] or 0, bool(c["percent"]))
        if c["item"]:
            item_coupons[c["store_id"]][c["item"]].append(coupon)
        else:
            order_coupons[c["store_id"]].append(coupon)
    for sid, chosen in (bot["use"].items() if bot else ()):
        for c in chosen:
            item_coupons[sid][c["item"]].append(Coupon(c["amount"], 0, c["percent"], info=c))
    for sid, chosen in (bot["specials"].items() if bot else ()):
        for c in chosen:
            n = 4 if c["per_lb"] else 1  # by weight: a quarter pound at a time
            limit = None if c["limit"] is None else c["limit"] * n // c["count"]
            item_coupons[sid][c["item"]].append(Special(0, info=c, price=c["price"] / n, pack=c["pack"] * c["count"] / n,
                                                        limit=limit, loose=c["loose"]))
    # Only consider stores that sell something on the list. One with nothing but special prices fills a spare place.
    sells = [s for s in store_rows if any(it in prices[s["id"]] for it in items)]
    only_special = [s for s in store_rows if s not in sells and bot and bot["specials"].get(s["id"])]
    store_rows = sells + only_special[:max(0, MAX_STORES - len(sells))]
    stores = []
    for s in store_rows:
        d = None
        if s["delivery_available"]:
            d = Delivery(s["delivery_fee"], s["service_fee_pct"], s["price_markup_pct"],
                         s["delivery_tip"], s["delivery_min_order"])
        pct = {"normal": s["discount_pct"], "brand": s["brand_discount_pct"] or s["discount_pct"], "none": 0.0}
        discounts = {it: pct.get(kind, s["discount_pct"]) for it, kind in kinds[s["id"]].items()}
        stores.append(Store(s["id"], s["name"], dict(prices[s["id"]]), dict(item_coupons[s["id"]]),
                            order_coupons[s["id"]], d, discounts))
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
        if not stores and items:
            auto_price_button("plan")
        return
    if len(stores) > MAX_STORES:
        st.error(f"{len(stores)} stores have prices for your list. Turn some off on the Stores tab (max {MAX_STORES}).")
        return

    st.caption(f"Driving cost: **${cpm:.3f}/mile** ({cpm_note}) · {len(stores)} stores · {len(items)} items")
    again = st.session_state.pop("plan_again", False)
    if not st.button("Find the cheapest plan", type="primary") and not again:
        if "plan_result" not in st.session_state:
            return
    else:
        # Once a day, bring QFC / Fred Meyer prices up to date first.
        pull_prices(force=False)
        bot = read_bot_coupons(list(items), fresh=not again)
        items, store_rows, stores = build_inputs(bot)
        if len(stores) > MAX_STORES:  # pulling prices can add stores
            st.error(f"{len(stores)} stores have prices for your list. Turn some off on the Stores tab (max {MAX_STORES}).")
            return
        points = tuple([(home["lat"], home["lon"])] + [(s["lat"], s["lon"]) for s in store_rows])
        with st.spinner("Getting driving distances and checking every combination…"):
            miles, minutes, real = road_matrix(points)
            trip = TripCosts(cpm, float(setting("time_value_per_hour")), float(setting("minutes_per_stop")))
            plans, unpriced = optimize(items, stores, miles, minutes, trip, int(setting("max_stores")))
        st.session_state.plan_result = (plans, unpriced, real, {s["id"]: s for s in store_rows})
        st.session_state.plan_coupon_notes = bot["notes"]

    for note in st.session_state.get("plan_coupon_notes", []):
        st.warning(note)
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

    # A wrapping row: six or seven across on a PC, two or three per line on a phone.
    discount = getattr(best, "discount_savings", 0.0)  # plans made before an app update don't have it
    with st.container(horizontal=True, gap="medium"):
        for label, value in [("Groceries", f"${best.shelf_cost:.2f}"), ("Coupons", f"-${best.coupon_savings:.2f}"),
                             *([("Discounts", f"-${discount:.2f}")] if discount else []),
                             ("Fuel", f"${best.fuel_cost:.2f}"), ("Delivery", f"${best.delivery_cost:.2f}"),
                             ("Time cost", f"${best.time_cost:.2f}"),
                             (f"Driving · {best.drive_minutes:.0f} min", f"{best.miles:.1f} mi")]:
            st.metric(label, value, width="content")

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
        render_used_coupons(best)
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
        df = pd.DataFrame([{
            "Item": ln.item, "Qty": f"{ln.qty:g}", "Each": f"${ln.unit_price:.2f}",
            "Coupon": f"-${ln.coupon:.2f}" if ln.coupon else "",
            "Discount": f"-${ln.discount:.2f}" if getattr(ln, "discount", 0) else "", "Total": f"${ln.cost:.2f}",
        } for ln in v.lines])
        if not any(getattr(ln, "discount", 0) for ln in v.lines):
            df = df.drop(columns="Discount")
        if not any(ln.coupon for ln in v.lines):
            df = df.drop(columns="Coupon")  # one less column to scroll past on a phone
        st.dataframe(df, hide_index=True)
        if v.order_coupon:
            st.write(f"Order coupon: -${v.order_coupon:.2f}")
        if v.delivery_cost:
            st.write(f"Delivery fees + tip: ${v.delivery_cost:.2f}")


def read_bot_coupons(items, fresh):
    """The bot's coupon lists: which to use per store, which deals are current per store, and any problems."""
    out = {"use": {}, "specials": {}, "current": {}, "notes": []}
    if not cloud.enabled() or not setting("auto_coupons"):
        return out
    if fresh:
        bot_file.clear()
    products = defaultdict(dict)
    for p in db.get_prices():
        products[p["store_id"]][p["item"]] = p["product"]
    skip, lists = set(db.get_setting("skip_coupons", []) or []), {}
    for s in db.list_stores(enabled_only=True):
        path = coupons.BOT_FILES.get((s["chain"] or "").strip().lower())
        if not path:
            continue
        if path not in lists:
            lists[path] = None
            try:
                data = bot_file(path)
                found = (coupons.parse(path, data)[0], coupons.specials(path, data)) if data else None
                age = coupons.exported_age_days(data) if data else None
                if found is not None and age is not None and age <= coupons.STALE_DAYS:
                    lists[path] = found
                elif found is not None:
                    out["notes"].append(f"Your {s['chain']} bot's coupon list is out of date, so it wasn't used.")
            except (requests.RequestException, ValueError):
                out["notes"].append(f"Couldn't read your {s['chain']} bot's coupons, so this plan leaves them out.")
        if lists[path] is not None:
            plain, special = lists[path]
            out["current"][s["id"]] = {coupons.same_deal(c) for c in plain}
            out["use"][s["id"]] = autocoupon.choose(plain, items, products[s["id"]], skip)
            out["specials"][s["id"]] = autocoupon.choose_specials(special, items, skip)
    return out


def render_used_coupons(plan):
    """The bot's coupons this plan counted, each of which can be turned off."""
    used = [(v.name, ln) for v in plan.visits for ln in v.lines if getattr(ln, "coupon_info", None)]
    if not used:
        return
    st.markdown(f"**Coupons used from your bot ({len(used)})**")
    checks = {ln.coupon_info["check"] for _, ln in used}
    if autocoupon.CHECK_BRAND in checks:
        st.caption("⚠️ You typed this price in, so check the coupon is for the brand you'd buy.")
    if "check size" in checks:
        st.caption("⚠️ Special prices can be for another size than on your list; check it's one you'd buy.")
    special = [ln for _, ln in used if "price" in ln.coupon_info]
    if special:
        st.caption("Special prices are for the brand named. They can differ between stores of a chain.")

    def saves(ln):
        return f"-${ln.coupon:.2f}" if ln.coupon > 0.004 else "sets price"

    def what(ln):
        c = ln.coupon_info
        offer = autocoupon.special_label(c, ln.packs) + ": " if "price" in c else ""
        return ("⚠️ " if c["check"] else "") + offer + c["description"]
    table = pd.DataFrame([{"use": True, "item": ln.item, "deal": saves(ln), "coupon": what(ln), "store": name}
                          for name, ln in used])
    edited = st.data_editor(
        table, hide_index=True, disabled=["item", "deal", "coupon", "store"],
        key="used_coupons_" + "_".join(ln.coupon_info["key"] for _, ln in used),
        column_config={"use": st.column_config.CheckboxColumn("Use", width=55),
                       "item": st.column_config.TextColumn("Item"), "deal": st.column_config.TextColumn("Saves"),
                       "coupon": st.column_config.TextColumn("Coupon", width=220),
                       "store": st.column_config.TextColumn("Store")})
    off = [ln.coupon_info["key"] for (_, ln), r in zip(used, edited.to_dict("records")) if not r["use"]]
    if off and st.button(f"Plan again without {'it' if len(off) == 1 else 'them'}"):
        db.set_setting("skip_coupons", sorted({*(db.get_setting("skip_coupons", []) or []), *off}))
        st.session_state.plan_again = True
        st.rerun()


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
    # scrollZoom off so scrolling the page (mouse wheel or a finger on a phone) doesn't get stuck zooming the
    # map; use the +/- buttons or pinch to zoom.
    deck = pdk.Deck(layers=layers, initial_view_state=view, tooltip={"text": "{label}"}, map_style="light",
                    views=[pdk.View("MapView", controller={"scrollZoom": False, "dragPan": True,
                                                           "touchZoom": True, "doubleClickZoom": True})])
    st.pydeck_chart(deck, height=380)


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
    c1, c2 = st.columns([1, 3])
    home_zip = c1.text_input("ZIP code", value=setting("zip"), max_chars=5)
    addr = c2.text_input("Street address (optional, for more accurate distances)",
                         value=(home or {}).get("street", ""))
    if st.button("Save home") and home_zip.strip():
        err = save_home(addr, home_zip)
        if err:
            st.error(err)
        else:
            st.session_state.pop("plan_result", None)
            st.rerun()
    if home:
        st.caption(f"Saved: {home['address']} ({home['lat']:.4f}, {home['lon']:.4f})")

    st.divider()
    st.subheader("Add stores")
    c1, c2 = st.columns([1, 3])
    zip_code = c1.text_input("Search near ZIP", value=setting("zip"), max_chars=5, key="store_search_zip")
    c2.caption("Defaults to your home ZIP. Change it to find stores somewhere else.")
    t1, t2, t3 = st.tabs(["QFC / Fred Meyer", "Other nearby stores", "Add by address"])
    with t1:
        client = kroger_client()
        if not client:
            st.info("Add `KROGER_CLIENT_ID` and `KROGER_CLIENT_SECRET` (to `.env`, or the app's Secrets when hosted) to search QFC and Fred Meyer "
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
        if not home and not zip_code:
            st.info("Enter a ZIP code first.")
        else:
            radius = st.slider("Radius (miles)", 1, 25, 5, key="osm_radius")
            if st.button("Search nearby stores"):
                try:
                    center = search_center(zip_code)
                    if not center:
                        raise requests.RequestException("Couldn't find that ZIP code.")
                    st.session_state.osm_stores = geo.find_grocery_stores(*center, radius)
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
            "id": None,  # hidden, but still returned so Save knows which row is which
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


    render_discounts(stores)


def _number(v) -> float:
    return 0.0 if v is None or pd.isna(v) else float(v)


def render_discounts(stores):
    st.divider()
    st.subheader("Your discounts")
    st.caption("Percent off everything at a chain, such as an employee or student discount. Enter your final total "
               "percent. If the store's own brand gets a different percent, name the brand and enter that too, then "
               "mark which items are that brand on the Prices tab. Discounts come off after item coupons and "
               "don't apply to delivery.")
    chains = defaultdict(list)
    for s in stores:
        chains[(s["chain"] or s["name"]).strip().lower()].append(s)

    def label(key):
        pct = max(s["discount_pct"] for s in chains[key])
        name = (chains[key][0]["chain"] or chains[key][0]["name"]).strip()
        return f"{name} · {pct:g}% off" if pct else name

    key = st.selectbox("Chain", sorted(chains), format_func=label, key="discount_chain")
    group = chains[key]
    with st.form(f"discount_form_{key}"):
        c = st.columns(3)
        pct = c[0].number_input("% off everything", 0.0, 100.0, float(max(s["discount_pct"] for s in group)), 1.0,
                                format="%g", key=f"disc_pct_{key}")
        brand = c[1].text_input("Store brand (optional)", next((s["brand_name"] for s in group if s["brand_name"]), ""),
                                placeholder="Signature Select", key=f"disc_brand_{key}")
        brand_pct = c[2].number_input("% off that brand", 0.0, 100.0,
                                      float(max(s["brand_discount_pct"] for s in group)), 1.0, format="%g",
                                      key=f"disc_brand_pct_{key}")
        if st.form_submit_button("Save discounts", type="primary"):
            for s in group:
                db.update_store(s["id"], discount_pct=pct, brand_name=brand.strip() or None,
                                brand_discount_pct=brand_pct)
            st.session_state.pop("plan_result", None)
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
    if client and any(autoprice.family(s["chain"]) or s["kroger_location_id"] for s in stores):
        st.subheader("Automatic prices")
        st.caption("Finds each list item at your QFC and Fred Meyer stores and fills in the price. Prices you typed "
                   "and products you picked yourself are kept. This happens by itself when you open the app, change your "
                   "list or add a store, and once a day; tap the button to refresh everything now.")
        missing = [s["name"] for s in stores if autoprice.family(s["chain"]) and not s["kroger_location_id"]]
        if missing and db.get_setting("kroger_link_tried"):
            st.warning("Not in Kroger's store list, so their prices can't be pulled: " + ", ".join(missing)
                       + ". Add them from Stores → QFC / Fred Meyer instead.")
        auto_price_button("prices")
        render_auto_report()
        if kroger_stores:
            with st.expander("Choose a product yourself"):
                render_kroger_lookup(client, kroger_stores, items)
        st.divider()

    st.subheader("Price grid")
    st.caption("Enter the price for one of each item; it's saved as you go. Leave blank if the store doesn't carry it. A price "
               "you clear stays blank until you tap *Pull all prices*. "
               "Use the sale price if it's on sale; put digital coupons on the Coupons tab. Enter shelf prices: "
               "any discount you set on the Stores tab comes off automatically.")
    cols = {store_label(s): s["id"] for s in stores}
    # The grid starts from the same numbers until they change elsewhere, so typing keeps its place.
    shows = (st.session_state.get("price_version", 0), items, cols)
    if st.session_state.get("price_grid_shows") != shows:
        existing = {(p["store_id"], p["item"]): p["price"] for p in db.get_prices()}
        grid = pd.DataFrame({"item": items})
        for label, sid in cols.items():
            grid[label] = pd.Series([existing.get((sid, it)) for it in items], dtype="float64")
        st.session_state.update(price_grid_shows=shows, price_grid=grid, price_grid_saved={},
                                price_grid_n=st.session_state.get("price_grid_n", 0) + 1)
    key = f"price_grid_{st.session_state.price_grid_n}"

    def save():
        if save_grid_edits(st.session_state[key]["edited_rows"], st.session_state.price_grid_saved, items, cols):
            st.session_state.pop("plan_result", None)
            st.toast("Price saved.")
    st.data_editor(
        st.session_state.price_grid, hide_index=True, key=key, disabled=["item"], on_change=save,
        column_config={label: st.column_config.NumberColumn(label, format="$%.2f", min_value=0) for label in cols},
    )

    render_discount_types(stores)

    with st.expander("Price details"):
        names = {s["id"]: s["name"] for s in db.list_stores()}
        rows = [{"Store": names.get(p["store_id"]), "Item": p["item"], "Price": p["price"],
                 "Regular": p["regular_price"], "Product": p["product"], "Source": p["source"],
                 "Updated": p["updated_at"]} for p in db.get_prices()]
        st.dataframe(pd.DataFrame(rows), hide_index=True)


def link_kroger_stores(client, force: bool, place):
    """QFC / Fred Meyer stores added by address need Kroger's store number before prices can be pulled."""
    stores = [s for s in db.list_stores() if not s["kroger_location_id"] and autoprice.family(s["chain"])]
    if not stores or (not force and db.get_setting("kroger_link_tried") == coupons.today()):
        return
    try:
        found = autoprice.link(db.list_stores(), client.find_locations(setting("zip"), 25, 200))
    except (KrogerError, requests.RequestException) as e:
        place.warning(f"Couldn't match your QFC / Fred Meyer stores to Kroger's list: {e}")
        return
    for sid, location in found.items():
        db.update_store(sid, kroger_location_id=location)
    db.set_setting("kroger_link_tried", coupons.today())


def pull_prices(force: bool, place=None) -> bool:
    """Fill in Kroger prices for the list. Returns True if anything was looked up."""
    client = kroger_client()
    items = [r["item"] for r in db.get_shopping_list()]
    if not client or not items:
        return False
    link_kroger_stores(client, force, place or st)
    stores = [s for s in db.list_stores(enabled_only=True) if s["kroger_location_id"]]
    if not stores:
        return False
    tried = db.get_setting("auto_tried", {}) or {}
    bar, rows = (place or st).empty(), []

    def found(done, r):  # saved one by one: tapping something else meanwhile stops this
        rows.append(r)
        if "price" in r:
            db.upsert_price(r["store_id"], r["item"], r["price"], regular_price=r["regular_price"],
                            product=r["product"], product_id=r["product_id"], source=r["source"])
        bar.progress(done, "Getting QFC / Fred Meyer prices…")
    try:
        bar.progress(0.0, "Getting QFC / Fred Meyer prices…")
        autoprice.pull(client, stores, items, db.get_prices(), tried, force, found)
    except (KrogerError, requests.RequestException) as e:
        bar.empty()
        (place or st).warning(f"Couldn't update QFC / Fred Meyer prices: {e}")
        return False
    finally:
        if rows:
            now = datetime.now().isoformat(timespec="seconds")
            wanted = {f"{s['id']}|{it}" for s in stores for it in items}
            tried = {k: v for k, v in tried.items() if k in wanted}
            tried.update({f"{r['store_id']}|{r['item']}": now for r in rows if r["status"] == "none"})
            db.set_setting("auto_tried", tried)
            before = {} if force else {(r["store_id"], r["item"]): r for r in st.session_state.get("auto_report", [])}
            before.update({(r["store_id"], r["item"]): r for r in rows})
            st.session_state.auto_report = [r for r in before.values() if f"{r['store_id']}|{r['item']}" in wanted]
            st.session_state.price_version = st.session_state.get("price_version", 0) + 1
            if any("price" in r for r in rows):
                st.session_state.pop("plan_result", None)
    bar.empty()
    return bool(rows)


def auto_pull(place):
    """Keep QFC / Fred Meyer prices filled in without a tap. Tried once for each list, set of stores and day."""
    now = (coupons.today(), [r["item"] for r in db.get_shopping_list()],
           [s["id"] for s in db.list_stores(enabled_only=True)])
    if st.session_state.get("auto_pulled") == now:
        return
    pulled = pull_prices(force=False, place=place)
    st.session_state.auto_pulled = now
    if pulled:
        st.rerun()


def auto_price_button(where: str):
    client = kroger_client()
    if not client or not any(s["kroger_location_id"] or autoprice.family(s["chain"])
                             for s in db.list_stores(enabled_only=True)):
        return
    if st.button("Pull all prices", type="primary", key=f"auto_prices_{where}") and pull_prices(force=True):
        st.rerun()


def render_auto_report():
    rows = st.session_state.get("auto_report")
    if not rows:
        return
    names = {s["id"]: s["name"] for s in db.list_stores()}
    filled = [r for r in rows if "price" in r]
    st.success(f"Filled {len(filled)} of {len(rows)} prices.")
    errors = sum(r["status"] == "error" for r in rows)
    if errors:
        st.warning(f"{errors} lookup{'s' * (errors != 1)} failed. Tap **Pull all prices** again to retry.")
    notes = {"same size": "", "refreshed": "your pick", "converted": "⚠️ other size, converted",
             "no size": "⚠️ no size in item name", "none": "❌ no match", "error": "❌ lookup failed"}
    order = ["none", "error", "converted", "no size", "same size", "refreshed"]
    table = pd.DataFrame([{"Item": r["item"], "Price": f"${r['price']:.2f}" if "price" in r else "",
                           "Check": notes[r["status"]], "Product": r.get("product") or "",
                           "Store": names.get(r["store_id"], "")}
                          for r in sorted(rows, key=lambda r: (order.index(r["status"]), r["item"]))])
    st.caption("Check that the products are what you'd buy. To change one, use *Choose a product yourself* or type "
               "the price in the grid.")
    st.dataframe(table, hide_index=True, column_config={"Product": st.column_config.TextColumn(width="large")})


def render_discount_types(stores):
    stores = [s for s in stores if s["discount_pct"] or s["brand_discount_pct"]]
    if not stores:
        return
    st.divider()
    st.subheader("Which discount each item gets")
    by_id = {s["id"]: s for s in stores}
    sid = st.selectbox("Store", list(by_id), format_func=lambda i: store_label(by_id[i]), key="disc_store")
    s = by_id[sid]
    brand = s["brand_name"] or "Store brand"
    labels = {"normal": f"Normal ({s['discount_pct']:g}%)", "none": "No discount"}
    if s["brand_discount_pct"]:
        labels["brand"] = f"{brand} ({s['brand_discount_pct']:g}%)"
    wanted = {r["item"] for r in db.get_shopping_list()}
    rows = [{"item": p["item"], "price": p["price"], "discount": labels.get(p["discount_type"], labels["normal"])}
            for p in db.get_prices() if p["store_id"] == sid and p["item"] in wanted]
    if not rows:
        st.caption("Save some prices for this store first.")
        return
    st.caption("Pick *No discount* for things the discount doesn't cover.")
    edited = st.data_editor(
        pd.DataFrame(rows), hide_index=True, disabled=["item", "price"],
        key=f"disc_types_{sid}_{st.session_state.get('disc_types_version', 0)}",
        column_config={
            "item": st.column_config.TextColumn("Item"),
            "price": st.column_config.NumberColumn("Shelf", format="$%.2f"),
            "discount": st.column_config.SelectboxColumn("Discount", options=list(labels.values()), required=True),
        },
    )
    if st.button("Save item discounts", type="primary"):
        kinds = {v: k for k, v in labels.items()}
        db.set_discount_types(sid, {r["item"]: kinds[r["discount"]] for r in edited.to_dict("records")})
        st.session_state.disc_types_version = st.session_state.get("disc_types_version", 0) + 1
        st.session_state.pop("plan_result", None)
        st.rerun()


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
            st.session_state.price_version = st.session_state.get("price_version", 0) + 1
            st.session_state.pop("plan_result", None)
            st.rerun()


# =====================================================================
# Coupons
# =====================================================================
OFF_DOLLARS, OFF_PERCENT = "$ off", "% off"


def render_coupons():
    stores = db.list_stores()
    if not stores:
        st.info("Add stores first.")
        return
    saved = db.list_coupons()
    by_id = {s["id"]: s for s in stores}
    counts = {sid: sum(c["store_id"] == sid for c in saved) for sid in by_id}
    sid = st.selectbox("Store", list(by_id), key="coupon_store",
                       format_func=lambda i: f"{store_label(by_id[i])} · {counts[i]} coupon{'s' * (counts[i] != 1)}")
    if message := st.session_state.pop("coupon_message", None):
        st.success(message)

    items = [coupons.WHOLE] + [r["item"] for r in db.get_shopping_list()]
    mine = [c for c in saved if c["store_id"] == sid]
    # Keep coupons for items that aren't on this week's list.
    items += sorted({c["item"] for c in mine if c["item"]} - set(items))
    rows = [{"item": c["item"] or coupons.WHOLE, "amount": c["amount"],
             "kind": OFF_PERCENT if c["percent"] else OFF_DOLLARS, "min_spend": c["min_spend"],
             "description": c["description"], "expires": c["expires"], "source": c["source"]} for c in mine]
    expired = sum(1 for c in mine if c["expires"] and str(c["expires"]) < coupons.today())
    st.caption("Leave Item as *(whole order)* for things like \"$10 off $75\". Expiry is YYYY-MM-DD; expired coupons "
               "are ignored." + (f" {expired} here {'has' if expired == 1 else 'have'} expired." if expired else ""))
    edited = st.data_editor(
        pd.DataFrame(rows, columns=["item", "amount", "kind", "min_spend", "description", "expires", "source"]),
        num_rows="dynamic", hide_index=True,
        key=f"coupon_editor_{sid}_{st.session_state.get('coupon_version', 0)}",
        column_config={
            "item": st.column_config.SelectboxColumn("Item", options=items, default=coupons.WHOLE),
            "amount": st.column_config.NumberColumn("Amount", min_value=0, required=True),
            "kind": st.column_config.SelectboxColumn("Type", options=[OFF_DOLLARS, OFF_PERCENT], default=OFF_DOLLARS),
            "min_spend": st.column_config.NumberColumn("Min spend", format="$%.2f", min_value=0, default=0),
            "description": st.column_config.TextColumn("Note"),
            "expires": st.column_config.TextColumn("Expires"),
            "source": None,
        },
    )
    if st.button("Save coupons", type="primary"):
        out = []
        for r in edited.to_dict("records"):
            if pd.isna(r.get("amount")):
                continue
            expires = r["expires"].strip() if isinstance(r.get("expires"), str) else ""
            if expires and not coupons.parse_date(expires):
                st.error(f"Couldn't read the expiry date \"{expires}\". Use YYYY-MM-DD. Nothing was saved.")
                return
            item = r.get("item")
            out.append({
                "item": item if isinstance(item, str) and item != coupons.WHOLE else None,
                "amount": float(r["amount"]),
                "percent": r.get("kind") == OFF_PERCENT,
                "min_spend": _number(r.get("min_spend")),
                "description": r["description"] if isinstance(r.get("description"), str) else None,
                "expires": coupons.parse_date(expires),
                "source": r["source"] if isinstance(r.get("source"), str) else None,
            })
        db.save_store_coupons(sid, out)
        _coupons_changed(f"Saved {len(out)} coupon{'s' * (len(out) != 1)} for {by_id[sid]['name']}.")

    render_bot_coupons(by_id, sid, mine)
    st.divider()
    render_coupon_import(by_id, sid)


def _coupons_changed(message: str):
    st.session_state.coupon_message = message
    st.session_state.coupon_version = st.session_state.get("coupon_version", 0) + 1
    st.session_state.pop("plan_result", None)
    st.rerun()


@st.cache_data(ttl=600, show_spinner=False)
def bot_file(path: str):
    return cloud.fetch(path)


def render_bot_coupons(by_id, sid, mine):
    """Coupons the clipper bot has on your account, if it sends a list for this chain."""
    path = coupons.BOT_FILES.get((by_id[sid]["chain"] or "").strip().lower())
    if not path or not cloud.enabled():
        return
    st.divider()
    with st.container(horizontal=True, vertical_alignment="center"):
        st.subheader("Clipped by your bot")
        if st.button("Check again", key=f"bot_refresh_{sid}"):
            bot_file.clear()
    auto = st.toggle("Use matching coupons automatically", value=bool(setting("auto_coupons")), key="auto_coupons_on",
                     help="Each plan reads the bot's latest list and uses plain coupons that match your list.")
    if auto != bool(setting("auto_coupons")):
        db.set_setting("auto_coupons", auto)
        st.session_state.pop("plan_result", None)
    skipped_keys = db.get_setting("skip_coupons", []) or []
    if auto and skipped_keys and st.button(f"Use the {len(skipped_keys)} you turned off again"):
        db.set_setting("skip_coupons", [])
        st.session_state.pop("plan_result", None)
        st.rerun()
    try:
        data = bot_file(path)
        if not data:
            st.caption("Your bot hasn't sent a coupon list yet.")
            return
        found, skipped = coupons.parse(path, data)
        special = coupons.specials(path, data)
    except (requests.RequestException, ValueError):
        st.warning("Couldn't read your bot's coupon list right now.")
        return
    age = coupons.exported_age_days(data)
    if age is None or age > coupons.STALE_DAYS:
        st.warning("This list is " + (f"{age:.0f} days old" if age else "undated")
                   + ", so some coupons may be gone. Check that the bot is still running.")
    else:
        st.caption("Updated " + ("today." if age < 1 else f"{age:.0f} day{'s' * (round(age) != 1)} ago."))

    # Coupons added from the bot that have since been used or have dropped off the account.
    current = {coupons.same_deal(c) for c in found}
    gone = [c for c in mine if c["source"] == "bot" and coupons.same_deal(c) not in current]
    if gone and age is not None and age <= coupons.STALE_DAYS:
        st.warning(f"{len(gone)} coupon{'s' * (len(gone) != 1)} you added from the bot "
                   f"{'is' if len(gone) == 1 else 'are'} no longer on your account (used or expired): "
                   + "; ".join(c["description"] or "unnamed" for c in gone[:5]) + ("…" if len(gone) > 5 else ""))
        if st.button("Remove them", key=f"bot_gone_{sid}"):
            deals = {coupons.same_deal(c) for c in gone}
            chain = {sid, *same_chain(by_id, sid)}
            db.delete_coupons([c["id"] for c in db.list_coupons() if c["source"] == "bot" and c["store_id"] in chain
                               and coupons.same_deal(c) in deals])
            _coupons_changed("Removed the used and expired coupons.")

    have = {coupons.same_deal(c) for c in mine}
    new = [c for c in found if coupons.same_deal(c) not in have]
    if len(new) < len(found):
        st.caption(f"{len(found) - len(new)} already added.")
    if auto:
        st.caption("Plain item coupons below are already used when you plan. Tick only ones with extra terms "
                   "(⚠️), whole-order deals, or ones it missed.")
        matched = autocoupon.choose_specials(special, [r["item"] for r in db.get_shopping_list()], set(skipped_keys))
        if matched:
            with st.expander(f"Special prices for your list ({len(matched)})"):
                st.caption("Plans use these when they beat the regular price. ⚠️ means check the size.")
                st.dataframe(pd.DataFrame([{"Item": s["item"], "Price": autocoupon.special_label(s),
                                            "Coupon": ("⚠️ " if s["check"] else "") + s["description"],
                                            "Expires": s["expires"]} for s in matched]), hide_index=True)
    review_coupons(by_id, sid, new, skipped - (len(special) if auto else 0), f"bot_{st.session_state.get('coupon_version', 0)}", source="bot")


def same_chain(by_id, sid) -> list[int]:
    chain = (by_id[sid]["chain"] or "").strip().lower()
    return [i for i, s in by_id.items() if i != sid and chain and (s["chain"] or "").strip().lower() == chain]


def render_coupon_import(by_id, sid):
    store = by_id[sid]
    st.subheader(f"Import coupons for {store['name']}")
    st.caption("Upload a CSV or JSON list of clipped coupons. The file itself isn't saved, only the coupons you tick.")
    file = st.file_uploader("Coupon file", type=["csv", "json"],
                            key=f"coupon_file_{sid}_{st.session_state.get('coupon_version', 0)}")
    if not file:
        return
    try:
        found, skipped = coupons.parse(file.name, file.getvalue())
    except ValueError as e:
        st.error(str(e))
        return
    review_coupons(by_id, sid, found, skipped, file.file_id)


def review_coupons(by_id, sid, found, skipped, key, source=None):
    """Match coupons to the shopping list and let the user tick the ones to use."""
    store = by_id[sid]
    today = coupons.today()
    live = [c for c in found if not c["expires"] or c["expires"] >= today]
    list_items = [r["item"] for r in db.get_shopping_list()]
    for c in live:
        c["item"] = coupons.match_item(c["description"], list_items) or (coupons.WHOLE if c["whole_order"] else None)
    matched = [c for c in live if c["item"]]
    parts = [f"**{len(matched)}** of {len(live)} current coupons match your shopping list."]
    if len(found) > len(live):
        parts.append(f"{len(found) - len(live)} expired.")
    if skipped:
        parts.append(f"{skipped} skipped (not a simple $ or % off).")
    st.markdown(" ".join(parts))

    show_all = len(live) > len(matched) and st.toggle("Show the ones that don't match too", key=f"coupon_all_{sid}_{source}")
    shown = live if show_all else matched
    if not shown:
        return
    st.caption("Tick the coupons for products you'd actually buy, and fix the item if the match is wrong. "
               "⚠️ means it has extra terms, such as buying two, which the plan can't check.")
    def deal(c):
        off = f"{c['amount']:g}% off" if c["percent"] else f"${c['amount']:.2f} off"
        return off + (f" ${c['min_spend']:g}" if c["min_spend"] else "")

    # Name and deal first, so they're visible next to the checkbox on a phone.
    table = pd.DataFrame([{"add": False, "description": ("⚠️ " if c["conditional"] else "") + c["description"],
                           "deal": deal(c), "item": c["item"], "expires": c["expires"]} for c in shown])
    edited = st.data_editor(
        table, hide_index=True, key=f"coupon_pick_{sid}_{key}_{bool(show_all)}",
        disabled=["description", "deal", "expires"],
        column_config={
            "add": st.column_config.CheckboxColumn("Add", width=70),
            "description": st.column_config.TextColumn("Coupon", width=170),
            "deal": st.column_config.TextColumn("Deal", width=100),
            "item": st.column_config.SelectboxColumn("Item", options=[coupons.WHOLE] + list_items),
            "expires": st.column_config.TextColumn("Expires"),
        },
    )
    same = same_chain(by_id, sid)
    everywhere = bool(same) and st.checkbox(f"Also add to my other {store['chain']} stores ({len(same)})", value=True,
                                            key=f"coupon_chain_{sid}_{source}")
    if st.button("Add ticked coupons", type="primary", key=f"coupon_add_{sid}_{source}"):
        ticked = [(c, r["item"]) for c, r in zip(shown, edited.to_dict("records")) if r["add"]]
        if not ticked:
            st.warning("Tick at least one coupon first.")
            return
        if any(not isinstance(item, str) for _, item in ticked):
            st.warning("Choose an item for every ticked coupon.")
            return
        out = [{**c, "item": None if item == coupons.WHOLE else item, "source": source} for c, item in ticked]
        targets = [sid] + (same if everywhere else [])
        added = db.add_coupons(targets, out)
        already = len(out) * len(targets) - added
        _coupons_changed(f"Added {added} coupon{'s' * (added != 1)}"
                         + (f" across {len(targets)} stores" if len(targets) > 1 else "")
                         + (f"; {already} already there." if already else "."))


# =====================================================================
# Car & gas
# =====================================================================
def render_car():
    veh = setting("vehicle")
    show_vehicle(veh)
    st.subheader("Find your car")
    car_picker("tab")

    st.divider()
    st.subheader("Fuel price")
    gas_fetch_button((veh or {}).get("fuel", "regular"), "tab")

    with st.form("trip_settings"):
        c = st.columns(3)
        with c[0]:
            gas_price = gas_price_box("Gas price $/gal", "tab")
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
if not setting("setup_complete"):
    render_wizard()
else:
    with st.sidebar:
        sync_status()
        if not on_streamlit_cloud():
            phone_access()
            st.divider()
        st.caption("Change your home, car, stores or keys step by step.")
        if st.button("Run setup again"):
            db.set_setting("setup_complete", False)
            db.set_setting("setup_step", 0)
            st.session_state.pop("wizard_step", None)
            st.rerun()
    st.title("🛒 Grocery Run Optimizer")
    progress = st.empty()
    tabs = st.tabs(["🧭 Plan", "📝 Shopping list", "🏪 Stores", "💲 Prices", "🏷️ Coupons", "🚗 Car & gas"])
    for tab, fn in zip(tabs, [render_plan, render_list, render_stores, render_prices, render_coupons, render_car]):
        with tab:
            fn()
    auto_pull(progress)  # last, so the page can be used meanwhile
