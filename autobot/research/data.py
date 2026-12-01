"""Price history for the lab: download hourly candles from OKX (public, no key) and save them as CSV."""

from __future__ import annotations

import csv
import http.client
import json
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BAR_SECONDS = {"15m": 900, "1H": 3600, "4H": 14400, "1D": 86400}


@dataclass(frozen=True)
class Candle:
    """One bar of price history: the open, high, low and close price for one hour (or other period)."""

    ts: int  # open time, ms since epoch (UTC)
    open: float
    high: float
    low: float
    close: float


class DataError(RuntimeError):
    """Something went wrong getting or reading price history."""


def parse_okx_candles(payload: Any) -> list[Candle]:
    """Parse /api/v5/market/history-candles. Rows are [ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm],
    newest first. Unconfirmed (still forming) candles are dropped."""
    if not isinstance(payload, dict) or str(payload.get("code")) != "0":
        msg = payload.get("msg") if isinstance(payload, dict) else "non-object response"
        raise DataError(f"OKX candles error: {msg}")
    out: list[Candle] = []
    for row in payload.get("data") or []:
        if not isinstance(row, list) or len(row) < 5:
            continue
        if len(row) >= 9 and str(row[8]) == "0":
            continue  # candle not closed yet
        try:
            c = Candle(int(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4]))
        except (TypeError, ValueError):
            continue
        if min(c.open, c.high, c.low, c.close) > 0:
            out.append(c)
    return out


def clean(candles: list[Candle]) -> list[Candle]:
    """Sort oldest first and drop duplicate timestamps."""
    seen: dict[int, Candle] = {c.ts: c for c in candles}
    return [seen[k] for k in sorted(seen)]


def fetch_okx_candles(
    base_url: str,
    inst_id: str,
    bar: str = "1H",
    days: int = 365,
    timeout: float = 15.0,
    pause: float = 0.15,
    endpoint: str = "history-candles",
) -> list[Candle]:
    """Download `days` of price history from OKX, 100 bars per request, oldest first.

    Uses OKX's public API, so no key is needed. Waits a little between requests to be polite.
    `endpoint` is "history-candles" (years back) or "candles" (only about the last 1,440 bars;
    the live bot uses it for just-finished hours, which it is meant for).
    """
    if endpoint not in ("history-candles", "candles"):
        raise DataError("endpoint must be history-candles or candles")
    if bar not in BAR_SECONDS:
        raise DataError(f"bar must be one of {', '.join(BAR_SECONDS)}")
    want_from = int(time.time() * 1000) - days * 86_400_000
    collected: list[Candle] = []
    after: int | None = None
    for _ in range(10_000):  # hard stop
        params = {"instId": inst_id, "bar": bar, "limit": "100"}
        if after is not None:
            params["after"] = str(after)  # return records older than this ts
        url = f"{base_url.rstrip('/')}/api/v5/market/{endpoint}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "autobot-research/0.1"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                page = parse_okx_candles(json.loads(resp.read().decode()))
        # OSError covers network errors and timeouts; HTTPException a cut-off reply;
        # ValueError covers replies that are not valid text or JSON.
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise DataError(f"could not download candles: {exc}") from exc
        if not page:
            break
        collected.extend(page)
        oldest = min(c.ts for c in page)
        if oldest <= want_from or (after is not None and oldest >= after):
            break
        after = oldest
        time.sleep(pause)  # stay well inside OKX's public rate limit
    return [c for c in clean(collected) if c.ts >= want_from]


def save_csv(candles: list[Candle], path: Path) -> None:
    """Save candles to a CSV file you can open in Excel."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["ts", "open", "high", "low", "close"])
        for c in candles:
            w.writerow([c.ts, c.open, c.high, c.low, c.close])


def load_csv(path: Path) -> list[Candle]:
    """Read candles back from a CSV file made by save_csv (sorted, duplicates removed)."""
    if not path.is_file():
        raise DataError(f"{path} not found. Run `autobot research fetch` first.")
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    try:
        candles = [
            Candle(int(r["ts"]), float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])) for r in rows
        ]
    except (KeyError, ValueError) as exc:
        raise DataError(f"{path} is not a candle CSV: {exc}") from exc
    return clean(candles)
