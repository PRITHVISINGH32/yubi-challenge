Submission Header: [Problem Number & Title] — Adversarial Market-Making Agent (ITR Prototype)
Candidate Name: [Full Name]
Institution & Roll Identifier: [College Name | Roll Number]
GitHub Repository Link: [URL]
Target Commit Hash: [Exact 7-to-40 character SHA]

## 1. Problem Definition
Passive market makers post resting quotes at the best bid and ask to earn the bid-ask spread, but lose money to adverse selection when informed order flow trades against stale quotes immediately before the mid-price moves unfavorably. This project evaluates whether a passive market maker can improve after-cost P&L by classifying top-of-book states and filtering out negative-expectancy fills across historical Nasdaq LOBSTER data (`src/replay.py`) and live read-only Alpaca IEX quotes (`src/advisor.py`).

## 2. Solution Approach with Usecase
**User Workflow:**
1. Launch `python src/cli_ui.py` (or invoke `src/replay.py` / `src/advisor.py` directly) to inspect benchmarks, run automated tests, or evaluate LOBSTER ZIP archives.
2. **Offline Replay (`src/replay.py`)**: Parses message and orderbook CSVs, splits each session 2/3 train and 1/3 holdout by elapsed time, fits 1-second directional and execution-markout tables, and simulates four quoting policies (`fixed`, `inventory`, `adaptive`, `execution_filtered`).
3. **Live IEX Advisor (`src/advisor.py`)**: Backfills 30 days of `10:00–12:00` New York IEX quotes into SQLite, promotes models only when out-of-sample Brier score beats both prior and incumbent, and emits passive bid/ask quotes or fail-closed pauses.

**Decision Trade-Off:** The quote-only 1s direction filter preserves participation but never reached its `0.45` pause threshold on AAPL/MSFT. Conditioning on public at-touch executions (`execution_edges`) captured positive markouts on AAPL (`+$19.760`) while refusing all MSFT fills (`0` shares), demonstrating the core selectivity-versus-participation trade-off.

## 3. User Interface Design
`src/cli_ui.py` implements a mouse-clickable, full-screen terminal UI (`prompt_toolkit` + `rich`). Users click sidebar commands (`[1]`–`[8]`, `[Q]`) or top action pills (`Run Selected`, `Tests`, `Custom Replay`, `Benchmarks`, `Quit`), edit simulation or advisor parameters in modal dialogs, and inspect color-coded policy tables, Unicode P&L bar charts, and Brier deltas in a scrollable results pane.

## 4. System Architecture & Technical Approach
`src/core.py` discretizes top-of-book snapshots into 15 cells (`cell(b)` = 5 size-imbalance buckets `bs/(bs+az)` × 3 spread regimes: `<=1`, `1–3`, `>3` bp). Sparse cells are smoothed via Empirical-Bayes shrinkage (`40` pseudo-observations toward session prior for 1s direction; `100` toward side mean for execution markouts). Fixed-point integer pricing (`UNIT = 10_000`, `$0.0001` ticks via `Decimal`) and nanosecond timestamps (`SEC = 10^9`) avoid floating-point drift. `bisect_right` resolves `t + 1s` labels in `O(log N)`, while SQLite `BEGIN IMMEDIATE` transactions serialize walk-forward model updates.

## 5. Invariants, Concurrency & Edge Conditions
- **Risk Ceilings:** Hard inventory cap `abs(inv) <= cap` is asserted on every event; soft skew pauses bids/asks at `ceil(cap / 2)`.
- **Fail-Closed Safety:** `advisor.current()` pauses outside `10:00–12:00` NY, if champion age exceeds `7` days, or if quote age exceeds `2s` / is future-dated; backward clock moves raise `ValueError`.
- **Feed & Execution Integrity:** `replay.load()` rejects halts (`typ == 7`), crossed/zero-size books, backward timestamps, and CSV row mismatches. Pending cancellations remain fillable while `lag_ms` orders are in flight. All invariants are verified by 14 tests in `tests/`.

## 6. Empirical Benchmarks & Performance Metrics
Benchmarked on Python `3.13.11` using unmodified 10-level 2012-06-21 LOBSTER ZIPs (`fee=$0.003/sh`, `cap=10`, `clip=2`, `threshold=0.45`, `100 ms` decision cadence, 2/3–1/3 split):
- **AAPL Standard** (`400,391` events, `lag=10ms`, `queue=1x`, `6.72s` / `~59.6k` events/s): `fixed` `-$29.842` (874 sh), `inventory`/`adaptive` `-$26.348` (806 sh), `execution_filtered` **`+$19.760`** (335 sh, max DD `$7.436`, `1.0403 ¢/sh` markout); `test_brier = 0.2003` vs `0.2015` prior.
- **AAPL Stress** (`lag=100ms`, `queue=2x`): `fixed` `-$28.972` (342 sh), `inventory`/`adaptive` `-$19.848` (313 sh), `execution_filtered` **`+$13.548`** (119 sh, max DD `$8.416`, `1.2294 ¢/sh`).
- **MSFT Standard** (`668,765` events, `11.54s` / `~58.0k` events/s): `fixed` `-$0.204` (80 sh), `inventory`/`adaptive` `-$0.100` (76 sh), `execution_filtered` `$0.000` (0 sh); `test_brier = 0.0295` vs `0.0301` prior.

## 7. Trade-Off Analysis & Scalability Limits
Pure-Python `csv` parsing, `Book` dataclasses, and 15-cell dictionaries prioritize auditability and zero-C-extension portability (`~58–60k` events/s). At 10× scale (`~4–7M` events/session or multi-symbol sweeps), Python object allocation, row-by-row CSV decoding, and single-threaded simulation loops saturate one core and memory. Scaling remediation moves ingestion to Parquet/Polars and DuckDB, the replay engine to a compiled Rust/Cython kernel, and feature modeling to LightGBM with MLflow tracking.

## 8. AI Assistance Audit Log
Developed and audited using **Antigravity (Gemini)**. Two concrete AI-assisted defects were diagnosed and resolved:
1. Initial `cli_ui.py` `Application()` instantiation lacked injectable `input`/`output` handles and left `scroll_y` unbounded, causing `NoConsoleScreenBufferError` in headless test environments and overscrolling. Fixed by exposing `app_input`/`app_output` parameters for `DummyOutput` tests and clamping `scroll_y` via `render_info` bounds.
2. In `tests/test_invariants.py`, patching `dt.datetime` with `MagicMock` broke `dt.datetime.combine()` comparisons inside `advisor.window()`; replaced with a `FixedDateTime` subclass override. Unencoded parentheses in `README.md` image links were also fixed (`%28591%29`).
