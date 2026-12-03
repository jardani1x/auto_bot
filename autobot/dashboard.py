"""A small read-only web page that shows what the bot is doing.

Open http://localhost:8080 in a browser while the bot runs. The page has no
buttons that trade and never shows your keys. It refreshes itself every 10 s.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .store import Store
from .strategies import make_strategy

from .config import BAR_SECONDS

PAGE = Path(__file__).resolve().parent / "dashboard.html"
# Files the page may load from the `static` folder (nothing else is served).
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_FILES = {"lightweight-charts-4.2.3.js": "text/javascript; charset=utf-8"}


def build_status(settings, db_path: Path, stop_file: Path) -> dict:
    """Collect everything the page shows into one dictionary (turned into JSON)."""
    store = Store(db_path)
    try:
        price = store.get("last_price", 0.0) or 0.0
        now = time.time()
        qty = store.get("position_qty", 0.0)
        cost = store.get("position_cost", 0.0)
        totals = store.trade_totals()
        snaps = store.snapshots()
        if settings.mode == "paper":
            cash = store.get("paper_usdt", settings.paper_start_usdt)
        else:
            cash = snaps[-1]["usdt"] if snaps else None
        return {
            "mode": settings.mode,
            "symbol": settings.symbol,
            "base": settings.base_coin,
            "quote": settings.quote_coin,
            "price": price,
            "last_check_at": store.get("last_check_at"),
            "now": now,
            "check_every_seconds": settings.check_every_seconds,
            "stopped": stop_file.exists(),
            "cash": cash,
            "position_qty": qty,
            "position_cost": cost,
            "position_value": qty * price,
            "unrealized_pnl": qty * price - cost,
            "realized_pnl": totals["realized"],
            "fees": totals["fees"],
            "trades": totals["n"],
            "buys": totals["buys"],
            "sells": totals["sells"],
            "winning_sells": totals["wins"],
            "paper_start": settings.paper_start_usdt if settings.mode == "paper" else None,
            # What PAPER_START_USDT would be worth if it had all been put into the coin
            # at the first check and simply held. The honest yardstick for any strategy.
            "hold_value": (
                settings.paper_start_usdt / store.get("first_price") * price
                if settings.mode == "paper" and store.get("first_price") and price
                else None
            ),
            "strategy": make_strategy(store, settings).describe(price, now),
            "candle_bar": settings.candle_bar,
            "bar_seconds": BAR_SECONDS.get(settings.candle_bar, 3600),
            "candles": store.get("candles", []) or [],
            "limits": {
                "max_order": settings.max_order_usdt,
                "max_daily": settings.max_daily_spend_usdt,
                "max_total": settings.max_total_invested_usdt,
            },
            "recent_trades": store.recent_trades(50),
            "events": store.recent_events(30),
            "history": [{"t": s["ts"], "v": s["value"], "p": s["price"]} for s in snaps],
        }
    finally:
        store.close()


def make_handler(settings, db_path: Path, stop_file: Path):
    """Create the class that answers browser requests."""

    class Handler(BaseHTTPRequestHandler):
        """Answers `/` with the page and `/api/status` with the data."""

        def _send(self, code: int, body: bytes, kind: str) -> None:
            """Send a reply with the usual headers."""
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 - name required by http.server
            """Handle one page load or data request."""
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif path.startswith("/static/") and path[len("/static/"):] in STATIC_FILES:
                name = path[len("/static/"):]
                self._send(200, (STATIC_DIR / name).read_bytes(), STATIC_FILES[name])
            elif path == "/api/status":
                try:
                    data = build_status(settings, db_path, stop_file)
                    self._send(200, json.dumps(data).encode("utf-8"), "application/json")
                except Exception as exc:  # noqa: BLE001 - show the problem, do not crash
                    self._send(500, json.dumps({"error": str(exc)}).encode(), "application/json")
            else:
                self._send(404, b"Not found", "text/plain")

        def log_message(self, *args):
            """Keep the terminal quiet: do not print every page request."""

    return Handler


def start_dashboard(settings, db_path: Path, stop_file: Path) -> ThreadingHTTPServer:
    """Start the web page in the background and return the server."""
    server = ThreadingHTTPServer(
        (settings.dashboard_host, settings.dashboard_port),
        make_handler(settings, db_path, stop_file),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="dashboard")
    thread.start()
    return server
