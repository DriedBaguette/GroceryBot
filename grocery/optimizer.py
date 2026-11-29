"""Find the cheapest way to buy a shopping list across stores.

For every combination of up to `max_stores` stores, and every choice of driving to or
ordering delivery from each one, it:
  1. buys each item at the cheapest store in that combination (after item coupons, then any percent
     discount such as an employee discount, which only applies in the store),
  2. applies the best whole-order coupon each store qualifies for,
  3. adds delivery fees, and
  4. adds the cost of the shortest driving loop home -> stores -> home.

Driving loops for every subset are solved exactly with Held-Karp, so at this scale
(about a dozen stores) the answer is exact, except that whole-order coupons are applied
after items are assigned rather than steering which store gets which item.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations, product
from math import ceil, floor

MAX_STORES = 14
INF = float("inf")


@dataclass
class Delivery:
    fee: float = 0.0
    service_pct: float = 0.0  # percent of subtotal
    markup_pct: float = 0.0   # how much more the delivery service charges per item
    tip: float = 0.0
    min_order: float = 0.0


@dataclass
class Coupon:
    amount: float            # dollars off, or percent off
    min_spend: float = 0.0
    percent: bool = False
    info: dict | None = None  # what to show for it, if anything

    def value(self, spend: float) -> float:
        if spend < self.min_spend:
            return 0.0
        return min(spend * self.amount / 100 if self.percent else self.amount, spend)

    def cost(self, qty: float, unit: float | None, markup: float = 1.0) -> tuple[float, int]:
        """Cost of qty items at the regular unit price (None if there isn't one), and packages at a special price."""
        if unit is None:
            return INF, 0
        return unit * qty - self.value(unit * qty), 0


@dataclass
class Special(Coupon):
    """A special price per package, e.g. $7.99 for 3 lb. Whatever it doesn't cover is bought at the regular price."""
    price: float = 0.0
    pack: float = 1.0          # how much of the item one package is
    limit: int | None = None   # packages
    loose: bool = False        # the rest can be bought in any amount (by weight)

    def value(self, spend: float) -> float:
        return 0.0

    def cost(self, qty: float, unit: float | None, markup: float = 1.0) -> tuple[float, int]:
        most = ceil(qty / self.pack - 1e-9)
        best = (INF, 0)
        for k in range(min(most, most if self.limit is None else self.limit) + 1):
            got = k * self.pack
            rest = 0.0 if got >= qty - 1e-9 else qty - (got if self.loose else floor(got + 1e-9))
            if rest and unit is None:
                continue
            best = min(best, (k * self.price * markup + rest * (unit or 0.0), k))
        return best


@dataclass
class Store:
    id: int
    name: str
    prices: dict[str, float]                                          # item -> price per unit
    item_coupons: dict[str, list[Coupon]] = field(default_factory=dict)  # best one is used per line
    order_coupons: list[Coupon] = field(default_factory=list)            # best one is used per order
    delivery: Delivery | None = None
    discounts: dict[str, float] = field(default_factory=dict)            # item -> percent off in store


@dataclass
class TripCosts:
    cost_per_mile: float
    time_value_per_hour: float = 0.0
    minutes_per_stop: float = 10.0


@dataclass
class Line:
    item: str
    qty: float
    unit_price: float
    coupon: float
    cost: float
    discount: float = 0.0
    coupon_info: dict | None = None
    packs: int = 0  # packages bought at a special price


@dataclass
class Visit:
    store_id: int
    name: str
    mode: str  # "drive" or "delivery"
    lines: list[Line]
    subtotal: float
    order_coupon: float
    delivery_cost: float


@dataclass
class Plan:
    total: float
    shelf_cost: float
    coupon_savings: float
    delivery_cost: float
    fuel_cost: float
    time_cost: float
    miles: float
    drive_minutes: float
    route: list[int]  # driven store ids, in visiting order
    visits: list[Visit]
    discount_savings: float = 0.0

    @property
    def summary(self) -> str:
        parts = [v.name + (" (delivery)" if v.mode == "delivery" else "") for v in self.visits]
        return " → ".join(parts)


def _all_tours(edge: list[list[float]], max_size: int) -> dict[int, tuple[float, list[int]]]:
    """Cheapest home->stores->home loop for every subset of stores (Held-Karp).

    edge is (n+1)x(n+1) with index 0 = home. Returns mask -> (cost, store index order).
    """
    n = len(edge) - 1
    full = 1 << n
    dp = [[INF] * n for _ in range(full)]
    parent = [[-1] * n for _ in range(full)]
    for j in range(n):
        dp[1 << j][j] = edge[0][j + 1]
    for mask in range(1, full):
        if mask.bit_count() >= max_size:
            continue
        row = dp[mask]
        for j in range(n):
            cur = row[j]
            if cur == INF:
                continue
            for k in range(n):
                if mask >> k & 1:
                    continue
                nm = mask | 1 << k
                v = cur + edge[j + 1][k + 1]
                if v < dp[nm][k]:
                    dp[nm][k] = v
                    parent[nm][k] = j
    tours: dict[int, tuple[float, list[int]]] = {0: (0.0, [])}
    for mask in range(1, full):
        if mask.bit_count() > max_size:
            continue
        best_j, best = -1, INF
        for j in range(n):
            if mask >> j & 1 and dp[mask][j] < INF:
                v = dp[mask][j] + edge[j + 1][0]
                if v < best:
                    best, best_j = v, j
        if best_j < 0:
            continue
        order, m, j = [], mask, best_j
        while j >= 0:
            order.append(j)
            pj = parent[m][j]
            m ^= 1 << j
            j = pj
        tours[mask] = (best, order[::-1])
    return tours


def optimize(
    items: dict[str, float],
    stores: list[Store],
    miles: list[list[float]],
    minutes: list[list[float]],
    trip: TripCosts,
    max_stores: int = 3,
) -> tuple[list[Plan], list[str]]:
    """Return (plans sorted cheapest first, items no store has a price for).

    miles/minutes are (len(stores)+1) square matrices; index 0 is home, i+1 is stores[i].
    """
    n = len(stores)
    if n > MAX_STORES:
        raise ValueError(f"Too many stores ({n}); enable at most {MAX_STORES}.")
    max_stores = max(1, min(max_stores, n))

    priced = {it for s in stores for it in s.prices}
    for s in stores:  # a special price is enough on its own if it covers everything needed
        priced |= {it for it, cs in s.item_coupons.items() if it in items and any(c.cost(items[it], None)[0] < INF for c in cs)}
    unpriced = sorted(it for it in items if it not in priced)
    need = {it: q for it, q in items.items() if it in priced and q > 0}
    if not need or n == 0:
        return [], unpriced

    per_hour = trip.time_value_per_hour / 60
    edge = [[miles[i][j] * trip.cost_per_mile + minutes[i][j] * per_hour for j in range(n + 1)]
            for i in range(n + 1)]
    tours = _all_tours(edge, max_stores)

    plans: list[Plan] = []
    for size in range(1, max_stores + 1):
        for combo in combinations(range(n), size):
            mode_choices = [("drive", "delivery") if stores[i].delivery else ("drive",) for i in combo]
            for modes in product(*mode_choices):
                plan = _evaluate(dict(zip(combo, modes)), need, stores, tours, miles, minutes, trip)
                if plan:
                    plans.append(plan)
    plans.sort(key=lambda p: p.total)
    return plans, unpriced


def _evaluate(modes, need, stores, tours, miles, minutes, trip) -> Plan | None:
    lines: dict[int, list[Line]] = {i: [] for i in modes}
    for item, qty in need.items():
        best = None
        for i, mode in modes.items():
            s = stores[i]
            p = s.prices.get(item)
            offers = s.item_coupons.get(item, ())
            if p is None and not offers:
                continue
            markup = 1 + s.delivery.markup_pct / 100 if mode == "delivery" else 1.0
            unit = None if p is None else p * markup
            after, packs, used = INF if unit is None else unit * qty, 0, None
            for c in offers:
                price, k = c.cost(qty, unit, markup)
                if price < after - 1e-9:
                    after, packs, used = price, k, c
            if after == INF:
                continue
            if unit is None:
                unit = after / qty  # only known at the special price
            coupon = unit * qty - after
            pct = 0.0 if mode == "delivery" else s.discounts.get(item, 0.0)
            discount = (unit * qty - coupon) * pct / 100
            cost = unit * qty - coupon - discount
            if best is None or cost < best[0] - 1e-9:
                best = (cost, i, unit, coupon, discount, used.info if used else None, packs)
        if best is None:
            return None  # this combination can't supply every item
        lines[best[1]].append(Line(item, qty, best[2], best[3], best[0], best[4], best[5], best[6]))

    visits: list[Visit] = []
    shelf = coupons = discounts = delivery_total = 0.0
    driven_mask = 0
    for i, mode in modes.items():
        if not lines[i]:
            return None  # a store with nothing to buy only adds cost; a smaller plan covers this
        s = stores[i]
        subtotal = sum(ln.cost for ln in lines[i])
        order_coupon = max((c.value(subtotal) for c in s.order_coupons), default=0.0)
        dcost = 0.0
        if mode == "delivery":
            d = s.delivery
            if subtotal < d.min_order:
                return None
            dcost = d.fee + subtotal * d.service_pct / 100 + d.tip
        else:
            driven_mask |= 1 << i
        shelf += sum(ln.unit_price * ln.qty for ln in lines[i])
        coupons += sum(ln.coupon for ln in lines[i]) + order_coupon
        discounts += sum(ln.discount for ln in lines[i])
        delivery_total += dcost
        visits.append(Visit(s.id, s.name, mode, lines[i], subtotal, order_coupon, dcost))

    if driven_mask not in tours:
        return None
    _, order = tours[driven_mask]
    stops = [0] + [j + 1 for j in order] + [0] if order else [0]
    trip_miles = sum(miles[a][b] for a, b in zip(stops, stops[1:]))
    trip_minutes = sum(minutes[a][b] for a, b in zip(stops, stops[1:]))
    fuel = trip_miles * trip.cost_per_mile
    time_cost = (trip_minutes + len(order) * trip.minutes_per_stop) * trip.time_value_per_hour / 60

    rank = {stores[j].id: k for k, j in enumerate(order)}
    visits.sort(key=lambda v: (v.mode != "drive", rank.get(v.store_id, 0)))
    total = shelf - coupons - discounts + delivery_total + fuel + time_cost
    return Plan(
        total=round(total, 2),
        shelf_cost=round(shelf, 2),
        coupon_savings=round(coupons, 2),
        delivery_cost=round(delivery_total, 2),
        fuel_cost=round(fuel, 2),
        time_cost=round(time_cost, 2),
        miles=round(trip_miles, 1),
        drive_minutes=round(trip_minutes),
        route=[stores[j].id for j in order],
        visits=visits,
        discount_savings=round(discounts, 2),
    )
