"""Read-only paper-account validation. No order placement or live endpoint access."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from backend.brokerages.alpaca import PAPER_URL, AlpacaBroker
from backend.brokerages.base import Broker, BrokerAccount
from backend.core.clock import Clock
from backend.core.config import Settings
from backend.core.enums import TradingMode
from backend.core.errors import BrokerAuthError, BrokerError, RiskControlStateError
from backend.core.logging import register_secrets


def read_flat_paper_account(broker: Broker) -> BrokerAccount:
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
    if broker.get_positions() or broker.list_orders(status="open") or account.gross_exposure > 0.01:
        raise RiskControlStateError(
            "This paper account already has open positions or orders. Close them in the "
            "broker's paper dashboard before connecting; setup will not cancel protections "
            "or invent trading history."
        )
    broker.get_clock()
    return account


@contextmanager
def verified_paper_broker(
    settings: Settings,
    clock: Clock,
    key_id: str,
    secret_key: str,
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
            account = read_flat_paper_account(broker)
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
