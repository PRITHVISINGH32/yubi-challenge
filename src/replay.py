"""Replay an official, unmodified LOBSTER sample ZIP. No broker connection."""
import argparse
import csv
import hashlib
import io
import json
import zipfile
from bisect import bisect_right
from dataclasses import dataclass
from decimal import Decimal
from itertools import zip_longest
from pathlib import Path

try:
    from src.core import Book, SEC, UNIT, advice, brier, cell, fit, samples
except ImportError:
    from core import Book, SEC, UNIT, advice, brier, cell, fit, samples


def load(path):
    books, tape = [], []
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        (msg,) = [n for n in names if "_message_" in n and n.endswith(".csv")]
        book = msg.replace("_message_", "_orderbook_")
        with z.open(msg) as m, z.open(book) as b:
            for event, row in zip_longest(csv.reader(io.TextIOWrapper(m)), csv.reader(io.TextIOWrapper(b))):
                if event is None or row is None:
                    raise ValueError("Mismatched message and snapshot counts")
                t = int(Decimal(event[0]) * SEC)
                typ, size, price, resting = map(int, (event[1], event[3], event[4], event[5]))
                ask, az, bid, bs = map(int, row[:4])
                snap = Book(t, bid, ask, bs, az)
                if typ == 7 or not snap.valid or (books and t < books[-1].t):
                    raise ValueError("Halt, invalid book or unordered event: split/clean this session first")
                books.append(snap)
                tape.append((resting, price, size) if typ == 4 else None)
    return books, tape


def execution_edges(books, tape, fee):
    """Mean one-second net markout conditional on a public, visible at-touch execution."""
    times = [b.t for b in books]
    totals = {}
    side_totals = {1: [0, 0.0], -1: [0, 0.0]}
    for i in range(1, len(books)):
        trade = tape[i]
        if trade is None:
            continue
        resting, price, _ = trade
        before = books[i - 1]
        if price != (before.bid if resting == 1 else before.ask):
            continue
        horizon = times[i] + SEC
        if horizon > times[-1]:
            break
        future = books[bisect_right(times, horizon) - 1]
        if horizon - future.t > 2 * SEC:
            continue
        edge = resting * (future.mid - price) / UNIT - fee
        group = totals.setdefault((cell(before), resting), [0, 0.0])
        for acc in (group, side_totals[resting]):
            acc[0] += 1
            acc[1] += edge
    result = {}
    for key, (n, total) in totals.items():
        count, summed = side_totals[key[1]]
        result[key] = (total + 100 * summed / count) / (n + 100)
    return result


@dataclass
class Order:
    price: int
    ahead: int
    remaining: int


def simulate(books, tape, model, mode, lag_ms, fee, cap, clip, threshold, queue_scale, edges):
    # Independent side state. A request already in transit arrives before any replacement.
    active = {1: None, -1: None}
    pending = {}
    times = [b.t for b in books]
    cash = inv = peak = dd = maximum = 0
    fills = []
    last_decision = -1
    for i in range(1, len(books)):
        b, prev = books[i], books[i - 1]
        for side, (due, target) in list(pending.items()):
            if due > b.t:
                continue
            touch = prev.bid if side == 1 else prev.ask
            depth = prev.bs if side == 1 else prev.az
            room = cap - side * inv
            # A stale submission is rejected if it can no longer join the touch.
            active[side] = (Order(target, int(depth * queue_scale), min(clip, room))
                            if target == touch and room > 0 else None)
            del pending[side]
        if tape[i]:
            side, px, size = tape[i]
            order = active.get(side)
            if order and order.price == px:
                qty = min(order.remaining, max(0, size - order.ahead))
                order.ahead = max(0, order.ahead - size)
                if qty:
                    inv += side * qty
                    cash -= side * qty * px + qty * fee * UNIT
                    order.remaining -= qty
                    fills.append((b.t, side, px, qty))
                    if order.remaining == 0:
                        active[side] = None
        assert abs(inv) <= cap
        maximum = max(maximum, abs(inv))
        value = (cash + inv * b.mid) / UNIT
        peak = max(peak, value)
        dd = max(dd, peak - value)
        if last_decision >= 0 and b.t - last_decision < 100_000_000:
            continue
        last_decision = b.t
        action = advice(b, model, inv, cap, mode, threshold)
        if mode == "execution_filtered":
            for side, name in ((1, "bid"), (-1, "ask")):
                if edges.get((cell(b), side), 0) <= 0:
                    action[name] = None
        for side, target in ((1, action["bid"]), (-1, action["ask"])):
            old = active[side]
            if side not in pending and (old.price if old else None) != target:
                pending[side] = (b.t + lag_ms * 1_000_000, target)
    # Exit remaining position across the terminal spread plus a per-share fee.
    end = books[-1]
    pnl = (cash + inv * (end.bid if inv >= 0 else end.ask)) / UNIT - abs(inv) * fee
    dd = max(dd, peak - pnl)
    dollars = eligible = 0
    for t, side, px, qty in fills:
        horizon = t + SEC
        j = bisect_right(times, horizon) - 1
        if horizon <= times[-1] and horizon - times[j] <= 2 * SEC:
            dollars += qty * (side * (books[j].mid - px) / UNIT - fee)
            eligible += qty
    return {"fill_events": len(fills), "shares_filled": sum(f[3] for f in fills),
            "net_pnl_usd": round(pnl, 4), "max_drawdown_usd": round(dd, 4),
            "peak_abs_inventory": maximum, "pre_liquidation_inventory": inv,
            "marked_shares_1s": eligible,
            "net_1s_markout_cents_per_share": round(100 * dollars / eligible, 4) if eligible else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("zipfile", type=Path)
    parser.add_argument("--lag-ms", type=int, default=10)
    parser.add_argument("--fee", type=float, default=0.003, help="USD per share, each execution")
    parser.add_argument("--queue-scale", type=float, default=1)
    parser.add_argument("--cap", type=int, default=10)
    parser.add_argument("--clip", type=int, default=2)
    parser.add_argument("--threshold", type=float, default=.45)
    a = parser.parse_args()
    if not (a.lag_ms >= 0 and 0 <= a.fee <= 1 and 0 < a.queue_scale <= 10
            and 0 < a.clip <= a.cap and 0 < a.threshold < 1):
        parser.error("Invalid simulation parameters")
    books, tape = load(a.zipfile)
    cut = books[0].t + (books[-1].t - books[0].t) * 2 // 3
    ix = bisect_right([b.t for b in books], cut)
    model = fit(samples(books[:ix]))
    test = books[ix:]
    rows = list(samples(test))
    if not rows:
        parser.error("Insufficient holdout data")
    edges = execution_edges(books[:ix], tape[:ix], a.fee)
    results = {mode: simulate(test, tape[ix:], model, mode, a.lag_ms, a.fee, a.cap,
                               a.clip, a.threshold, a.queue_scale, edges)
               for mode in ("fixed", "inventory", "adaptive", "execution_filtered")}
    print(json.dumps({"input": a.zipfile.name, "sha256": hashlib.sha256(a.zipfile.read_bytes()).hexdigest(),
                      "events": len(books), "test_events": len(test), "test_start_seconds": test[0].t / SEC,
                      "training_seconds": model["training_seconds"], "test_seconds": len(rows),
                      "parameters": {k:v for k,v in vars(a).items() if k != "zipfile"},
                      "test_brier": brier(model, rows),
                      "prior_brier": brier({**model, "cells": {}}, rows), "policies": results}, indent=2))


if __name__ == "__main__":
    main()
