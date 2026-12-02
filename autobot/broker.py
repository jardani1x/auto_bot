"""Brokers actually carry out a buy or a sell.

* PaperBroker: a pretend wallet. Uses real OKX prices, charges realistic fees,
  but no real money moves. This is the default.
* OkxBroker:   sends real orders to OKX (MODE=demo for OKX's practice money,
  MODE=live for real money).

Both return the same "fill" dictionary, so the rest of the bot does not care
which one it is talking to:
    {"qty": coins received or sold (after a buy's fee),
     "price": average price, "usdt": trade size in USDT before fees,
     "fee_usdt": fee in USDT, "order_id": OKX id or ""}
"""

from __future__ import annotations

import math
import time
import uuid

from .okx import OkxClient, OkxError, OrderStatusUnknown


class PaperBroker:
    """A pretend wallet saved in the database. Safe to experiment with."""

    def __init__(self, store, settings):
        """Create the wallet with PAPER_START_USDT the first time it is used."""
        self.store = store
        self.settings = settings
        if store.get("paper_usdt") is None:
            store.set("paper_usdt", settings.paper_start_usdt)
            store.set("paper_coin", 0.0)

    def balances(self) -> dict:
        """Pretend USDT and coin balances."""
        return {"usdt": self.store.get("paper_usdt", 0.0), "coin": self.store.get("paper_coin", 0.0)}

    def buy(self, usdt_amount: float, price: float) -> dict | None:
        """Pretend to spend `usdt_amount` at a slightly worse price than `price`."""
        cash = self.store.get("paper_usdt", 0.0)
        if usdt_amount > cash + 1e-9:
            raise OkxError(f"Paper wallet only has {cash:.2f} USDT, cannot spend {usdt_amount:.2f}.")
        fill_price = price * (1 + self.settings.paper_slippage_pct / 100)
        gross_qty = usdt_amount / fill_price
        fee_qty = gross_qty * self.settings.fee_pct / 100  # OKX takes a buy's fee in the coin
        self.store.set("paper_usdt", cash - usdt_amount)
        self.store.set("paper_coin", self.store.get("paper_coin", 0.0) + gross_qty - fee_qty)
        return {
            "qty": gross_qty - fee_qty,
            "price": fill_price,
            "usdt": usdt_amount,
            "fee_usdt": fee_qty * fill_price,
            "order_id": "",
        }

    def sell(self, qty: float, price: float) -> dict | None:
        """Pretend to sell `qty` coins at a slightly worse price than `price`."""
        held = self.store.get("paper_coin", 0.0)
        qty = min(qty, held)
        if qty <= 0:
            return None
        fill_price = price * (1 - self.settings.paper_slippage_pct / 100)
        gross = qty * fill_price
        fee = gross * self.settings.fee_pct / 100  # a sell's fee is taken in USDT
        self.store.set("paper_coin", held - qty)
        self.store.set("paper_usdt", self.store.get("paper_usdt", 0.0) + gross - fee)
        return {"qty": qty, "price": fill_price, "usdt": gross, "fee_usdt": fee, "order_id": ""}


class OkxBroker:
    """Real orders on OKX. Used for MODE=demo (practice money) and MODE=live."""

    def __init__(self, store, settings, client: OkxClient | None = None, sleep=time.sleep):
        """Connect with the key from settings. `client`/`sleep` can be swapped in tests."""
        self.store = store
        self.settings = settings
        self.sleep = sleep
        self.client = client or OkxClient(
            settings.okx_api_key,
            settings.okx_api_secret,
            settings.okx_api_passphrase,
            demo=(settings.mode == "demo"),
        )

    def balances(self) -> dict:
        """USDT free on OKX, and the coins THIS BOT bought (not coins you already had)."""
        free = self.client.balances([self.settings.quote_coin])
        return {"usdt": free[self.settings.quote_coin], "coin": self.store.get("position_qty", 0.0)}

    def _new_client_id(self, side: str) -> str:
        """A unique label for an order (OKX allows letters and digits, max 32)."""
        return f"ab{side[0]}{uuid.uuid4().hex[:24]}"

    def _wait_for_fill(self, client_id: str, order_id: str) -> dict:
        """Ask OKX about the order until it is finished (market orders take about 1 s)."""
        info = {}
        for _ in range(10):
            info = self.client.order(self.settings.symbol, order_id=order_id, client_id=client_id)
            if info["state"] in ("filled", "canceled", "mmp_canceled"):
                break
            self.sleep(1)
        if info.get("qty", 0) <= 0:
            raise OkxError(f"Order {order_id or client_id} did not fill (state: {info.get('state')}).")
        return info

    def _place(self, side: str, amount: float) -> dict:
        """Place a market order safely, even if the internet drops mid-way."""
        client_id = self._new_client_id(side)
        try:
            order_id = self.client.market_order(self.settings.symbol, side, amount, client_id)
        except OkxError as exc:
            if exc.code:  # OKX clearly refused the order, so nothing happened.
                raise
            # No clear answer (e.g. timeout). The order MAY exist: look it up by our label
            # instead of placing it again, so it is never doubled.
            self.store.log(f"No reply from OKX, checking whether order {client_id} went through.", "warn")
            self.sleep(2)
            try:
                return self._wait_for_fill(client_id, "")
            except OkxError:
                raise OrderStatusUnknown(
                    f"Order {client_id} was sent but OKX never confirmed it ({exc}). "
                    "Check your OKX order history. The bot will NOT retry it, so it cannot buy twice."
                ) from None
        return self._wait_for_fill(client_id, order_id)

    def _to_fill(self, info: dict) -> dict:
        """Turn OKX's order details into the standard fill dictionary."""
        qty, price = info["qty"], info["price"]
        if info["fee_coin"] == self.settings.base_coin:
            fee_usdt = info["fee"] * price
            net_qty = qty - info["fee"]  # buy: the fee was taken from the coins received
        else:
            fee_usdt = info["fee"]
            net_qty = qty
        return {
            "qty": net_qty,
            "price": price,
            "usdt": qty * price,
            "fee_usdt": fee_usdt,
            "order_id": info.get("order_id", ""),
        }

    def buy(self, usdt_amount: float, price: float) -> dict | None:
        """Spend `usdt_amount` USDT at market price."""
        return self._to_fill(self._place("buy", usdt_amount))

    def sell(self, qty: float, price: float) -> dict | None:
        """Sell `qty` coins at market price (rounded down to what OKX allows)."""
        rules = self.client.instrument(self.settings.symbol)
        step = rules["qty_step"]
        qty = math.floor(qty / step + 1e-9) * step
        if qty < rules["min_qty"]:
            self.store.log(
                f"Skipped sell: {qty:g} is below OKX's minimum of {rules['min_qty']:g}.", "warn"
            )
            return None
        return self._to_fill(self._place("sell", qty))


def make_broker(store, settings):
    """Pick the right broker for the chosen MODE."""
    return PaperBroker(store, settings) if settings.mode == "paper" else OkxBroker(store, settings)
