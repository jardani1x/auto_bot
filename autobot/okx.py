"""Talks to the OKX exchange over the internet (its "v5 REST API").

Two kinds of calls:
  * Public calls (prices, coin rules) need no account and no key.
  * Private calls (your balance, placing orders) need an API key.

Only Python's built-in libraries are used, so there is nothing to install.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE_URL = "https://www.okx.com"

# Plain-English hints for the OKX error codes beginners hit most often when
# setting up a key. OKX's own message is always shown too.
# OKX's code for "Order does not exist" when looking an order up.
ORDER_NOT_FOUND = "51603"

KEY_ERROR_HINTS = {
    "50101": "This key belongs to the other environment. Demo keys only work with MODE=demo, "
    "real keys only with MODE=live.",
    "50102": "Your computer's clock is wrong. Turn on 'Set time automatically' and try again.",
    "50103": "The API key is missing. Run setup again.",
    "50104": "The passphrase is missing. Run setup again.",
    "50105": "The passphrase is wrong. It is the one YOU typed when creating the key, "
    "not your OKX login password.",
    "50110": "Your internet address is not on the key's allowed list. Edit the key on OKX and "
    "add this computer's IP, or remove the IP restriction.",
    "50111": "The API key is not valid. Copy it again carefully (no spaces).",
    "50113": "The secret key does not match. Copy the secret again carefully (no spaces).",
    "50114": "The key has expired or been deleted on OKX. Create a new one.",
    "50119": "That API key does not exist. Check you copied the whole key.",
    "50120": "The key does not have 'Trade' permission. Edit it on OKX and tick 'Trade'.",
}


class OrderStatusUnknown(Exception):
    """An order was sent but OKX never confirmed whether it happened.

    The bot does NOT retry these automatically, because retrying could buy twice.
    """


class OkxError(Exception):
    """Something went wrong talking to OKX. The message is written for humans."""

    def __init__(self, message: str, code: str = ""):
        """Store the readable message and OKX's error code (if any)."""
        hint = KEY_ERROR_HINTS.get(code)
        super().__init__(f"{message}\n  -> {hint}" if hint else message)
        self.code = code


def default_http(method: str, url: str, headers: dict, body: str | None, timeout: float) -> str:
    """Send one web request and return the reply text. Tests replace this function."""
    data = body.encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            return reply.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        # OKX puts a useful JSON error in the body even for 4xx replies.
        text = exc.read().decode("utf-8", "replace")
        if text.strip().startswith("{"):
            return text
        raise OkxError(f"OKX answered with HTTP {exc.code}: {text[:200]}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise OkxError(f"Could not reach OKX ({exc}). Check your internet connection.") from exc


class OkxClient:
    """A small OKX client: public prices plus (optionally) signed account calls."""

    def __init__(self, api_key="", api_secret="", passphrase="", demo=False, http=default_http):
        """Keep the key details. `demo=True` sends orders to OKX's practice exchange."""
        self.api_key = api_key
        self.api_secret = api_secret
        self.passphrase = passphrase
        self.demo = demo
        self.http = http
        self._instrument_cache = {}

    # ---------- low-level request helpers ----------

    def _sign(self, timestamp: str, method: str, path: str, body: str) -> str:
        """Make the signature OKX uses to check the request really came from your key."""
        message = f"{timestamp}{method}{path}{body}".encode("utf-8")
        digest = hmac.new(self.api_secret.encode("utf-8"), message, hashlib.sha256).digest()
        return base64.b64encode(digest).decode("ascii")

    def _request(self, method: str, path: str, params=None, body=None, private=False) -> list:
        """Call OKX and return the `data` list from its reply, or raise OkxError."""
        if params:
            path = f"{path}?{urllib.parse.urlencode(params)}"
        body_text = json.dumps(body, separators=(",", ":")) if body is not None else ""
        headers = {"Content-Type": "application/json", "User-Agent": "auto_bot/1.0"}
        if private:
            if not (self.api_key and self.api_secret and self.passphrase):
                raise OkxError("This needs an OKX API key. Run setup first.")
            # OKX wants the time like 2026-12-02T10:08:22.123Z
            now = datetime.now(timezone.utc)
            timestamp = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
            headers.update(
                {
                    "OK-ACCESS-KEY": self.api_key,
                    "OK-ACCESS-SIGN": self._sign(timestamp, method, path, body_text),
                    "OK-ACCESS-TIMESTAMP": timestamp,
                    "OK-ACCESS-PASSPHRASE": self.passphrase,
                }
            )
        if self.demo:
            headers["x-simulated-trading"] = "1"

        text = self.http(method, BASE_URL + path, headers, body_text or None, 15)
        try:
            reply = json.loads(text)
        except ValueError as exc:
            raise OkxError(f"OKX sent something that is not JSON: {text[:200]}") from exc
        code = str(reply.get("code", ""))
        if code != "0":
            # For orders, the real reason is often inside data[0].sMsg.
            detail = ""
            data = reply.get("data") or []
            if data and isinstance(data[0], dict) and data[0].get("sMsg"):
                detail = f" ({data[0].get('sCode', '')}: {data[0]['sMsg']})"
                code = str(data[0].get("sCode") or code)
            raise OkxError(f"OKX error {reply.get('code')}: {reply.get('msg', '')}{detail}", code)
        return reply.get("data") or []

    # ---------- public (no key needed) ----------

    def ticker(self, symbol: str) -> dict:
        """Latest price for `symbol`. Returns {'price': float, 'ts': seconds}."""
        data = self._request("GET", "/api/v5/market/ticker", {"instId": symbol})
        if not data:
            raise OkxError(f"OKX does not know the symbol {symbol}. Try BTC-USDT or ETH-USDT.")
        return {"price": float(data[0]["last"]), "ts": int(data[0]["ts"]) / 1000}

    def candles(self, symbol: str, bar: str = "1H", limit: int = 300) -> list:
        """Recent price candles, OLDEST first.

        Each candle is a dictionary: time (start, seconds), open, high, low, close,
        and closed (True once the candle's time period is over).
        """
        data = self._request(
            "GET", "/api/v5/market/candles", {"instId": symbol, "bar": bar, "limit": str(limit)}
        )
        candles = [
            {
                "time": int(row[0]) // 1000,
                "open": float(row[1]),
                "high": float(row[2]),
                "low": float(row[3]),
                "close": float(row[4]),
                "closed": str(row[8]) == "1" if len(row) > 8 else True,
            }
            for row in data
        ]
        return sorted(candles, key=lambda c: c["time"])  # OKX sends newest first

    def instrument(self, symbol: str) -> dict:
        """Trading rules for `symbol`: smallest order size and size step."""
        if symbol not in self._instrument_cache:
            data = self._request(
                "GET", "/api/v5/public/instruments", {"instType": "SPOT", "instId": symbol}
            )
            if not data:
                raise OkxError(f"OKX does not list {symbol} for spot trading.")
            self._instrument_cache[symbol] = {
                "min_qty": float(data[0]["minSz"]),
                "qty_step": float(data[0]["lotSz"]),
            }
        return self._instrument_cache[symbol]

    # ---------- private (key needed) ----------

    def balances(self, coins: list) -> dict:
        """How much of each coin is free to trade, e.g. {'BTC': 0.01, 'USDT': 50.0}."""
        data = self._request(
            "GET", "/api/v5/account/balance", {"ccy": ",".join(coins)}, private=True
        )
        found = {coin: 0.0 for coin in coins}
        for detail in (data[0].get("details", []) if data else []):
            if detail.get("ccy") in found:
                found[detail["ccy"]] = float(detail.get("availBal") or 0)
        return found

    def market_order(self, symbol: str, side: str, amount: float, client_id: str) -> str:
        """Place a market order and return OKX's order id.

        For a buy, `amount` is how many USDT to spend.
        For a sell, `amount` is how many coins to sell.
        `client_id` is our own label, so a retried order is never placed twice.
        """
        body = {
            "instId": symbol,
            "tdMode": "cash",  # plain spot trade, no borrowing
            "side": side,
            "ordType": "market",
            "sz": f"{amount:.8f}".rstrip("0").rstrip("."),
            "tgtCcy": "quote_ccy" if side == "buy" else "base_ccy",
            "clOrdId": client_id,
        }
        data = self._request("POST", "/api/v5/trade/order", body=body, private=True)
        return data[0]["ordId"]

    def cancel(self, symbol: str, order_id: str) -> None:
        """Cancel whatever is left of an order that has not finished filling."""
        self._request(
            "POST", "/api/v5/trade/cancel-order", body={"instId": symbol, "ordId": order_id}, private=True
        )

    def order(self, symbol: str, order_id: str = "", client_id: str = "") -> dict:
        """Look up an order (by OKX id or by our own label): coins filled, price, fee, state."""
        params = {"instId": symbol}
        if order_id:
            params["ordId"] = order_id
        else:
            params["clOrdId"] = client_id
        data = self._request("GET", "/api/v5/trade/order", params, private=True)
        if not data:
            raise OkxError("OKX could not find that order.")
        o = data[0]
        return {
            "order_id": o.get("ordId", order_id),
            "state": o.get("state", ""),
            "qty": float(o.get("accFillSz") or 0),
            "price": float(o.get("avgPx") or 0),
            "fee": abs(float(o.get("fee") or 0)),  # OKX reports fees as negative numbers
            "fee_coin": o.get("feeCcy", ""),
        }
