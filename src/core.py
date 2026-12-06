"""One-second directional risk estimates and deterministic touch-quote advice."""
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass

UNIT = 10_000  # USD prices use integer units of $0.0001
SEC = 1_000_000_000
HORIZON = SEC
MAX_AGE = 2 * SEC


@dataclass(frozen=True, slots=True)
class Book:
    t: int
    bid: int
    ask: int
    bs: int
    az: int

    @property
    def valid(self):
        return 0 < self.bid < self.ask and min(self.bs, self.az) > 0

    @property
    def mid(self):
        return (self.bid + self.ask) / 2


def cell(b):
    # Ratios allow differences in size units between data providers.
    fraction = b.bs / (b.bs + b.az)
    bucket = min(4, int(fraction * 5))
    spread_bp = (b.ask - b.bid) / b.mid * 10_000
    return f"{bucket}/{int(spread_bp > 1) + int(spread_bp > 3)}"


def samples(books):
    """Decide on the first update in each second. Label with the as-of mid at t+1s."""
    times = [b.t for b in books]
    last = None
    for b in books:
        second = b.t // SEC
        if second == last or times[-1] < b.t + HORIZON:
            continue
        last = second
        j = bisect_right(times, b.t + HORIZON) - 1
        future = books[j]
        if b.valid and future.valid and b.t + HORIZON - future.t <= MAX_AGE:
            yield cell(b), int(future.mid < b.mid), int(future.mid > b.mid)


def fit(rows):
    counts = defaultdict(lambda: [0, 0, 0])
    total = [0, 0, 0]
    for key, down, up in rows:
        for acc in (counts[key], total):
            acc[0] += 1
            acc[1] += down
            acc[2] += up
    if total[0] < 100:
        raise ValueError("Need at least 100 eligible training seconds.")
    return {"cells": dict(counts), "prior": [i / total[0] for i in total[1:]],
            "training_seconds": total[0]}


def probabilities(model, key):
    n, down, up = model["cells"].get(key, [0, 0, 0])
    return [(v + 40 * p) / (n + 40) for v, p in zip((down, up), model["prior"])]


def brier(model, rows):
    return sum(sum((p - y) ** 2 for p, y in zip(probabilities(model, k), (d, u)))
               for k, d, u in rows) / (2 * len(rows))


def advice(b, model, inventory=0, cap=10, mode="adaptive", threshold=0.45):
    if not b.valid:
        return {"bid": None, "ask": None, "reason": ["invalid book"]}
    down, up = probabilities(model, cell(b))
    bid, ask = b.bid, b.ask
    reasons = []
    if mode == "adaptive" and down >= threshold:
        bid = None
        reasons.append("bid paused: downward mid-price risk")
    if mode == "adaptive" and up >= threshold:
        ask = None
        reasons.append("ask paused: upward mid-price risk")
    soft = max(1, (cap + 1) // 2) if mode != "fixed" else cap
    if inventory >= soft:
        bid = None
        reasons.append("bid paused: long inventory")
    if inventory <= -soft:
        ask = None
        reasons.append("ask paused: short inventory")
    return {"bid": bid, "ask": ask, "p_down_1s": round(down, 4),
            "p_up_1s": round(up, 4), "reason": reasons or ["join both displayed sides"]}
