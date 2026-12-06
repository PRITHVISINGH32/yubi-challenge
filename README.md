# Adversarial market-making agent | ITR prototype

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-Cache%20%26%20Registry-003B57?style=flat-square&logo=sqlite&logoColor=white)
![Rich](https://img.shields.io/badge/Rich-Terminal%20UI-0EA5E9?style=flat-square)
![Prompt Toolkit](https://img.shields.io/badge/prompt__toolkit-Mouse%20TUI-10B981?style=flat-square)
![LOBSTER](https://img.shields.io/badge/Data-LOBSTER%20ITCH-6366F1?style=flat-square)
![Alpaca IEX](https://img.shields.io/badge/Market%20Data-Alpaca%20IEX-F59E0B?style=flat-square)
![Unittest](https://img.shields.io/badge/Tests-unittest-22C55E?style=flat-square)

This project asks whether a passive market maker can improve after-cost returns by recognizing when its next fill is likely to lose money. It includes an event-driven Nasdaq replay, an IEX quote advisor, a local worker that periodically trains and validates the IEX model, and a mouse-clickable Terminal UI (`cli_ui.py`). All order execution in this project is simulated. The two data feeds have separate model histories.

## Concept and how it works

### 1. Core concept: Avoiding adverse selection

A passive market maker earns the bid-ask spread when trading against uninformed or mean-reverting flow, but loses money when picked off right before the mid-price moves against its fill (adverse selection). This prototype discretizes top-of-book state (`cell`) using displayed size imbalance (`5` buckets) and relative spread (`<=1 bp`, `1-3 bp`, `>3 bp`), then tests progressive layers of protection:

```mermaid
flowchart LR
    OB["Top-of-Book State (bid, ask, bs, az)"] --> CELL["State Cell: Imbalance Bucket / Spread Regime"]
    CELL --> P1["1. Fixed Touch: Quote both sides up to hard cap"]
    CELL --> P2["2. Soft Inventory: Pause exposed side at 50% cap"]
    CELL --> P3["3. Adaptive 1s Direction: Pause if P(adverse move in 1s) >= 0.45"]
    CELL --> P4["4. Execution Filtered: Pause side if shrunk 1s markout <= 0"]
    P1 --> SIM["Event-Driven Fill & Markout Simulator"]
    P2 --> SIM
    P3 --> SIM
    P4 --> SIM
    SIM --> OUT["Net P&L, Max Drawdown, Fills & 1s Markout"]
```

### 2. Two-feed system architecture

Shared book logic and 1-second directional probability modeling live in `core.py`, powering both historical LOBSTER replays and the live read-only Alpaca IEX advisor:

```mermaid
flowchart TD
    CORE["core.py: Book, cell(), samples(), fit(), probabilities(), brier(), advice()"]

    subgraph OFFLINE["Offline Research Replay (replay.py)"]
        ZIP["LOBSTER 10-Level ZIP (message + orderbook CSVs)"] --> SPLIT["2/3 Train / 1/3 Holdout Split"]
        SPLIT --> DIRMODEL["Fit 1s Direction Model (shrinkage prior = 40)"]
        SPLIT --> EDGEMODEL["Fit execution_edges() Markout (shrinkage prior = 100)"]
        DIRMODEL --> SIMLOOP["simulate(): 100ms cadence, lag_ms delay, queue depletion"]
        EDGEMODEL --> SIMLOOP
        SIMLOOP --> JSONOUT["JSON Report (4 policies + Brier + SHA-256)"]
    end

    subgraph LIVE["Live Read-Only IEX Advisor (advisor.py)"]
        ALPACA["Alpaca IEX Quotes (10:00-12:00 NY Window)"] --> CACHE["SQLite Session Cache (iex_advisor.sqlite)"]
        CACHE --> GATE["Walk-Forward Gate: Brier < prior and Brier < incumbent"]
        GATE --> CHAMP["Champion Model (valid <= 7 calendar days)"]
        CHAMP --> ADVISE["current(): Validate age <= 2s, window, inventory"]
        ADVISE --> QUOTEJSON["Passive Bid/Ask Quote JSON or Pause"]
    end

    UI["cli_ui.py: Clickable Terminal UI (prompt_toolkit + rich)"]
    CORE --> OFFLINE
    CORE --> LIVE
    OFFLINE --> UI
    LIVE --> UI
```

### 3. Replay simulator event loop

Inside `replay.py`, each market message and post-event snapshot steps through latency arrival, queue-ahead depletion, mark-to-mid tracking, and throttled re-quoting:

```mermaid
sequenceDiagram
    participant M as LOBSTER Feed
    participant P as Pending Orders
    participant Q as Active Queue
    participant A as Policy Engine

    M->>P: Check if pending order or cancel is due (due <= b.t)
    P-->>Q: Join back of queue (depth * queue_scale) if at touch, else cancel
    opt Visible at-touch trade (typ == 4)
        M->>Q: Deplete ahead first, then fill up to remaining
        Q-->>M: Update inventory, cash ledger, and fee ($0.003/sh)
    end
    M->>M: Update peak valuation and max drawdown
    opt Elapsed since last_decision >= 100 ms
        M->>A: Evaluate cell(b), inventory, and execution_edges
        A-->>P: Enqueue target change if different (arrives at b.t + lag_ms)
    end
```

## Repository structure

```text
.
├── README.md          # Concept, architecture diagrams, UI showcase & run commands
├── SUBMISSION.md      # Technical engineering report (<= 800 words)
├── Dockerfile         # Production container definition
├── pyproject.toml     # Project metadata & pinned runtime dependencies
├── src/               # Modular core, replay engine, IEX advisor & Terminal UI
└── tests/             # Unit, edge-case & risk-invariant test suite
```

## Interactive Terminal UI (`src/cli_ui.py`)

A mouse-clickable terminal dashboard wraps the test suite, LOBSTER replays, saved benchmarks, and IEX advisor using `prompt_toolkit` and `rich`.

```sh
python -m pip install -e .
python src/cli_ui.py
```

- **Mouse**: Click any command (`[1]`–`[8]`, `[Q]`) in the left sidebar or any action pill (`Run Selected`, `Tests`, `Custom Replay`, `Benchmarks`, `Quit`) in the top toolbar, and scroll results with the mouse wheel.
- **Keyboard**: Use `1`–`8` for instant launch, `Up`/`Down` + `Enter` to select, `PgUp`/`PgDn` to scroll, `Tab` / `Esc` inside parameter dialogs, and `Q` to quit.

### Terminal UI Showcase

**1. Saved Benchmarks Overview (`[6] Saved Benchmarks`)**
![Terminal UI Saved Benchmarks Overview](images/Screenshot%20%28591%29.png)

**2. Unit Test Runner (`[1] Run Unit Tests` — 7/7 passing)**
![Terminal UI Unit Tests Passed](images/Screenshot%202026-12-05%20221919.png)

**3. AAPL Standard Replay (`[2] Replay AAPL (Std)` — 10 ms lag, 1x queue)**
![Terminal UI AAPL Standard Replay](images/Screenshot%202026-12-05%20221907.png)

**4. MSFT Standard Replay (`[3] Replay MSFT (Std)` — participation filter stays flat)**
![Terminal UI MSFT Standard Replay](images/Screenshot%202026-12-05%20221857.png)

**5. AAPL Stress Replay (`[4] Replay AAPL Stress` — 100 ms lag, 2x queue)**
![Terminal UI AAPL Stress Replay](images/Screenshot%202026-12-05%20221843.png)

## Reproduce the research run

Use Python 3.10 or later. On Windows install the time-zone database with `python -m pip install tzdata`. Run these commands from the directory containing this README. Download the AAPL and MSFT 10-level ZIPs for June 21, 2012 from the [official LOBSTER samples](https://php.lobsterdata.com/info/DataSamples.php). Leave them zipped.

```sh
python -m unittest discover -s tests -v
python src/replay.py LOBSTER_SampleFile_AAPL_2012-06-21_10.zip
python src/replay.py LOBSTER_SampleFile_MSFT_2012-06-21_10.zip
python src/replay.py LOBSTER_SampleFile_AAPL_2012-06-21_10.zip --lag-ms 100 --queue-scale 2
```

### Run via Docker

```sh
docker build -t market-making-itr .
docker run --rm market-making-itr
```

The three example JSON files contain the actual runs, including input SHA-256 hashes, costs, assumed delay, split, fill counts, position limits and markouts. The source archive can have a different local filename. Each symbol trains on the first two thirds of its session by elapsed time and evaluates on the last third, starting flat. Labels expire before the split. No fitted parameters are shared between the tickers. AAPL was used during development. MSFT was the second-symbol check. Both share a date, so additional dates are essential for independent validation.

| Net simulated P&L (USD) | AAPL | MSFT | AAPL with slower orders and deeper queue |
| --- | ---: | ---: | ---: |
| Fixed touch quotes + hard position cap | -29.84 | -0.20 | -28.97 |
| Additional soft inventory limit | -26.35 | -0.10 | -19.85 |
| Soft limit + one-second direction filter | -26.35 | -0.10 | -19.85 |
| Soft limit + public-execution markout filter | +19.76 | 0.00 | +13.55 |

The last policy filled 335 AAPL shares in the standard run and 119 in the stress run. It filled zero MSFT shares. The MSFT result demonstrates the importance of a minimum participation requirement in a market-making evaluation. Dollar P&L depends on order size, exposure and the simulated fills.

## How replay works

- The adapter pairs each message with its post-event book, keeps nanosecond ordering and validates the pair counts. It uses the best level for decisions and visible executions for queue depletion. A halt, invalid book or backward timestamp stops the run.
- The policy reevaluates after at least 100 ms. Each requested change experiences the configured delay. An old order can fill while its cancellation travels. A replacement at the touch joins behind displayed volume. Only visible same-price trades on the correct side deplete the modeled queue. Partial fills are limited by remaining quantity. The simulator assumes small orders, ignores market impact, gives no queue credit for cancellations, and omits trade-through fills. Hidden liquidity and venue-specific priority can materially change either the magnitude or sign of results.
- Each order starts at up to two shares. The default hard cap is ten shares. The soft inventory policy pauses bids from five shares long and pauses asks from five shares short. A partial order placed before reaching a limit may still execute up to the hard cap.
- The quote-only model groups observations by displayed size imbalance and relative spread. It estimates the probabilities of a lower and higher mid-price one second later, shrinking sparse groups toward the training average. At a 0.45 threshold it suppresses the exposed side. This filter had no incremental effect on either sample's reported P&L.
- The execution model fits separate bid and ask outcomes from the book immediately *before* a visible trade. A buy's one-second markout is future midpoint minus execution price. A sell uses the opposite sign. Subtract the assumed fill fee. Within each side and book state the average markout is shrunk toward the side average using 100 pseudo-observations. Only states with positive estimated edge qualify on that side. Public trades are proxies for the agent's potential fills.
- P&L uses the cash ledger and charges an illustrative $0.003 per filled share. The run exits any remaining position at the final opposite quote with another fee, assuming sufficient terminal depth. One-second markout answers a different question from whole-session P&L. Drawdown uses event-by-event midpoint valuations and the final exit.
- The examples cover the continuous session. Input files from other exchanges, sessions containing halts, and other tick/fee regimes need their own validated adapters.

## Use the advisor with updated IEX quotes

Create eligible Alpaca market-data credentials and set APCA_API_KEY_ID and APCA_API_SECRET_KEY in your local environment. The program only accesses stock market-data endpoints. It fetches IEX top-of-book quotes and trains a separate model for each symbol. Its inputs support the direction filter. The public-execution markout model in the research replay requires an execution tape.

```sh
python src/advisor.py update --symbol AAPL
python src/advisor.py advise --symbol AAPL --inventory 3
python src/advisor.py auto --symbol AAPL
```

The first command backfills the latest 30 calendar days within 10:00–12:00 New York time. This deliberately narrow window keeps first-run cost and storage low and applies the same time window to training and advice. Responses are paginated. Nonempty date partitions are cached in SQLite. A session qualifies with at least 300 eligible observations. The candidate needs at least five qualifying training sessions and a subsequent validation session. Training and validation never mix dates. Labeling uses the latest observed mid at or before the horizon. The latest session's average bid/ask-direction Brier score must beat the training-frequency predictor and the incumbent on the same observations. Lower scores are better. Failed candidates remain recorded and the incumbent stays active. This is a gate for probability forecasts only. Evaluate quoting economics separately before promoting any strategy for execution.

The second command prints recommended passive bid and ask prices in USD, null for a paused side, risk estimates, a reason, feed, inventory, quote age and model date. Inventory is the paper position supplied on the command line. It pauses on an invalid quote, quote age over two seconds, an out-of-window request, an absent champion or a validation date older than seven calendar days. Each call fetches one latest quote. API failures stop the request. There is no broker routing or connection to an account position.

The third command is a local foreground worker. While running it checks hourly after 12:20 New York time on weekdays. It picks up new sessions and invokes the same retraining and validation path. Stop it with Ctrl+C. Use the same working directory or the same absolute `--db` for all three commands. Preserve the SQLite file to resume across restarts. A scheduled job running `update` once per weekday after the window is another way to operate it. Dependencies for current data are provider availability, credentials and a working network. The included integration tests exercise pagination and model lifecycle with fixtures. An authenticated IEX run was not performed for the included results.


## Data references

- [LOBSTER sample downloads](https://php.lobsterdata.com/info/DataSamples.php) and [event schema](https://php.lobsterdata.com/info/DataStructure.php)
- [Alpaca market-data coverage](https://docs.alpaca.markets/us/v1.1/docs/about-market-data-api), [historical quotes](https://docs.alpaca.markets/us/reference/stockquotes-1) and [latest quote](https://docs.alpaca.markets/us/reference/stocklatestquotesingle-1)
- [NSE daily archives](https://www.nseindia.com/resources/historical-reports-capital-market-daily-monthly-archives) and [historical order and trade files](https://www.nseindia.com/market-data/eod-historical-data-subscription)
- [Queue and fill-model assumptions](https://hftbacktest.readthedocs.io/en/latest/order_fill.html)
