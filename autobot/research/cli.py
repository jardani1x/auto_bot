"""The `autobot research fetch | run | lessons` commands."""

from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from ..config import Settings
from .data import BAR_SECONDS, Candle, DataError, fetch_okx_candles, load_csv, save_csv
from .lab import Criteria, RunLog, UserBar, report, run_and_log
from .strategies import FAMILIES, Family, family

RESEARCH_DIR = Path("data") / "research"


def add_parser(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Add the `autobot research fetch | run | lessons` commands."""
    r = sub.add_parser("research", help="strategy lab: backtest candidates and log why they fail")
    rs = r.add_subparsers(dest="research_cmd", required=True)
    f = rs.add_parser("fetch", help="download OKX candles (public, no key)")
    f.add_argument("--days", type=int, default=365, help="how many days of history (e.g. 1460 = 4 years)")
    f.add_argument("--bar", default="1H", choices=sorted(BAR_SECONDS))
    f.add_argument("--inst", default=None, help="market, e.g. BTC-USDT (default: OKX_INST_ID, ETH-USDT)")
    run = rs.add_parser("run", help="evaluate every strategy and log the results")
    run.add_argument("--bar", default="1H", choices=sorted(BAR_SECONDS))
    run.add_argument("--inst", default=None, help="market, e.g. BTC-USDT (default: OKX_INST_ID, ETH-USDT)")
    run.add_argument("--csv", type=Path, default=None, help="candle CSV (default: the fetched file)")
    run.add_argument("--only", default=None, help="test only these strategies, comma separated, e.g. calm_trend,tsmom")
    run.add_argument(
        "--drop-last-days",
        type=int,
        default=0,
        help="leave out the most recent N days, e.g. 365 to test only on history you have not looked at yet",
    )
    run.add_argument(
        "--other",
        default=None,
        help="a second market to compare with, e.g. BTC-USDT when testing ETH (fetch it first). "
        "Needed by the strategies that compare two coins.",
    )
    run.add_argument("--min-return", type=float, default=5.0, help="your minimum return after fees, in %% (default 5)")
    run.add_argument(
        "--min-win-rate", type=float, default=40.0, help="your minimum share of winning trades, in %% (default 40)"
    )
    run.add_argument("--force", action="store_true", help="log again even if already tested on this data")
    rs.add_parser("lessons", help="show what every run so far has taught")


def market(s: Settings, inst: str | None) -> str:
    """The market to research: --inst if given (e.g. BTC-USDT), otherwise OKX_INST_ID from .env."""
    name = (inst or s.okx_inst_id).strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{2,15}-[A-Z0-9]{2,15}", name):
        raise ValueError(f"--inst must look like ETH-USDT or BTC-USDT, got {name!r}")
    return name


def shortlist(only: str | None) -> list[Family] | None:
    """Turn --only "calm_trend,tsmom" into those strategies plus buy-and-hold (always kept as the benchmark).

    Returns None (meaning: all strategies) when --only was not given.
    """
    if not only:
        return None
    names = [n.strip() for n in only.split(",") if n.strip()]
    valid = [f.name for f in FAMILIES if not f.benchmark]
    unknown = [n for n in names if n not in valid]
    if unknown:
        raise ValueError(f"unknown strategy {', '.join(unknown)}; choose from {', '.join(valid)}")
    return [family("buy_and_hold")] + [family(n) for n in names]


def line_up(candles: list[Candle], other: list[Candle]) -> tuple[list[Candle], list[float]]:
    """Keep only the hours both markets have, and return (this market's candles, the other's closes).

    Example: if ETH has an hour that BTC is missing, that hour is dropped so the two lists match.
    """
    other_close = {c.ts: c.close for c in other}
    kept = [c for c in candles if c.ts in other_close]
    return kept, [other_close[c.ts] for c in kept]


def day_text(ts_ms: int) -> str:
    """A candle time (milliseconds since 1970) as a date like 2023-01-31."""
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def csv_path(inst: str, bar: str) -> Path:
    """Where downloaded price history is saved, e.g. data/research/okx-ETH-USDT-1H.csv."""
    return RESEARCH_DIR / f"okx-{inst}-{bar}.csv"


def cost_rate(s: Settings) -> float:
    """Cost per side as a fraction: OKX taker fee plus slippage (OKX default 2 bps)."""
    slip = s.slippage_rate if s.feed == "okx" else 0.0002
    return float(s.okx_taker_fee_pct / 100) + float(slip)


def main(s: Settings, args: argparse.Namespace) -> int:
    """Run one research command: download history, test the strategies, or show the lessons."""
    log_path = RESEARCH_DIR / "runs.sqlite3"
    try:
        inst = market(s, getattr(args, "inst", None))
        families = shortlist(getattr(args, "only", None))
    except ValueError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 2
    if args.research_cmd == "fetch":
        try:
            candles = fetch_okx_candles(s.okx_base_url, inst, args.bar, args.days)
        except DataError as exc:
            print(f"FAILED: {exc}", file=sys.stderr)
            return 2
        if not candles:
            print("FAILED: OKX returned no candles", file=sys.stderr)
            return 2
        out = csv_path(inst, args.bar)
        save_csv(candles, out)
        print(
            f"saved {len(candles)} {args.bar} candles for {inst} "
            f"({day_text(candles[0].ts)} to {day_text(candles[-1].ts)}) to {out.resolve()}"
        )
        return 0

    log = RunLog(log_path)
    try:
        if args.research_cmd == "lessons":
            print(report_lessons_only(log))
            return 0
        path = args.csv or csv_path(inst, args.bar)
        try:
            candles = load_csv(path)
        except DataError as exc:
            print(f"FAILED: {exc}", file=sys.stderr)
            return 2
        other_closes = None
        other_inst = None
        if args.other:
            try:
                other_inst = market(s, args.other)
                if other_inst == inst:
                    raise ValueError("--other must be a different market from --inst")
                candles, other_closes = line_up(candles, load_csv(csv_path(other_inst, args.bar)))
            except (ValueError, DataError) as exc:
                print(f"FAILED: {exc}", file=sys.stderr)
                return 2
        if args.drop_last_days > 0 and candles:
            cutoff = candles[-1].ts - args.drop_last_days * 86_400_000
            candles = [c for c in candles if c.ts <= cutoff]
            if not candles:
                print("FAILED: --drop-last-days leaves no data", file=sys.stderr)
                return 2
            if other_closes is not None:
                other_closes = other_closes[: len(candles)]  # candles are oldest first, so this keeps them lined up
        if not candles:
            print("FAILED: no candles to test", file=sys.stderr)
            return 2
        print(f"testing {inst} from {day_text(candles[0].ts)} to {day_text(candles[-1].ts)} ({len(candles)} bars)")
        closes = [c.close for c in candles]
        bars_per_year = 365 * 86_400 / BAR_SECONDS[args.bar]
        data_id = f"okx|{inst}|{args.bar}|{candles[0].ts}|{candles[-1].ts}|{len(candles)}"
        if other_inst:
            data_id += f"|other={other_inst}"
        if families:
            data_id += "|only=" + ",".join(f.name for f in families if not f.benchmark)
        cr = cost_rate(s)
        try:
            result = run_and_log(
                log,
                closes,
                cr,
                bars_per_year,
                data_id,
                Criteria(),
                force=args.force,
                families=families,
                times=[c.ts for c in candles],
                other=other_closes,
                highs=[c.high for c in candles],
                lows=[c.low for c in candles],
            )
        except ValueError as exc:
            print(f"FAILED: {exc}", file=sys.stderr)
            return 2
        bar = UserBar(args.min_return / 100, args.min_win_rate / 100)
        text = report(result, log.lessons(), cr, bar)
        out = RESEARCH_DIR / f"report-{inst}.md"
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
