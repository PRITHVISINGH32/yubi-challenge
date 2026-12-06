"""Update and query a read-only IEX market-making advisor. Python 3.10+."""
import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

try:
    from src.core import Book, SEC, UNIT, MAX_AGE, advice, brier, fit, samples
except ImportError:
    from core import Book, SEC, UNIT, MAX_AGE, advice, brier, fit, samples

NY = ZoneInfo("America/New_York")
UTC = dt.timezone.utc
ROOT = "https://data.alpaca.markets/v2/stocks"


def get(path, params):
    headers = {"APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],
               "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"]}
    req = Request(f"{ROOT}/{path}?{urlencode(params)}", headers=headers)
    for attempt in range(4):
        try:
            with urlopen(req, timeout=30) as response:
                return json.load(response, parse_float=Decimal)
        except HTTPError as exc:
            if attempt == 3 or exc.code not in (429, 500, 502, 503, 504):
                raise
            time.sleep(2 ** attempt)


def decode(q):
    stamp = q["t"].removesuffix("Z")
    whole, _, fraction = stamp.partition(".")
    sec = int(dt.datetime.fromisoformat(whole).replace(tzinfo=UTC).timestamp())
    ns = sec * SEC + int(fraction.ljust(9, "0"))
    def price(field):
        return int(Decimal(str(q[field])) * UNIT)
    return Book(ns, price("bp"), price("ap"), q["bs"], q["as"])


def window(day):
    return tuple(dt.datetime.combine(day, dt.time(hour), NY) for hour in (10, 12))


def history(symbol, day):
    start, end = window(day)
    params = {"symbols": symbol, "feed": "iex", "start": start.isoformat(), "end": end.isoformat(),
              "limit": 10000, "sort": "asc"}
    books = []
    seen = set()
    while True:
        page = get("quotes", params)
        for quote_row in (page.get("quotes") or {}).get(symbol, []):
            b = decode(quote_row)
            if books and b.t < books[-1].t:
                raise ValueError("Out-of-order IEX quote")
            if b.t < int(end.timestamp()) * SEC:
                books.append(b)
        token = page.get("next_page_token")
        if not token:
            return list(samples(books))
        if token in seen:
            raise ValueError("Repeated provider pagination token")
        seen.add(token)
        params["page_token"] = token


def init(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS sessions(
            symbol TEXT, day TEXT, rows TEXT NOT NULL, PRIMARY KEY(symbol, day));
        CREATE TABLE IF NOT EXISTS runs(
            symbol TEXT, day TEXT, model TEXT NOT NULL, scores TEXT NOT NULL,
            accepted INTEGER NOT NULL, PRIMARY KEY(symbol, day));
    """)


def champion(db, symbol):
    row = db.execute("SELECT day, model FROM runs WHERE symbol=? AND accepted=1 ORDER BY day DESC LIMIT 1",
                     (symbol,)).fetchone()
    return (row[0], json.loads(row[1])) if row else (None, None)


def update(db, symbol, now, loader=history):
    # Cache complete sessions only, committing each successful fetch independently.
    today = now.astimezone(NY).date()
    for n in reversed(range(30)):
        date = today - dt.timedelta(days=n)
        day = date.isoformat()
        if date.weekday() >= 5 or now < window(date)[1] + dt.timedelta(minutes=20):
            continue
        if db.execute("SELECT 1 FROM sessions WHERE symbol=? AND day=?", (symbol, day)).fetchone():
            continue
        rows = loader(symbol, date)
        if rows:  # retry empty / unpublished responses on a later invocation
            with db:
                db.execute("INSERT OR IGNORE INTO sessions VALUES(?,?,?)", (symbol, day, json.dumps(rows)))
    start = (today - dt.timedelta(days=29)).isoformat()
    records = [(day, json.loads(rows)) for day, rows in db.execute(
        "SELECT day,rows FROM sessions WHERE symbol=? AND day>=? AND day<=? ORDER BY day",
        (symbol, start, today.isoformat()))]
    records = [(day, rows) for day, rows in records if len(rows) >= 300]
    if len(records) < 6:
        return {"status": "collecting", "eligible_sessions": len(records), "required": 6}
    holdout, test = records[-1]
    # Serialize incumbent comparison and insertion for concurrent/retried jobs.
    with db:
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute("SELECT scores FROM runs WHERE symbol=? AND day=?", (symbol, holdout)).fetchone()
        if prior:
            return json.loads(prior[0])
        model = fit(row for _, rows in records[:-1] for row in rows)
        inc_day, inc = champion(db, symbol)
        if inc_day and inc_day >= holdout:
            raise ValueError("Clock moved behind an existing model")
        score = brier(model, test)
        naive = brier({**model, "cells": {}}, test)
        old = brier(inc, test) if inc else None
        accept = score < naive and (old is None or score < old)
        scores = {"symbol": symbol, "feed": "iex", "status": "accepted for advice" if accept else "rejected",
                  "training_sessions": [d for d, _ in records[:-1]], "holdout": holdout,
                  "eligible_test_seconds": len(test), "brier": score, "prior_brier": naive,
                  "incumbent_day": inc_day, "incumbent_brier": old}
        db.execute("INSERT INTO runs VALUES(?,?,?,?,?)", (symbol, holdout, json.dumps(model),
                   json.dumps(scores), int(accept)))
        return scores


def current(db, symbol, inventory, cap):
    day, model = champion(db, symbol)
    if model is None:
        return {"action": "pause", "reason": "no validated IEX advisor for this symbol"}
    now = dt.datetime.now(NY)
    start, end = window(now.date())
    if now.weekday() >= 5 or not start <= now < end:
        return {"action": "pause", "reason": "outside 10:00–12:00 New York training window"}
    if (now.date() - dt.date.fromisoformat(day)).days > 7:
        return {"action": "pause", "reason": "accepted model is older than seven calendar days"}
    b = decode(get(f"{quote(symbol, safe='')}/quotes/latest", {"feed": "iex"})["quote"])
    age = time.time_ns() - b.t
    if not 0 <= age <= MAX_AGE or b.t < int(start.timestamp()) * SEC or not b.valid:
        return {"action": "pause", "reason": "stale, future-dated, or invalid quote"}
    result = advice(b, model, inventory, cap)
    for side in ("bid", "ask"):
        if result[side] is not None:
            result[side] /= UNIT
    return {**result, "symbol": symbol, "feed": "iex", "model_validation_day": day,
            "inventory_shares": inventory, "quote_age_ms": int(age / 1e6),
            "quote_time_utc": dt.datetime.fromtimestamp(b.t / SEC, UTC).isoformat()}


def auto(db, symbol):
    """Long-running local worker. Refresh eligible sessions after the daily window."""
    while True:
        now = dt.datetime.now(NY)
        if now.weekday() < 5 and now >= window(now.date())[1] + dt.timedelta(minutes=20):
            try:
                print(json.dumps(update(db, symbol, now)), flush=True)
            except (OSError, ValueError, sqlite3.Error) as exc:
                print(f"Update paused, retry in an hour: {exc}", file=sys.stderr, flush=True)
        time.sleep(3600)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=["update", "advise", "auto"])
    p.add_argument("--symbol", default="AAPL")
    p.add_argument("--db", type=Path, default=Path("iex_advisor.sqlite"))
    p.add_argument("--inventory", type=int, default=0, help="Current hypothetical position in shares")
    p.add_argument("--cap", type=int, default=10)
    a = p.parse_args()
    if a.cap <= 0:
        p.error("cap must be positive")
    symbol = a.symbol.upper()
    try:
        with closing(sqlite3.connect(a.db, timeout=60)) as db:
            init(db)
            if a.command == "auto":
                auto(db, symbol)
                return
            answer = (update(db, symbol, dt.datetime.now(UTC)) if a.command == "update"
                      else current(db, symbol, a.inventory, a.cap))
        print(json.dumps(answer, indent=2))
    except (KeyError, ValueError, OSError, sqlite3.Error) as exc:
        p.exit(1, f"Paused: {exc}\n")


if __name__ == "__main__":
    main()
