"""The dashboard's server: answers the web page's requests with data from the database.

It only works on this computer (127.0.0.1). The only thing it can change is the kill switch.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from ..config import Settings
from ..db import Database, iso

STATIC = Path(__file__).parent / "static"


class KillRequest(BaseModel):
    """What the dashboard sends when you press the kill-switch button: on/off and a reason."""

    on: bool
    reason: str = Field(default="set from dashboard", max_length=500)


def _s(x: Decimal) -> str:
    """Turn a number into text with 6 decimals, so the web page shows exact values."""
    return format(x.quantize(Decimal("0.000001")), "f")


def create_app(settings: Settings) -> FastAPI:
    """Build the dashboard web server. Each `@app.get` below is one address the page asks for data."""
    app = FastAPI(title="autobot dashboard", docs_url=None, redoc_url=None, openapi_url=None)

    # Blocks DNS-rebinding: a hostile web page cannot reach the dashboard under its own hostname.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    def db() -> Database:
        # A connection per request keeps this safe across threads; SQLite WAL lets the bot write meanwhile.
        """Open the database for one request. A fresh connection each time keeps things simple and safe."""
        return Database(settings.db_path)

    @app.middleware("http")
    async def same_origin_writes(request: Request, call_next):  # type: ignore[no-untyped-def]
        """Security: refuse button presses that come from another website."""
        if request.method not in ("GET", "HEAD"):
            origin = request.headers.get("origin")
            host = request.headers.get("host", "")
            if origin is not None and origin.split("://", 1)[-1] != host:
                return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        return await call_next(request)

    @app.get("/")
    def index() -> FileResponse:
        """Send the dashboard web page itself (index.html)."""
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/summary")
    def summary() -> dict[str, Any]:
        """Everything for the top cards: balance, position, profit and loss, kill switch state."""
        d = db()
        try:
            start = Decimal(d.get_state("starting_cash") or str(settings.starting_cash_usd))
            pf = d.replay_portfolio(start)
            last = d.last_price()
            mark = Decimal(last["price"]) if last else Decimal(0)
            now = datetime.now(timezone.utc)
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            day_start = d.equity_at_or_before(iso(midnight))
            if day_start is None:
                day_start = start
            equity = pf.equity(mark) if last else start
            return {
                "mode": "paper",
                "market": settings.market_label,
                "strategy": settings.strategy,
                "base_symbol": settings.base_symbol,
                "quote_symbol": settings.quote_symbol,
                "price_source": last["source"] if last else None,
                "last_price": _s(mark) if last else None,
                "last_price_ts": last["ts"] if last else None,
                "starting_cash": _s(start),
                "cash": _s(pf.cash),
                "position_qty": format(pf.qty, "f"),
                "avg_entry": _s(pf.avg_entry),
                "position_value": _s(pf.position_value(mark)),
                "equity": _s(equity),
                "realized_pnl": _s(pf.realized_pnl),
                "unrealized_pnl": _s(pf.unrealized_pnl(mark)),
                "fees_paid": _s(pf.fees_paid),
                "net_pnl": _s(equity - start),
                "day_pnl": _s(equity - day_start),
                "trade_count": pf.trade_count,
                "kill_switch": d.kill_switch_on(),
                "kill_reason": d.get_state("kill_reason", ""),
                "limits": {
                    "max_trade_usd": _s(settings.max_trade_usd),
                    "max_position_usd": _s(settings.max_position_usd),
                    "daily_loss_limit_usd": _s(settings.daily_loss_limit_usd),
                },
                "server_time": iso(now),
            }
        finally:
            d.close()

    def _limit(n: int) -> int:
        """Keep a requested row count between 1 and 2000 so nobody can ask for millions of rows."""
        return max(1, min(n, 2000))

    @app.get("/api/trades")
    def trades(limit: int = 100) -> list[dict[str, Any]]:
        """The most recent trades, newest first."""
        d = db()
        try:
            return d.query(
                "SELECT id, ts, side, qty, price, mid, notional, fee_usd, realized_pnl, reason, source "
                "FROM trades ORDER BY id DESC LIMIT ?",
                (_limit(limit),),
            )
        finally:
            d.close()

    @app.get("/api/equity")
    def equity(limit: int = 500) -> list[dict[str, Any]]:
        """Account value over time, oldest first, for the chart."""
        d = db()
        try:
            rows = d.query("SELECT ts, equity, mark FROM equity ORDER BY id DESC LIMIT ?", (_limit(limit),))
            return list(reversed(rows))
        finally:
            d.close()

    @app.get("/api/events")
    def events(limit: int = 50) -> list[dict[str, Any]]:
        """Recent messages from the bot (errors, warnings, kill switch changes), newest first."""
        d = db()
        try:
            return d.query("SELECT ts, level, message FROM events ORDER BY id DESC LIMIT ?", (_limit(limit),))
        finally:
            d.close()

    @app.post("/api/kill")
    def kill(req: KillRequest) -> dict[str, Any]:
        """Turn the kill switch on or off when you press the button on the page."""
        d = db()
        try:
            d.set_kill_switch(req.on, req.reason.strip() or "set from dashboard")
            return {"kill_switch": d.kill_switch_on()}
        finally:
            d.close()

    return app
