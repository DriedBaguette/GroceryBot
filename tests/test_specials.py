import json
from datetime import datetime, timezone

import pytest

from grocery import autocoupon, coupons, db
from grocery.optimizer import Coupon, Delivery, Special, Store, TripCosts, optimize
from test_autocoupon import app, bot_list  # noqa: F401

INF = float("inf")


def special(title, offer, desc="", terms="", expires="2099-01-31"):
    data = {"exported_at": datetime.now(timezone.utc).isoformat(), "coupons": [
        {"title": title, "offer": offer, "description": desc, "terms": terms, "expires": expires}]}
    return coupons.specials("x.json", json.dumps(data).encode())


def pick(item, *args, **kw):
    return [(c["pack"], c["check"]) for c in autocoupon.choose_specials(special(*args, **kw), [item], set())]


@pytest.mark.parametrize("offer,price,count", [
    ("$2.99 each", 2.99, 1), ("$2.19", 2.19, 1), ("99¢", 0.99, 1), ("2 for $5.00", 5, 2), ("$1.93 Each", 1.93, 1)])
def test_special_prices_are_read(offer, price, count):
    s, = special("Bread", offer)
    assert (s["price"], s["count"]) == (price, count)


@pytest.mark.parametrize("offer,terms", [
    ("$1.00 each Coca-Cola", ""), ("Earn 4X Points*", ""), ("Buy 1, Get 1 Free", ""), ("$2.99 each", "Must buy 2."),
    ("$1.00 OFF", ""), ("FREE chips", ""), ("$2.99 each", "PICKUP OR DELIVERY ONLY"), ("$0.00", "")])
def test_other_deals_are_not_special_prices(offer, terms):
    assert special("Bread", offer, terms=terms) == []


def test_limits():
    assert special("Nuts", "$1 each", "8-oz. Limit 4.")[0]["limit"] == 4
    assert special("Nuts", "$1", terms="Use up to 5 times per transaction")[0]["limit"] == 5
    assert special("Nuts", "$1 each")[0]["limit"] is None
    assert special("Nuts", "$1", terms="Download and redeem the coupon " + "x" * 170)[0]["limit"] == 1  # cut off


@pytest.mark.parametrize("today,count", [("2026-11-26", 0), ("2026-11-27", 1), ("2026-11-30", 1)])
def test_coupon_clipped_before_it_starts_waits(monkeypatch, today, count):
    monkeypatch.setattr(coupons, "today", lambda: today)
    found = special("Nuts", "$1", terms="redeem the coupon from November 27-December 1 only", expires="2026-12-01")
    assert len(found) == count


QFC = "When You Buy ONE (1) {}, Offer Valid at Select Markets. Use up to 5 times per transaction"


@pytest.mark.parametrize("item,args,expected", [
    ("bread 20oz", ("Sara Bread", "$2.99 each", "20-oz."), [(1.0, "")]),
    ("bread 20oz", ("Oven Bread", "$2.99 each", "16-24-oz."), [(1.0, "check size")]),
    ("bread 20oz", ("Swirl Bread", "$2.99 each", "16-oz."), []),
    ("bread 20oz", ("Keto Bread", "$2.99 each"), []),                                   # size unknown
    ("bread 20oz", ("Garlic Bread or Buns", "$2.99 each", "13-20-oz."), []),
    ("milk 1 gal", ("Lucerne 2% or Fat Free Milk", "$1.99", "Half Gallon. Excludes Whole Milk."), [(0.5, "check size")]),
    ("milk 1 gal", ("", "$1.59", "$1.59 QFC Milk", QFC.format("QFC Milk (Half Gallon), Excludes Chocolate Milk")),
     [(0.5, "check size")]),
    ("milk 1 gal", ("Chocolate Milk", "$1.59", "Half Gallon"), []),
    ("chicken breast lb", ("", "$7.99", "$7.99 Chicken Breast", QFC.format("Skinless Chicken Breast (3 lb)")),
     [(3.0, "check size")]),
    ("pork chops lb", ("Pork Loin Chops", "$2.19", "Per lb. Bone-in."), [(1.0, "")]),
    ("toilet paper 12ct", ("", "$5.99", "Bath Tissue or Wipes", QFC.format("Bath Tissue (6 Mega Rolls) or Wipes (168 ct)")),
     [(0.5, "check size")]),
    ("coffee 12oz", ("Coffee Pods", "$9.99 each", "12-oz."), []),
    ("frozen pizza", ("Red Pizza", "$3.49", "11-23-oz."), [(1.0, "check size")]),
    ("frozen pizza", ("Red Pizza", "$3.49", "Personal size. 5-oz."), []),
    ("rice 12oz", ("Rice", "$3.99 each", "12-oz. and 40-oz."), []),                     # which one?
])
def test_matching(item, args, expected):
    assert pick(item, *args) == expected


def test_turned_off_and_expired():
    found = special("Sara Bread", "$2.99 each", "20-oz.")
    assert not autocoupon.choose_specials(found, ["bread 20oz"], {autocoupon.special_key(found[0])})
    assert not pick("bread 20oz", "Sara Bread", "$2.99 each", "20-oz.", expires="2020-01-01")


@pytest.mark.parametrize("sp,qty,unit,expected", [
    (Special(0, price=3), 4, 4, (12, 4)),
    (Special(0, price=3, limit=2), 4, 4, (14, 2)),                            # the rest at the regular price
    (Special(0, price=3), 4, 2, (8, 0)),                                      # regular is cheaper
    (Special(0, price=8, pack=3, loose=True), 5, 5, (16, 2)),                 # two bags
    (Special(0, price=8, pack=3, loose=True), 5, 3, (14, 1)),                 # one bag and 2 lb
    (Special(0, price=1.5, pack=0.5, limit=5), 3, 4, (10, 4)),                # a fifth half gallon is no use
    (Special(0, price=5, pack=2), 1, 4, (4, 0)),                              # 2 for $5 when one is needed
    (Special(0, price=5, pack=2), 3, None, (10, 2)),
    (Special(0, price=3, limit=2), 3, None, (INF, 0)),                        # can't buy the third
    (Special(0, price=0.5, pack=0.25, loose=True), 2.5, 3, (5, 10)),
    (Special(0, price=3), 1.5, 4, (5, 1)),
])
def test_cost(sp, qty, unit, expected):
    assert sp.cost(qty, unit) == pytest.approx(expected)


def run(store, qty=2):
    d = [[0, 1], [1, 0]]
    return optimize({"bread": qty}, [store], d, d, TripCosts(0, 0, 0), 1)


def test_plan_totals():
    sp = Special(0, info={"x": 1}, price=3)
    plan = run(Store(1, "A", {"bread": 4}, {"bread": [Coupon(0.5), sp]}))[0][0]
    assert (plan.total, plan.coupon_savings, plan.visits[0].lines[0].packs) == (6, 2, 2)
    # No regular price: the special price is the price.
    plans, unpriced = run(Store(1, "A", {}, {"bread": [sp]}))
    assert (plans[0].total, plans[0].coupon_savings, unpriced) == (6, 0, [])
    assert plans[0].visits[0].lines[0].coupon_info == {"x": 1}
    assert run(Store(1, "A", {}, {"bread": [Special(0, price=3, limit=1)]})) == ([], ["bread"])
    assert run(Store(1, "A", {}, {"bread": [Coupon(1)]})) == ([], ["bread"])
    # The delivery markup applies to it too.
    plans, _ = run(Store(1, "A", {"bread": 4}, {"bread": [sp]}, delivery=Delivery(markup_pct=10)))
    assert {p.visits[0].mode: p.total for p in plans} == {"drive": 6, "delivery": 6.6}


def test_labels():
    s, = special("Bread", "$2.99 each")
    assert (autocoupon.special_label(s), autocoupon.special_label(s, 2)) == ("$2.99 each", "buy 2 at $2.99")
    s, = special("Bread", "2 for $5.00")
    assert (autocoupon.special_label(s), autocoupon.special_label(s, 1)) == ("2 for $5.00", "buy 2, 2 for $5.00")
    s, = special("Pork Chops", "$2.19", "Per lb.")
    assert (autocoupon.special_label(s), autocoupon.special_label(s, 10)) == ("$2.19/lb", "2.5 lb at $2.19/lb")


EGGS = ("Lucerne Large Eggs 12 ct", "$2.50 each", "")


def test_plan_uses_special_price_and_it_can_be_turned_off(app):  # noqa: F811
    assert app(bot_list(EGGS)) == "-$1.50"  # the regular price is $4
    assert any("Special prices are for the brand named" in c.value for c in app.at.caption)
    assert app(bot_list(("Lucerne Eggs 12 ct", "$4.50 each", ""))) == "-$0.00"
    found = coupons.specials("x.json", bot_list(EGGS))
    db.set_setting("skip_coupons", [autocoupon.special_key(found[0])])
    assert app(bot_list(EGGS)) == "-$0.00"


def test_item_priced_only_by_a_special_is_planned(app):  # noqa: F811
    db.save_shopping_list([{"item": "eggs 12ct", "qty": 1}, {"item": "bread 20oz", "qty": 2}])
    app(bot_list(("Sara Bread 20 oz", "$2.99 each", "")))
    assert app.at.session_state["plan_result"][0][0].shelf_cost == pytest.approx(9.98)


def test_special_prices_are_listed_on_the_coupons_tab(app):  # noqa: F811
    app(bot_list(EGGS, ("Dog Food", "Earn 4X Points", "")))
    assert any("Special prices for your list (1)" in e.label for e in app.at.expander)
    assert any("1 skipped" in m.value for m in app.at.markdown)


def test_store_with_only_special_prices_is_considered(app):  # noqa: F811
    db.add_store(name="Trader", chain="Trader", lat=47.72, lon=-122.2)
    trader = next(s["id"] for s in db.list_stores() if s["name"] == "Trader")
    db.upsert_price(trader, "bread 20oz", 5)
    db.save_shopping_list([{"item": "bread 20oz", "qty": 1}])  # Safeway has no price for it
    app(bot_list(("Sara Bread 20 oz", "$0.50 each", "")))
    assert app.at.session_state["plan_result"][0][0].visits[0].name == "Safeway"
