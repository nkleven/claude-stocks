"""Read-only paper-account validation. No order placement or live endpoint access."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from backend.brokerages.alpaca import PAPER_URL, AlpacaBroker
from backend.brokerages.base import Broker, BrokerAccount, BrokerPosition
from backend.core.clock import Clock
from backend.core.config import Settings
from backend.core.enums import TradingMode
from backend.core.errors import (
    BrokerAuthError,
    BrokerError,
    PaperAccountNotFlatError,
    RiskControlStateError,
)
from backend.core.logging import register_secrets

MAX_LISTED_POSITIONS = 50


@dataclass(frozen=True)
class PaperAccountState:
    positions: tuple[BrokerPosition, ...]
    open_order_ids: tuple[str, ...]
    exposure: float

    @property
    def flat(self) -> bool:
        return not self.positions and not self.open_order_ids and self.exposure <= 0.01

    @property
    def digest(self) -> str:
        """Identifies exactly what a human reviewed, so an approval cannot be applied
        to an account that changed afterwards."""
        parts = sorted(f"p:{p.symbol}:{p.qty}" for p in self.positions)
        parts += sorted(f"o:{order_id}" for order_id in self.open_order_ids)
        return hashlib.sha256("|".join(parts).encode()).hexdigest()

    def summary(self) -> dict[str, object]:
        return {
            "positions": [
                {"symbol": p.symbol, "qty": p.qty}
                for p in sorted(self.positions, key=lambda p: p.symbol)[:MAX_LISTED_POSITIONS]
            ],
            "position_count": len(self.positions),
            "open_orders": len(self.open_order_ids),
            "state_digest": self.digest,
        }


def check_paper_account(broker: Broker) -> BrokerAccount:
    if not broker.paper:
        raise RiskControlStateError("Only a paper broker may be connected.")
    account = broker.get_account()
    if not account.account_id or not account.valid() or account.equity <= 0:
        raise BrokerError(
            broker.name, "The paper broker returned incomplete account information. Try again."
        )
    if not account.can_trade:
        raise BrokerError(
            broker.name,
            "This paper account is blocked or inactive. Review its paper-account settings.",
        )
    return account


def inspect_paper_account(broker: Broker, account: BrokerAccount) -> PaperAccountState:
    return PaperAccountState(
        positions=tuple(broker.get_positions()),
        open_order_ids=tuple(o.broker_order_id for o in broker.list_orders(status="open")),
        exposure=account.gross_exposure,
    )


def read_flat_paper_account(broker: Broker) -> BrokerAccount:
    account = check_paper_account(broker)
    state = inspect_paper_account(broker, account)
    if not state.flat:
        raise PaperAccountNotFlatError(
            "This paper account already has open positions or orders. Setup can close them "
            "if you approve it; otherwise close them in the broker's paper dashboard. "
            "Setup never cancels protections or invents trading history on its own.",
            state.summary(),
        )
    broker.get_clock()
    return account


@contextmanager
def verified_paper_broker(
    settings: Settings,
    clock: Clock,
    key_id: str,
    secret_key: str,
    *,
    require_flat: bool = True,
) -> Iterator[tuple[Broker, BrokerAccount]]:
    if settings.trading_mode is not TradingMode.PAPER:
        raise RiskControlStateError("Account setup is available only in paper mode.")
    if not key_id.strip() or not secret_key.strip():
        raise ValueError("Enter both Alpaca paper keys.")
    register_secrets((key_id, secret_key))
    broker = AlpacaBroker(
        key_id=key_id,
        secret_key=secret_key,
        paper=True,
        base_url=PAPER_URL,
        clock=clock,
        timeout=min(settings.http_timeout_seconds, 10),
        max_retries=min(settings.http_max_retries, 2),
    )
    try:
        try:
            account = (
                read_flat_paper_account(broker) if require_flat else check_paper_account(broker)
            )
        except BrokerAuthError as exc:
            raise BrokerAuthError(
                "alpaca",
                "Alpaca rejected these keys at its paper endpoint. Check the paper keys; "
                "live keys cannot be used here.",
                status_code=exc.status_code,
            ) from None
        yield broker, account
    finally:
        broker.close()


def validate_paper_account(
    settings: Settings,
    clock: Clock,
    key_id: str,
    secret_key: str,
) -> BrokerAccount:
    with verified_paper_broker(
        settings,
        clock,
        key_id,
        secret_key,
    ) as (_, account):
        return account
