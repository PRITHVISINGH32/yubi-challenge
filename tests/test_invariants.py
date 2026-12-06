"""Edge-case, risk-invariant, and UI rendering tests."""
import datetime as dt
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from src import advisor, cli_ui, replay
from src.core import Book, SEC, UNIT, advice, brier, cell, fit, probabilities

BASE_BOOK = Book(SEC, UNIT * 100, UNIT * 100 + 100, 10, 10)
MODEL = fit([("2/0", 0, 0)] * 120)


def write_lobster_zip(path: Path, msg_rows: list[str], book_rows: list[str]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("TEST_2012-06-21_message_1.csv", "\n".join(msg_rows))
        zf.writestr("TEST_2012-06-21_orderbook_1.csv", "\n".join(book_rows))
    return path


class InvariantAndEdgeTests(unittest.TestCase):
    def test_hard_inventory_cap_never_breached_under_fill_burst(self):
        books = [Book(i * 50_000_000, BASE_BOOK.bid, BASE_BOOK.ask, 1, 1) for i in range(40)]
        tape = [(1, BASE_BOOK.bid, 50) if i > 0 else None for i in range(40)]
        for mode in ("fixed", "inventory", "adaptive", "execution_filtered"):
            res = replay.simulate(books, tape, MODEL, mode, 0, 0.003, 4, 3, 0.45, 1, {("2/0", 1): 0.1, ("2/0", -1): 0.1})
            self.assertLessEqual(res["peak_abs_inventory"], 4)
            self.assertLessEqual(abs(res["pre_liquidation_inventory"]), 4)

    def test_soft_inventory_threshold_scales_with_cap(self):
        for cap in (1, 5, 10):
            soft = max(1, (cap + 1) // 2)
            self.assertIsNotNone(advice(BASE_BOOK, MODEL, inventory=soft - 1, cap=cap, mode="inventory")["bid"])
            self.assertIsNone(advice(BASE_BOOK, MODEL, inventory=soft, cap=cap, mode="inventory")["bid"])
            self.assertIsNone(advice(BASE_BOOK, MODEL, inventory=-soft, cap=cap, mode="inventory")["ask"])

    def test_cell_imbalance_and_spread_buckets_stay_bounded(self):
        extreme_bid = Book(SEC, 100 * UNIT, 100 * UNIT + 1, 10_000, 1)
        extreme_ask = Book(SEC, 100 * UNIT, 101 * UNIT, 1, 10_000)
        self.assertEqual(cell(extreme_bid), "4/0")
        self.assertEqual(cell(extreme_ask), "0/2")

    def test_fit_minimum_samples_and_shrinkage_bounds(self):
        with self.assertRaises(ValueError):
            fit([("2/0", 0, 0)] * 99)
        p_down, p_up = probabilities(MODEL, "unseen_cell")
        self.assertTrue(0.0 <= p_down <= 1.0 and 0.0 <= p_up <= 1.0)
        score = brier(MODEL, [("2/0", 1, 0), ("2/0", 0, 1)])
        self.assertTrue(0.0 <= score <= 1.0)

    def test_replay_load_rejects_halt_crossed_backward_and_mismatched_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            halt_zip = write_lobster_zip(
                root / "halt.zip",
                ["34200.0,7,1,0,0,0"],
                ["1000100,10,1000000,10"],
            )
            with self.assertRaises(ValueError):
                replay.load(halt_zip)

            crossed_zip = write_lobster_zip(
                root / "crossed.zip",
                ["34200.0,1,1,10,1000000,1"],
                ["1000000,10,1000100,10"],
            )
            with self.assertRaises(ValueError):
                replay.load(crossed_zip)

            backward_zip = write_lobster_zip(
                root / "backward.zip",
                ["34201.0,1,1,10,1000000,1", "34200.0,1,2,10,1000000,1"],
                ["1000100,10,1000000,10", "1000100,10,1000000,10"],
            )
            with self.assertRaises(ValueError):
                replay.load(backward_zip)

            mismatch_zip = write_lobster_zip(
                root / "mismatch.zip",
                ["34200.0,1,1,10,1000000,1", "34201.0,1,2,10,1000000,1"],
                ["1000100,10,1000000,10"],
            )
            with self.assertRaises(ValueError):
                replay.load(mismatch_zip)

    def test_advisor_fail_closed_invariants(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        advisor.init(db)
        self.assertEqual(advisor.current(db, "AAPL", 0, 10)["action"], "pause")

        # Insert an old accepted champion and verify >7 day staleness pause inside NY window
        db.execute(
            "INSERT INTO runs VALUES(?,?,?,?,?)",
            ("AAPL", "2026-01-01", json.dumps(MODEL), json.dumps({"status": "accepted for advice"}), 1),
        )
        in_window = dt.datetime(2026, 1, 15, 11, 0, tzinfo=advisor.NY)

        class FixedDateTime(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return in_window

        with patch("src.advisor.dt.datetime", FixedDateTime):
            res = advisor.current(db, "AAPL", 0, 10)
        self.assertEqual(res["action"], "pause")
        self.assertIn("older than seven", res["reason"])

        # Clock moving backwards behind an existing model must raise ValueError
        with self.assertRaises(ValueError):
            advisor.update(db, "AAPL", dt.datetime(2025, 12, 20, 19, tzinfo=dt.timezone.utc), lambda s, d: [("0/0", 1, 0)] * 350)

    def test_cli_ui_renderers_and_layout_initialize(self):
        bench = cli_ui.build_saved_benchmarks_renderables()
        self.assertTrue(bench)
        ansi = cli_ui.render_rich_to_ansi(bench, 88)
        self.assertTrue(ansi.__pt_formatted_text__())

        ut = cli_ui.build_unittest_renderables(0, "", "test_a (x) ... ok\nRan 1 test in 0.001s\n")
        self.assertTrue(cli_ui.render_rich_to_ansi(ut, 88).__pt_formatted_text__())

        adv = cli_ui.build_advisor_renderables("python src/advisor.py advise", 0, json.dumps({"action": "pause", "reason": "test"}), "")
        self.assertTrue(cli_ui.render_rich_to_ansi(adv, 88).__pt_formatted_text__())

        with create_pipe_input() as inp:
            tui = cli_ui.MarketMakerTUI(app_input=inp, app_output=DummyOutput())
            self.assertTrue(tui._header_fragments())
            self.assertTrue(tui._toolbar_fragments())
            self.assertTrue(tui._menu_fragments())
            self.assertTrue(tui._env_fragments())
            self.assertTrue(tui._result_fragments())
            self.assertTrue(tui._footer_fragments())


if __name__ == "__main__":
    unittest.main()
