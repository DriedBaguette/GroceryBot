import itertools

import pytest

from grocery.optimizer import Coupon, Delivery, Store, TripCosts, _all_tours, optimize


def line_matrix(positions):
    """Home at 0 on a straight road; stores at the given mile markers. 30 mph."""
    pts = [0.0] + positions
    miles = [[abs(a - b) for b in pts] for a in pts]
    minutes = [[m * 2 for m in row] for row in miles]
    return miles, minutes


def test_single_store_when_split_not_worth_the_drive():
    a = Store(1, "A", {"milk": 4.0, "eggs": 5.0})
    b = Store(2, "B", {"milk": 3.9, "eggs": 4.9})  # 20 cents cheaper but 10 miles further
    miles, minutes = line_matrix([1, 11])
    plans, unpriced = optimize({"milk": 1, "eggs": 1}, [a, b], miles, minutes, TripCosts(0.20))
    best = plans[0]
    assert unpriced == []
    assert best.route == [1]
    assert best.total == pytest.approx(9.0 + 2 * 0.20)


def test_splits_when_savings_beat_fuel():
    a = Store(1, "A", {"milk": 4.0, "steak": 30.0})
    b = Store(2, "B", {"milk": 4.0, "steak": 20.0})
    miles, minutes = line_matrix([1, 2])
    plans, _ = optimize({"milk": 1, "steak": 1}, [a, b], miles, minutes, TripCosts(0.20))
    best = plans[0]
    assert {v.store_id for v in best.visits} <= {1, 2}
    steak_store = next(v.store_id for v in best.visits for ln in v.lines if ln.item == "steak")
    assert steak_store == 2
    assert best.miles == pytest.approx(4.0)


def test_item_and_order_coupons():
    a = Store(1, "A", {"milk": 4.0, "cereal": 5.0}, item_coupons={"cereal": [Coupon(2.0)]},
              order_coupons=[Coupon(5.0, 100.0), Coupon(1.0, 5.0)])
    miles, minutes = line_matrix([1])
    plans, _ = optimize({"milk": 1, "cereal": 1}, [a], miles, minutes, TripCosts(0.0))
    best = plans[0]
    # 9.00 shelf, -2 cereal coupon -> 7.00 subtotal, qualifies for $1 off $5 (not $5 off $100)
    assert best.coupon_savings == pytest.approx(3.0)
    assert best.total == pytest.approx(6.0)


def test_delivery_beats_long_drive():
    far = Store(1, "Far", {"milk": 4.0}, delivery=Delivery(fee=3.0, markup_pct=10))
    miles, minutes = line_matrix([30])
    plans, _ = optimize({"milk": 1}, [far], miles, minutes, TripCosts(0.25))
    best = plans[0]
    assert best.visits[0].mode == "delivery"
    assert best.total == pytest.approx(4.4 + 3.0)


def test_delivery_min_order_respected():
    s = Store(1, "S", {"milk": 4.0}, delivery=Delivery(fee=0, min_order=35))
    miles, minutes = line_matrix([30])
    plans, _ = optimize({"milk": 1}, [s], miles, minutes, TripCosts(0.25))
    assert all(v.mode == "drive" for p in plans for v in p.visits)


def test_unpriced_items_reported_and_skipped():
    s = Store(1, "S", {"milk": 4.0})
    miles, minutes = line_matrix([1])
    plans, unpriced = optimize({"milk": 1, "saffron": 1}, [s], miles, minutes, TripCosts(0.1))
    assert unpriced == ["saffron"]
    assert plans[0].total == pytest.approx(4.2)


def test_time_value_adds_cost():
    s = Store(1, "S", {"milk": 4.0})
    miles, minutes = line_matrix([5])  # 10 miles, 20 minutes round trip
    plans, _ = optimize({"milk": 1}, [s], miles, minutes,
                        TripCosts(0.0, time_value_per_hour=30, minutes_per_stop=10))
    assert plans[0].time_cost == pytest.approx(15.0)


def test_parse_list_text():
    from grocery.ui import list_to_text, parse_list_text
    rows = parse_list_text("milk 1 gal x2\n\n- eggs 12ct\nbananas lb X3.5\n")
    assert rows == [{"item": "milk 1 gal", "qty": 2.0}, {"item": "eggs 12ct", "qty": 1.0},
                    {"item": "bananas lb", "qty": 3.5}]
    assert parse_list_text(list_to_text(rows)) == rows


def test_held_karp_matches_brute_force():
    import random
    rnd = random.Random(1)
    n = 6
    pts = [(rnd.random() * 10, rnd.random() * 10) for _ in range(n + 1)]
    edge = [[((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5 for b in pts] for a in pts]
    tours = _all_tours(edge, n)
    for mask in range(1, 1 << n):
        idx = [j for j in range(n) if mask >> j & 1]
        brute = min(
            sum(edge[a][b] for a, b in zip([0] + [p + 1 for p in perm], [p + 1 for p in perm] + [0]))
            for perm in itertools.permutations(idx)
        )
        assert tours[mask][0] == pytest.approx(brute)
