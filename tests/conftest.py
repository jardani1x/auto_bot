from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from autobot.config import load_settings


@pytest.fixture
def settings(tmp_path: Path):
    return load_settings(
        {
            "DB_PATH": str(tmp_path / "t.sqlite3"),
            "SMA_FAST": "2",
            "SMA_SLOW": "4",
            "POLL_SECONDS": "1",
            "STARTING_CASH_USD": "1000",
            "MAX_TRADE_USD": "50",
            "MAX_POSITION_USD": "300",
            "TARGET_POSITION_USD": "200",
            "DAILY_LOSS_LIMIT_USD": "50",
        },
        dotenv_path=None,
    )


class ListFeed:
    """Feed that returns a fixed list of prices, then raises."""

    source_name = "test"

    def __init__(self, prices):
        self.prices = [Decimal(str(p)) for p in prices]
        self.i = 0

    def verify(self) -> str:
        return "test"

    def latest(self):
        from autobot.prices import PriceFeedError, PriceTick, now_utc

        if self.i >= len(self.prices):
            raise PriceFeedError("out of prices")
        p = self.prices[self.i]
        self.i += 1
        return PriceTick(ts=now_utc(), price=p, source=self.source_name)
