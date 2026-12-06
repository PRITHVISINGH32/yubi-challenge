"""Interactive, mouse-clickable Terminal UI for the ITR Market-Making prototype."""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from prompt_toolkit.application import Application
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import ANSI, StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout.containers import (
    ConditionalContainer,
    Float,
    FloatContainer,
    HSplit,
    VSplit,
    Window,
    WindowAlign,
)
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension as D
from prompt_toolkit.layout.margins import ScrollbarMargin
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Button, Dialog, Frame, Label, TextArea
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

SRC_DIR = Path(__file__).resolve().parent
BASE_DIR = SRC_DIR.parent
POLICY_ORDER = ("fixed", "inventory", "adaptive", "execution_filtered")
POLICY_LABELS = {
    "fixed": "Fixed Touch",
    "inventory": "Soft Inventory",
    "adaptive": "Adaptive (1s Dir)",
    "execution_filtered": "Execution Filtered",
}


def discover_lobster_zips() -> list[Path]:
    """Return ZIP files in BASE_DIR that contain LOBSTER message/orderbook CSVs."""
    found: list[Path] = []
    for path in sorted(BASE_DIR.glob("*.zip")):
        try:
            with zipfile.ZipFile(path) as zf:
                names = zf.namelist()
                has_msg = any("_message_" in n and n.endswith(".csv") for n in names)
                has_book = any("_orderbook_" in n and n.endswith(".csv") for n in names)
                if has_msg and has_book:
                    found.append(path)
        except zipfile.BadZipFile:
            continue
    return found


def pick_zip(symbol: str) -> Path | None:
    """Pick the best matching LOBSTER ZIP for a ticker symbol (prefer 10-level)."""
    zips = discover_lobster_zips()
    matches = [p for p in zips if symbol.upper() in p.name.upper()]
    if not matches:
        return None
    matches.sort(key=lambda p: ("_10." not in p.name, p.name))
    return matches[0]


def alpaca_configured() -> bool:
    return bool(os.environ.get("APCA_API_KEY_ID") and os.environ.get("APCA_API_SECRET_KEY"))


def render_rich_to_ansi(renderables: list[object], width: int) -> ANSI:
    """Render Rich objects into a prompt_toolkit ANSI object."""
    buf = io.StringIO()
    console = Console(
        file=buf,
        force_terminal=True,
        color_system="truecolor",
        width=max(56, width),
        legacy_windows=False,
    )
    for item in renderables:
        console.print(item)
    return ANSI(buf.getvalue())


def pnl_text(val: float | None, suffix: str = "") -> Text:
    if val is None:
        return Text("—", style="dim")
    sign = "+" if val > 0 else ""
    color = "bold green" if val > 0 else ("bold red" if val < 0 else "yellow")
    return Text(f"{sign}{val:.3f}{suffix}", style=color)


def build_pnl_bars(policies: dict, bar_width: int = 24) -> Panel:
    """Build a visual symmetric Unicode bar comparison of net P&L across policies."""
    values = [policies[k]["net_pnl_usd"] for k in POLICY_ORDER if k in policies]
    max_abs = max([abs(v) for v in values] + [0.01])
    table = Table(box=None, show_header=False, padding=(0, 1), expand=True)
    table.add_column("Policy", width=20, style="bold white")
    table.add_column("Bar", min_width=bar_width + 6)
    table.add_column("Net P&L", justify="right", width=12)

    for key in POLICY_ORDER:
        if key not in policies:
            continue
        pnl = policies[key]["net_pnl_usd"]
        filled = max(1, round(abs(pnl) / max_abs * bar_width)) if pnl != 0 else 0
        if pnl > 0:
            bar = Text("█" * filled, style="green")
        elif pnl < 0:
            bar = Text("█" * filled, style="red")
        else:
            bar = Text("▏ (flat)", style="yellow")
        table.add_row(POLICY_LABELS[key], bar, pnl_text(pnl, " $"))
    return Panel(table, title="[bold cyan]Net P&L Visual Comparison[/]", border_style="cyan")


def build_replay_renderables(data: dict, cmd_line: str) -> list[object]:
    """Create Rich tables and panels for a replay.py JSON payload."""
    params = data.get("parameters", {})
    brier_test = data.get("test_brier", 0.0)
    brier_prior = data.get("prior_brier", 0.0)
    brier_delta = brier_prior - brier_test
    brier_style = "green" if brier_delta > 0 else "yellow"

    meta = Table(box=box.SIMPLE, show_header=False, expand=True, padding=(0, 1))
    meta.add_column("K1", style="cyan bold", width=16)
    meta.add_column("V1", style="white")
    meta.add_column("K2", style="cyan bold", width=18)
    meta.add_column("V2", style="white")
    meta.add_row(
        "Command", f"[dim]{cmd_line}[/]",
        "Input File", f"[bold]{data.get('input', '?')}[/] ({data.get('sha256', '')[:12]}…)",
    )
    meta.add_row(
        "Events", f"{data.get('events', 0):,} total / {data.get('test_events', 0):,} test",
        "Train / Test", f"{data.get('training_seconds', 0):,}s / {data.get('test_seconds', 0):,}s",
    )
    meta.add_row(
        "Parameters",
        f"lag={params.get('lag_ms')}ms  queue={params.get('queue_scale')}x  "
        f"fee=${params.get('fee')}  cap={params.get('cap')}  clip={params.get('clip')}",
        "1s Brier Score",
        f"[{brier_style}]{brier_test:.6f}[/] (prior {brier_prior:.6f}, Δ {brier_delta:+.6f})",
    )
    header_panel = Panel(meta, title="[bold white]Replay Run Summary[/]", border_style="blue")

    policies = data.get("policies", {})
    best_key = max(policies, key=lambda k: policies[k]["net_pnl_usd"]) if policies else None

    tbl = Table(box=box.ROUNDED, expand=True, header_style="bold cyan")
    tbl.add_column("Policy", style="bold")
    tbl.add_column("Fills", justify="right")
    tbl.add_column("Shares", justify="right")
    tbl.add_column("Net P&L ($)", justify="right")
    tbl.add_column("Max DD ($)", justify="right")
    tbl.add_column("Peak |Inv|", justify="right")
    tbl.add_column("End Inv", justify="right")
    tbl.add_column("1s Markout (¢/sh)", justify="right")

    for key in POLICY_ORDER:
        if key not in policies:
            continue
        p = policies[key]
        label = POLICY_LABELS[key] + (" ★" if key == best_key else "")
        mk = p.get("net_1s_markout_cents_per_share")
        mk_text = Text(f"{mk:+.4f}", style="green" if mk > 0 else "red") if mk is not None else Text("—", style="dim")
        tbl.add_row(
            Text(label, style="bold cyan" if key == best_key else "white"),
            str(p["fill_events"]),
            str(p["shares_filled"]),
            pnl_text(p["net_pnl_usd"]),
            f"{p['max_drawdown_usd']:.3f}",
            str(p["peak_abs_inventory"]),
            str(p["pre_liquidation_inventory"]),
            mk_text,
        )

    notes: list[str] = []
    if "inventory" in policies and "adaptive" in policies:
        if policies["inventory"] == policies["adaptive"]:
            notes.append("• [yellow]Adaptive (1s dir)[/] matched [white]Soft Inventory[/] identically (0.45 risk threshold never triggered).")
        else:
            diff = policies["adaptive"]["net_pnl_usd"] - policies["inventory"]["net_pnl_usd"]
            notes.append(f"• [cyan]Adaptive (1s dir)[/] shifted P&L by {diff:+.3f} USD vs Soft Inventory.")
    if "execution_filtered" in policies:
        ef = policies["execution_filtered"]
        if ef["shares_filled"] == 0:
            notes.append("• [yellow]Execution Filtered[/] filled 0 shares (no cell had positive historical net 1s markout).")
        else:
            notes.append(
                f"• [green]Execution Filtered[/] filled {ef['shares_filled']} shares with "
                f"{ef['net_pnl_usd']:+.3f} USD P&L and {ef['max_drawdown_usd']:.3f} USD max drawdown."
            )
    insight_panel = Panel("\n".join(notes) or "Run complete.", title="[bold]Key Takeaways[/]", border_style="dim")
    return [header_panel, tbl, build_pnl_bars(policies), insight_panel]


def build_saved_benchmarks_renderables() -> list[object]:
    """Load and compare example_replay.json, example_msft.json, and example_stress.json."""
    files = [
        ("AAPL (Standard)", BASE_DIR / "example_replay.json"),
        ("MSFT (Standard)", BASE_DIR / "example_msft.json"),
        ("AAPL Stress (100ms, 2x)", BASE_DIR / "example_stress.json"),
    ]
    loaded: list[tuple[str, dict]] = []
    for label, path in files:
        if path.exists():
            loaded.append((label, json.loads(path.read_text(encoding="utf-8"))))

    if not loaded:
        return [Panel("[red]No example_*.json benchmark files found in workspace.[/]", title="Saved Benchmarks")]

    tbl = Table(
        title="[bold cyan]Saved Reference Benchmarks (from example_*.json)[/]",
        box=box.ROUNDED,
        expand=True,
        header_style="bold cyan",
    )
    tbl.add_column("Policy", style="bold white")
    for label, _ in loaded:
        tbl.add_column(label, justify="right")

    for key in POLICY_ORDER:
        row: list[object] = [POLICY_LABELS[key]]
        for _, data in loaded:
            p = data["policies"][key]
            cell = Text()
            cell.append_text(pnl_text(p["net_pnl_usd"], " $"))
            cell.append(f"  ({p['shares_filled']} sh)", style="dim")
            row.append(cell)
        tbl.add_row(*row)

    meta_tbl = Table(box=box.SIMPLE, expand=True, header_style="bold")
    meta_tbl.add_column("Benchmark")
    meta_tbl.add_column("Input", style="dim")
    meta_tbl.add_column("Events", justify="right")
    meta_tbl.add_column("Lag / Queue", justify="right")
    meta_tbl.add_column("Test Brier", justify="right")
    meta_tbl.add_column("Prior Brier", justify="right")
    for label, d in loaded:
        prm = d["parameters"]
        meta_tbl.add_row(
            label,
            d["input"],
            f"{d['events']:,}",
            f"{prm['lag_ms']}ms / {prm['queue_scale']}x",
            f"{d['test_brier']:.6f}",
            f"{d['prior_brier']:.6f}",
        )

    tip = Panel(
        "Click any command in the left menu (or press [bold cyan]1–8[/]) to execute live runs.\n"
        "You can also click [bold cyan]Custom Replay[/] to tune lag, queue scale, fee, cap, clip, and threshold.",
        title="[bold green]Welcome to Market-Making ITR Terminal UI[/]",
        border_style="green",
    )
    return [tip, tbl, Panel(meta_tbl, title="[bold]Benchmark Metadata[/]", border_style="blue")]


def build_unittest_renderables(returncode: int, stdout: str, stderr: str) -> list[object]:
    """Parse unittest -v output into a styled status summary + per-test table."""
    combined = (stderr + "\n" + stdout).strip()
    lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
    tbl = Table(box=box.ROUNDED, expand=True, header_style="bold cyan")
    tbl.add_column("Test Case", style="white")
    tbl.add_column("Result", justify="center", width=10)

    pattern = re.compile(r"^(test_\S+)\s+\([^)]+\)\s+\.\.\.\s+(ok|FAIL|ERROR|skipped.*)$")
    summary_line = ""
    for ln in lines:
        m = pattern.match(ln)
        if m:
            name, status = m.groups()
            badge = Text("PASS", style="bold green") if status == "ok" else Text(status.upper(), style="bold red")
            tbl.add_row(name, badge)
        elif ln.startswith("Ran "):
            summary_line = ln

    passed = returncode == 0
    banner = Panel(
        f"[{'bold green' if passed else 'bold red'}]"
        f"{'ALL TESTS PASSED' if passed else 'TEST FAILURES DETECTED'}[/]"
        + (f"  —  [white]{summary_line}[/]" if summary_line else ""),
        title="[bold]python -m unittest discover -s tests -v[/]",
        border_style="green" if passed else "red",
    )
    out: list[object] = [banner, tbl]
    if not passed or not tbl.row_count:
        out.append(Panel(Text(combined), title="Raw Output", border_style="red" if not passed else "dim"))
    return out


def build_advisor_renderables(cmd_line: str, returncode: int, stdout: str, stderr: str) -> list[object]:
    """Render advisor.py JSON output or pause/error details."""
    raw = stdout.strip() or stderr.strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return [
            Panel(
                Text(f"Command: {cmd_line}\nExit code: {returncode}\n\n{raw}"),
                title="[bold red]IEX Advisor Output[/]",
                border_style="red",
            )
        ]

    is_paused = data.get("action") == "pause" or data.get("status") == "rejected"
    border = "yellow" if is_paused else "green"
    tbl = Table(box=box.SIMPLE, show_header=False, expand=True)
    tbl.add_column("Field", style="bold cyan", width=24)
    tbl.add_column("Value", style="white")
    tbl.add_row("Command", f"[dim]{cmd_line}[/]")
    for k, v in data.items():
        if k in ("bid", "ask") and isinstance(v, (int, float)):
            tbl.add_row(k, f"[bold green]${v:.4f}[/]")
        elif k in ("reason", "status", "action"):
            style = "bold yellow" if is_paused else "bold green"
            tbl.add_row(k, f"[{style}]{v}[/]")
        else:
            tbl.add_row(k, str(v))

    items: list[object] = [Panel(tbl, title="[bold]IEX Advisor Response[/]", border_style=border)]
    if not alpaca_configured():
        items.append(
            Panel(
                "Environment variables [bold cyan]APCA_API_KEY_ID[/] and [bold cyan]APCA_API_SECRET_KEY[/] are not set.\n"
                "Set them in PowerShell before launching [bold]python src/cli_ui.py[/] to fetch live IEX quotes.",
                title="[bold yellow]Alpaca Credentials Missing[/]",
                border_style="yellow",
            )
        )
    return items


@dataclass
class MenuItem:
    key: str
    label: str
    hint: str
    handler: Callable[[], None]


@dataclass
class AppState:
    selected_idx: int = 5  # Default highlight: View Saved Benchmarks
    scroll_y: int = 0
    busy: bool = False
    status_text: str = "Ready"
    status_style: str = "class:status-ok"
    renderables: list[object] = field(default_factory=build_saved_benchmarks_renderables)
    last_raw_json: dict | None = None
    modal_mode: str | None = None  # None | "custom_replay" | "advisor_advise"
    custom_zip_idx: int = 0
    cached_width: int = 0
    cached_ansi: ANSI | None = None
    cached_version: int = 0
    render_version: int = 1


class MarketMakerTUI:
    def __init__(self, app_input=None, app_output=None) -> None:
        self.state = AppState()
        self.zips = discover_lobster_zips()
        self.menu_items = self._build_menu_items()
        self.kb = self._build_keybindings()
        self._init_dialogs()
        self.app = self._build_application(app_input=app_input, app_output=app_output)

    def _build_menu_items(self) -> list[MenuItem]:
        aapl_zip = pick_zip("AAPL")
        msft_zip = pick_zip("MSFT")
        return [
            MenuItem("1", "Run Unit Tests", "unittest discover", self.run_tests),
            MenuItem(
                "2",
                "Replay AAPL (Std)",
                aapl_zip.name if aapl_zip else "Missing AAPL ZIP",
                lambda: self.run_replay(pick_zip("AAPL"), 10, 1.0),
            ),
            MenuItem(
                "3",
                "Replay MSFT (Std)",
                msft_zip.name if msft_zip else "Missing MSFT ZIP",
                lambda: self.run_replay(pick_zip("MSFT"), 10, 1.0),
            ),
            MenuItem(
                "4",
                "Replay AAPL Stress",
                "lag=100ms, queue=2x",
                lambda: self.run_replay(pick_zip("AAPL"), 100, 2.0),
            ),
            MenuItem("5", "Custom Replay…", "Pick ZIP & parameters", self.open_custom_replay),
            MenuItem("6", "Saved Benchmarks", "Compare example_*.json", self.show_saved_benchmarks),
            MenuItem("7", "IEX Advisor: Advise", "Query passive quotes", self.open_advisor_dialog),
            MenuItem("8", "IEX Advisor: Update", "Train/validate IEX", self.run_advisor_update),
            MenuItem("Q", "Quit", "Exit terminal UI", self.quit_app),
        ]

    def _init_dialogs(self) -> None:
        self.in_lag = TextArea(text="10", multiline=False, height=1)
        self.in_queue = TextArea(text="1", multiline=False, height=1)
        self.in_fee = TextArea(text="0.003", multiline=False, height=1)
        self.in_cap = TextArea(text="10", multiline=False, height=1)
        self.in_clip = TextArea(text="2", multiline=False, height=1)
        self.in_thresh = TextArea(text="0.45", multiline=False, height=1)

        self.in_symbol = TextArea(text="AAPL", multiline=False, height=1)
        self.in_inv = TextArea(text="3", multiline=False, height=1)
        self.in_adv_cap = TextArea(text="10", multiline=False, height=1)

        self.custom_dialog = Dialog(
            title="Custom Replay Parameters",
            body=HSplit(
                [
                    Label(text=self._zip_label_text),
                    VSplit([Button(text="◀ Prev ZIP", handler=lambda: self._cycle_zip(-1)),
                            Button(text="Next ZIP ▶", handler=lambda: self._cycle_zip(1))], padding=2),
                    VSplit([Label(text="Lag (ms):      ", width=16), self.in_lag]),
                    VSplit([Label(text="Queue scale:   ", width=16), self.in_queue]),
                    VSplit([Label(text="Fee ($/sh):    ", width=16), self.in_fee]),
                    VSplit([Label(text="Hard cap:      ", width=16), self.in_cap]),
                    VSplit([Label(text="Order clip:    ", width=16), self.in_clip]),
                    VSplit([Label(text="Dir threshold: ", width=16), self.in_thresh]),
                ],
                padding=1,
            ),
            buttons=[
                Button(text="Run Replay", handler=self._submit_custom_replay),
                Button(text="Cancel", handler=self._close_modal),
            ],
            with_background=True,
        )

        self.advisor_dialog = Dialog(
            title="IEX Advisor — Query Passive Quotes",
            body=HSplit(
                [
                    VSplit([Label(text="Symbol:        ", width=16), self.in_symbol]),
                    VSplit([Label(text="Inventory:     ", width=16), self.in_inv]),
                    VSplit([Label(text="Hard cap:      ", width=16), self.in_adv_cap]),
                ],
                padding=1,
            ),
            buttons=[
                Button(text="Run Advise", handler=self._submit_advisor_advise),
                Button(text="Cancel", handler=self._close_modal),
            ],
            with_background=True,
        )

    def _zip_label_text(self) -> str:
        if not self.zips:
            return "ZIP File: (none found in folder)"
        p = self.zips[self.state.custom_zip_idx % len(self.zips)]
        return f"ZIP File ({self.state.custom_zip_idx + 1}/{len(self.zips)}): {p.name}"

    def _cycle_zip(self, step: int) -> None:
        if self.zips:
            self.state.custom_zip_idx = (self.state.custom_zip_idx + step) % len(self.zips)

    def _close_modal(self) -> None:
        self.state.modal_mode = None
        self.app.layout.focus(self.menu_window)

    def open_custom_replay(self) -> None:
        self.zips = discover_lobster_zips()
        self.state.modal_mode = "custom_replay"
        self.app.layout.focus(self.in_lag)

    def open_advisor_dialog(self) -> None:
        self.state.modal_mode = "advisor_advise"
        self.app.layout.focus(self.in_symbol)

    def _submit_custom_replay(self) -> None:
        self.zips = discover_lobster_zips()
        if not self.zips:
            self._close_modal()
            self._set_error("No LOBSTER ZIP files found in workspace.")
            return
        zip_path = self.zips[self.state.custom_zip_idx % len(self.zips)]
        try:
            lag = int(self.in_lag.text.strip())
            qscale = float(self.in_queue.text.strip())
            fee = float(self.in_fee.text.strip())
            cap = int(self.in_cap.text.strip())
            clip = int(self.in_clip.text.strip())
            thresh = float(self.in_thresh.text.strip())
        except ValueError as exc:
            self._close_modal()
            self._set_error(f"Invalid numeric parameter: {exc}")
            return
        self._close_modal()
        self.run_replay(zip_path, lag, qscale, fee, cap, clip, thresh)

    def _submit_advisor_advise(self) -> None:
        symbol = (self.in_symbol.text.strip() or "AAPL").upper()
        try:
            inv = int(self.in_inv.text.strip())
            cap = int(self.in_adv_cap.text.strip())
        except ValueError as exc:
            self._close_modal()
            self._set_error(f"Invalid integer parameter: {exc}")
            return
        self._close_modal()
        cmd = [sys.executable, str(SRC_DIR / "advisor.py"), "advise", "--symbol", symbol, "--inventory", str(inv), "--cap", str(cap)]
        pretty_cmd = f"python src/advisor.py advise --symbol {symbol} --inventory {inv} --cap {cap}"
        self._run_async(
            f"Querying IEX advisor for {symbol}…",
            cmd,
            lambda rc, out, err: (
                build_advisor_renderables(pretty_cmd, rc, out, err),
                "Advisor Complete" if rc == 0 else "Advisor Paused",
                "class:status-ok" if rc == 0 else "class:status-warn",
            ),
        )

    def _set_results(self, renderables: list[object], status: str, style: str = "class:status-ok") -> None:
        self.state.renderables = renderables
        self.state.scroll_y = 0
        self.state.render_version += 1
        self.state.status_text = status
        self.state.status_style = style
        self.app.invalidate()

    def _set_error(self, message: str) -> None:
        self._set_results([Panel(Text(message, style="bold red"), title="Error", border_style="red")], "Error", "class:status-err")

    def _run_async(
        self,
        busy_msg: str,
        cmd: list[str],
        on_done: Callable[[int, str, str], tuple[list[object], str, str]],
    ) -> None:
        if self.state.busy:
            return
        self.state.busy = True
        self.state.status_text = busy_msg
        self.state.status_style = "class:status-busy"
        self.app.invalidate()

        def worker() -> None:
            try:
                proc = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True)
                renderables, status, style = on_done(proc.returncode, proc.stdout, proc.stderr)
            except Exception as exc:  # pragma: no cover - defensive UI guard
                renderables = [Panel(Text(str(exc), style="bold red"), title="Execution Error", border_style="red")]
                status, style = "Error", "class:status-err"
            finally:
                self.state.busy = False
            self._set_results(renderables, status, style)

        threading.Thread(target=worker, daemon=True).start()

    def run_tests(self) -> None:
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]

        def handle(rc: int, out: str, err: str) -> tuple[list[object], str, str]:
            m = re.search(r"Ran (\d+) tests?", err + "\n" + out)
            count = m.group(1) if m else "all"
            return (
                build_unittest_renderables(rc, out, err),
                f"Tests Passed ({count})" if rc == 0 else "Tests Failed",
                "class:status-ok" if rc == 0 else "class:status-err",
            )

        self._run_async("Running unit & invariant tests…", cmd, handle)

    def run_replay(
        self,
        zip_path: Path | None,
        lag_ms: int = 10,
        queue_scale: float = 1.0,
        fee: float = 0.003,
        cap: int = 10,
        clip: int = 2,
        threshold: float = 0.45,
    ) -> None:
        if zip_path is None or not zip_path.exists():
            self._set_error(
                "Matching LOBSTER ZIP file not found in:\n"
                f"{BASE_DIR}\n\n"
                "Download LOBSTER_SampleFile_AAPL_2012-06-21_10.zip or MSFT into this folder, "
                "or use Custom Replay to select an available ZIP."
            )
            return

        args = [
            zip_path.name,
            "--lag-ms", str(lag_ms),
            "--queue-scale", str(queue_scale),
            "--fee", str(fee),
            "--cap", str(cap),
            "--clip", str(clip),
            "--threshold", str(threshold),
        ]
        cmd = [sys.executable, str(SRC_DIR / "replay.py"), *args]
        pretty_cmd = "python src/replay.py " + " ".join(args)

        def handle(rc: int, out: str, err: str) -> tuple[list[object], str, str]:
            if rc != 0:
                return (
                    [Panel(Text(f"$ {pretty_cmd}\n\n{err or out}", style="red"), title="Replay Failed", border_style="red")],
                    "Replay Failed",
                    "class:status-err",
                )
            data = json.loads(out)
            self.state.last_raw_json = data
            return build_replay_renderables(data, pretty_cmd), f"Replay Complete: {zip_path.name}", "class:status-ok"

        self._run_async(f"Replaying {zip_path.name}…", cmd, handle)

    def show_saved_benchmarks(self) -> None:
        self._set_results(build_saved_benchmarks_renderables(), "Showing Saved Benchmarks", "class:status-ok")

    def run_advisor_update(self) -> None:
        cmd = [sys.executable, str(SRC_DIR / "advisor.py"), "update", "--symbol", "AAPL"]
        pretty_cmd = "python src/advisor.py update --symbol AAPL"
        self._run_async(
            "Updating IEX advisor (AAPL)…",
            cmd,
            lambda rc, out, err: (
                build_advisor_renderables(pretty_cmd, rc, out, err),
                "Advisor Updated" if rc == 0 else "Advisor Paused",
                "class:status-ok" if rc == 0 else "class:status-warn",
            ),
        )

    def quit_app(self) -> None:
        self.app.exit()

    def _activate_index(self, idx: int) -> None:
        self.state.selected_idx = idx % len(self.menu_items)
        self.menu_items[self.state.selected_idx].handler()

    def _make_click(self, callback: Callable[[], None]) -> Callable[[MouseEvent], None]:
        def handler(event: MouseEvent) -> None:
            if event.event_type == MouseEventType.MOUSE_UP and event.button == MouseButton.LEFT:
                callback()
        return handler

    def _header_fragments(self) -> StyleAndTextTuples:
        return [
            ("class:header-brand", "  ◆ MARKET-MAKING ITR  "),
            ("class:header-sep", "│"),
            ("class:header-sub", " Interactive Terminal UI  "),
            ("", "   "),
            (self.state.status_style, f" ● {self.state.status_text} "),
        ]

    def _toolbar_fragments(self) -> StyleAndTextTuples:
        pills = [
            (" ▶ Run Selected ", lambda: self._activate_index(self.state.selected_idx)),
            (" 🧪 Tests ", self.run_tests),
            (" ⚙ Custom Replay ", self.open_custom_replay),
            (" 📊 Benchmarks ", self.show_saved_benchmarks),
            (" ✕ Quit ", self.quit_app),
        ]
        out: StyleAndTextTuples = [("class:toolbar-bg", " Clickable Actions: ")]
        for text, cb in pills:
            out.append(("class:pill", text, self._make_click(cb)))
            out.append(("class:toolbar-bg", "  "))
        return out

    def _menu_fragments(self) -> StyleAndTextTuples:
        out: StyleAndTextTuples = []
        for idx, item in enumerate(self.menu_items):
            selected = idx == self.state.selected_idx
            row_style = "class:menu-selected" if selected else "class:menu-item"
            key_style = "class:menu-key-sel" if selected else "class:menu-key"
            hint_style = "class:menu-hint-sel" if selected else "class:menu-hint"
            prefix = " ▶ " if selected else "   "
            cb = self._make_click(lambda i=idx: self._activate_index(i))
            out.append((row_style, prefix, cb))
            out.append((key_style, f"[{item.key}]", cb))
            out.append((row_style, f" {item.label:<21}\n", cb))
            out.append((hint_style, f"       {item.hint:<21}\n", cb))
        return out

    def _env_fragments(self) -> StyleAndTextTuples:
        self.zips = discover_lobster_zips()
        out: StyleAndTextTuples = [("class:env-title", " Detected LOBSTER ZIPs:\n")]
        if self.zips:
            for zp in self.zips[:4]:
                out.append(("class:env-ok", f"  ✓ {zp.name[:26]}\n"))
        else:
            out.append(("class:env-warn", "  ! None found\n"))
        out.append(("class:env-title", "\n Alpaca IEX Keys:\n"))
        if alpaca_configured():
            out.append(("class:env-ok", "  ✓ Configured\n"))
        else:
            out.append(("class:env-warn", "  ○ Not set (offline mode)\n"))
        return out

    def _clamp_scroll(self) -> int:
        info = self.result_window.render_info
        if info is not None:
            limit = max(0, info.content_height - info.window_height)
            self.state.scroll_y = max(0, min(self.state.scroll_y, limit))
        else:
            self.state.scroll_y = max(0, self.state.scroll_y)
        return self.state.scroll_y

    def _result_fragments(self) -> StyleAndTextTuples:
        info = self.result_window.render_info
        width = (info.window_width - 2) if info is not None else 86
        if (
            self.state.cached_ansi is None
            or self.state.cached_version != self.state.render_version
            or abs(self.state.cached_width - width) > 2
        ):
            self.state.cached_ansi = render_rich_to_ansi(self.state.renderables, width)
            self.state.cached_width = width
            self.state.cached_version = self.state.render_version

        base = self.state.cached_ansi.__pt_formatted_text__()

        def on_scroll(event: MouseEvent) -> None:
            if event.event_type == MouseEventType.SCROLL_DOWN:
                self.state.scroll_y += 3
                self._clamp_scroll()
            elif event.event_type == MouseEventType.SCROLL_UP:
                self.state.scroll_y = max(0, self.state.scroll_y - 3)

        return [(style, text, on_scroll) for style, text, *_ in base]

    def _footer_fragments(self) -> StyleAndTextTuples:
        return [
            ("class:footer", " Mouse: Click any menu item or action pill, wheel to scroll  │  "
                             "Keys: ↑/↓ Navigate  Enter Run  1–8 Quick-Run  PgUp/PgDn Scroll  Q Quit "),
        ]

    def _build_keybindings(self) -> KeyBindings:
        kb = KeyBindings()
        in_modal = Condition(lambda: self.state.modal_mode is not None)
        not_modal = ~in_modal

        @kb.add("c-c")
        def _ctrl_c(_event) -> None:
            self.quit_app()

        @kb.add("q", filter=not_modal)
        @kb.add("Q", filter=not_modal)
        def _quit(_event) -> None:
            self.quit_app()

        @kb.add("escape", filter=in_modal)
        def _esc(_event) -> None:
            self._close_modal()

        @kb.add("up", filter=not_modal)
        def _up(_event) -> None:
            self.state.selected_idx = (self.state.selected_idx - 1) % len(self.menu_items)

        @kb.add("down", filter=not_modal)
        def _down(_event) -> None:
            self.state.selected_idx = (self.state.selected_idx + 1) % len(self.menu_items)

        @kb.add("enter", filter=not_modal)
        def _enter(_event) -> None:
            self._activate_index(self.state.selected_idx)

        @kb.add("pagedown", filter=not_modal)
        def _pgdn(_event) -> None:
            self.state.scroll_y += 8

        @kb.add("pageup", filter=not_modal)
        def _pgup(_event) -> None:
            self.state.scroll_y = max(0, self.state.scroll_y - 8)

        for idx in range(8):
            digit = str(idx + 1)

            @kb.add(digit, filter=not_modal)
            def _hotkey(_event, target=idx) -> None:
                self._activate_index(target)

        return kb

    def _build_application(self, app_input=None, app_output=None) -> Application:
        self.menu_window = Window(
            content=FormattedTextControl(self._menu_fragments, focusable=True),
            always_hide_cursor=True,
        )
        self.result_window = Window(
            content=FormattedTextControl(self._result_fragments, focusable=True),
            get_vertical_scroll=lambda _w: self._clamp_scroll(),
            right_margins=[ScrollbarMargin(display_arrows=True)],
            always_hide_cursor=True,
            wrap_lines=False,
        )

        sidebar = HSplit(
            [
                Frame(self.menu_window, title="Commands (Click / 1-8)", width=D.exact(33)),
                Frame(
                    Window(content=FormattedTextControl(self._env_fragments), always_hide_cursor=True),
                    title="Environment",
                    width=D.exact(33),
                    height=D(min=7, max=9),
                ),
            ]
        )

        main_area = HSplit(
            [
                Window(
                    content=FormattedTextControl(self._toolbar_fragments),
                    height=D.exact(1),
                    style="class:toolbar-bg",
                    always_hide_cursor=True,
                ),
                Frame(self.result_window, title="Results & Analytics"),
            ]
        )

        root = FloatContainer(
            content=HSplit(
                [
                    Window(
                        content=FormattedTextControl(self._header_fragments),
                        height=D.exact(1),
                        style="class:header",
                        align=WindowAlign.LEFT,
                        always_hide_cursor=True,
                    ),
                    VSplit([sidebar, main_area]),
                    Window(
                        content=FormattedTextControl(self._footer_fragments),
                        height=D.exact(1),
                        style="class:footer",
                        always_hide_cursor=True,
                    ),
                ]
            ),
            floats=[
                Float(
                    content=ConditionalContainer(
                        content=self.custom_dialog,
                        filter=Condition(lambda: self.state.modal_mode == "custom_replay"),
                    )
                ),
                Float(
                    content=ConditionalContainer(
                        content=self.advisor_dialog,
                        filter=Condition(lambda: self.state.modal_mode == "advisor_advise"),
                    )
                ),
            ],
        )

        style = Style.from_dict(
            {
                "header": "bg:#0f172a #f8fafc",
                "header-brand": "bg:#0284c7 #ffffff bold",
                "header-sep": "bg:#0f172a #475569",
                "header-sub": "bg:#0f172a #cbd5e1",
                "status-ok": "bg:#14532d #86efac bold",
                "status-busy": "bg:#78350f #fde047 bold",
                "status-warn": "bg:#713f12 #fef08a bold",
                "status-err": "bg:#7f1d1d #fca5a5 bold",
                "toolbar-bg": "bg:#1e293b #cbd5e1",
                "pill": "bg:#0369a1 #ffffff bold",
                "menu-item": "#e2e8f0",
                "menu-selected": "bg:#1e293b #38bdf8 bold",
                "menu-key": "#38bdf8 bold",
                "menu-key-sel": "bg:#1e293b #facc15 bold",
                "menu-hint": "#64748b",
                "menu-hint-sel": "bg:#1e293b #94a3b8",
                "env-title": "#94a3b8 bold",
                "env-ok": "#4ade80",
                "env-warn": "#fbbf24",
                "footer": "bg:#0f172a #94a3b8",
                "frame.border": "#334155",
                "frame.label": "#38bdf8 bold",
                "dialog": "bg:#0f172a #f8fafc",
                "dialog frame.label": "#38bdf8 bold",
                "button.focused": "bg:#0284c7 #ffffff bold",
            }
        )

        return Application(
            layout=root_layout(root),
            key_bindings=self.kb,
            style=style,
            mouse_support=True,
            full_screen=True,
            input=app_input,
            output=app_output,
        )

    def run(self) -> None:
        self.app.run()


def root_layout(container):
    from prompt_toolkit.layout.layout import Layout
    return Layout(container)


def main() -> None:
    MarketMakerTUI().run()


if __name__ == "__main__":
    main()
