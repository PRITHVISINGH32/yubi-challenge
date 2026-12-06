import datetime as dt
import sqlite3
import unittest
from unittest.mock import patch

from src import advisor
from src.core import Book, SEC, UNIT, advice, fit, samples
from src.replay import execution_edges, simulate

BOOK = Book(SEC, UNIT * 100, UNIT * 100 + 100, 10, 10)
MODEL = fit([("2/0", 0, 0)] * 120)


def at(t, shift=0):
    return Book(t, BOOK.bid + shift, BOOK.ask + shift, 10, 10)


class AgentTests(unittest.TestCase):
    def test_label_asof_and_session_end(self):
        rows = list(samples([at(SEC), at(SEC + SEC // 2, 50), at(2 * SEC + 1, -100)]))
        self.assertEqual([row[1:] for row in rows], [(0, 1)])

    def test_simulated_execution_requires_queue_and_latency(self):
        times = [0, .1, .105, .11, .15, .2, .21, 1.4]
        books = [at(round(t * SEC)) for t in times]
        tape = [None, None, (1, BOOK.bid, 20), (1, BOOK.bid, 9), None,
                (1, BOOK.bid, 2), (1, BOOK.bid, 3), None]
        r = simulate(books, tape, MODEL, "fixed", 10, .003, 10, 2, .45, 1, {})
        self.assertEqual(r["shares_filled"], 2)
        self.assertEqual(r["fill_events"], 2)
        self.assertAlmostEqual(r["net_pnl_usd"], -.012)  # same bid at liquidation, two fees

    def test_pending_cancel_can_still_fill(self):
        books = [at(0), at(100_000_000), at(200_000_000, 100),
                 at(205_000_000, 100), at(2 * SEC, 100)]
        tape = [None, None, None, (1, BOOK.bid, 20), None]
        r = simulate(books, tape, MODEL, "fixed", 10, .003, 10, 2, .45, 1, {})
        self.assertEqual(r["shares_filled"], 2)

    def test_buy_and_sell_edges_have_correct_sign(self):
        books = [at(0), at(1), at(2), at(SEC, -100), at(2 * SEC)]
        tape = [None, (1, BOOK.bid, 10), (-1, BOOK.ask, 10), None, None]
        edges = execution_edges(books, tape, .003)
        self.assertLess(next(v for (k, side), v in edges.items() if side == 1), 0)
        self.assertGreater(next(v for (k, side), v in edges.items() if side == -1), 0)

    def test_inventory_and_bad_books(self):
        self.assertIsNone(advice(BOOK, MODEL, 10)["bid"])
        self.assertIsNone(advice(BOOK, MODEL, -10)["ask"])
        self.assertIsNone(advice(at(0, -2 * BOOK.bid), MODEL)["bid"])

    def test_pagination_and_nanoseconds(self):
        d = dt.date(2026, 10, 15)
        q = {"t": "2026-10-15T14:01:00.123456789Z", "bs": 10, "as": 10, "bp": 100, "ap": 100.01}
        q2 = dict(q, t="2026-10-15T14:01:01.123456789Z", bp=100.01, ap=100.02)
        pages = [{"quotes": {"AAPL": [q]}, "next_page_token": "page2"}, {"quotes": {"AAPL": [q2]}}]
        with patch.object(advisor, "get", side_effect=pages):
            rows = advisor.history("AAPL", d)
        self.assertEqual(rows[0][1:], (0, 1))
        self.assertEqual(advisor.decode(q).t % SEC, 123456789)

    def test_retrain_reject_and_resume(self):
        now = dt.datetime(2026, 10, 15, 19, tzinfo=dt.timezone.utc)
        good = [("0/0", 1, 0), ("4/0", 0, 1)] * 200
        opposite = [("0/0", 0, 1), ("4/0", 1, 0)] * 200
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        advisor.init(db)
        first = advisor.update(db, "AAPL", now, lambda s, d: good)
        self.assertEqual(first["status"], "accepted for advice")
        self.assertEqual(first, advisor.update(db, "AAPL", now, lambda *_: self.fail("refetched")))
        second = advisor.update(db, "AAPL", now + dt.timedelta(days=1), lambda s, d: opposite)
        self.assertEqual(second["status"], "rejected")
        self.assertEqual(advisor.champion(db, "AAPL")[0], first["holdout"])
        self.assertIsNone(advisor.champion(db, "MSFT")[1])


if __name__ == "__main__":
    unittest.main()
