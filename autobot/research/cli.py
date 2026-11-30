"""The `autobot research fetch | run | lessons` commands."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ..config import Settings
from .data import BAR_SECONDS, DataError, fetch_okx_candles, load_csv, save_csv
from .lab import Criteria, RunLog, report, run_and_log

RESEARCH_DIR = Path("data") / "research"


def add_parser(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Add the `autobot research fetch | run | lessons` commands."""
    r = sub.add_parser("research", help="strategy lab: backtest candidates and log why they fail")
    rs = r.add_subparsers(dest="research_cmd", required=True)
    f = rs.add_parser("fetch", help="download OKX candles (public, no key)")
    f.add_argument("--days", type=int, default=365)
    f.add_argument("--bar", default="1H", choices=sorted(BAR_SECONDS))
    run = rs.add_parser("run", help="evaluate every strategy and log the results")
    run.add_argument("--bar", default="1H", choices=sorted(BAR_SECONDS))
    run.add_argument("--csv", type=Path, default=None, help="candle CSV (default: the fetched file)")
    run.add_argument("--force", action="store_true", help="log again even if already tested on this data")
    rs.add_parser("lessons", help="show what every run so far has taught")


def csv_path(s: Settings, bar: str) -> Path:
    """Where downloaded price history is saved, e.g. data/research/okx-ETH-USDT-1H.csv."""
    return RESEARCH_DIR / f"okx-{s.okx_inst_id}-{bar}.csv"


def cost_rate(s: Settings) -> float:
    """Cost per side as a fraction: OKX taker fee plus slippage (OKX default 2 bps)."""
    slip = s.slippage_rate if s.feed == "okx" else 0.0002
    return float(s.okx_taker_fee_pct / 100) + float(slip)


def main(s: Settings, args: argparse.Namespace) -> int:
    """Run one research command: download history, test the strategies, or show the lessons."""
    log_path = RESEARCH_DIR / "runs.sqlite3"
    if args.research_cmd == "fetch":
        try:
            candles = fetch_okx_candles(s.okx_base_url, s.okx_inst_id, args.bar, args.days)
        except DataError as exc:
            print(f"FAILED: {exc}", file=sys.stderr)
            return 2
        if not candles:
            print("FAILED: OKX returned no candles", file=sys.stderr)
            return 2
        out = csv_path(s, args.bar)
        save_csv(candles, out)
        print(f"saved {len(candles)} {args.bar} candles for {s.okx_inst_id} to {out.resolve()}")
        return 0

    log = RunLog(log_path)
    try:
        if args.research_cmd == "lessons":
            print(report_lessons_only(log))
            return 0
        path = args.csv or csv_path(s, args.bar)
        try:
            candles = load_csv(path)
        except DataError as exc:
            print(f"FAILED: {exc}", file=sys.stderr)
            return 2
        closes = [c.close for c in candles]
        bars_per_year = 365 * 86_400 / BAR_SECONDS[args.bar]
        data_id = f"okx|{s.okx_inst_id}|{args.bar}|{candles[0].ts}|{candles[-1].ts}|{len(candles)}"
        cr = cost_rate(s)
        try:
            result = run_and_log(log, closes, cr, bars_per_year, data_id, Criteria(), force=args.force)
        except ValueError as exc:
            print(f"FAILED: {exc}", file=sys.stderr)
            return 2
        text = report(result, log.lessons(), cr)
        out = RESEARCH_DIR / "report.md"
        out.write_text(text, encoding="utf-8")
        print(text)
        print(f"report saved to {out.resolve()}")
        return 0
    finally:
        log.close()


def report_lessons_only(log: RunLog) -> str:
    """Short text summary of what all past runs taught (passes and failure reasons)."""
    lessons = log.lessons()
    if not lessons:
        return "No runs logged yet. Run `autobot research fetch` then `autobot research run`."
    lines = []
    for name, d in sorted(lessons.items()):
        reasons = ", ".join(f"{k} x{v}" for k, v in sorted(d["reasons"].items())) or "no failures"
        lines.append(f"{name}: {d['passes']}/{d['runs']} passed; {reasons}{' (retired)' if d['retired'] else ''}")
    return "\n".join(lines)
