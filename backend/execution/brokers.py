"""Builds the broker adapter the settings ask for. The paper or live account is
chosen here, once, from ``TRADING_MODE``; nothing switches it later."""

from __future__ import annotations

from collections.abc import Callable

from backend.brokerages.alpaca import AlpacaBroker
from backend.brokerages.base import Broker
from backend.brokerages.simulated import SimulatedBroker
from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig, Settings
from backend.core.enums import BrokerName, Capability, Timeframe, TradingMode
from backend.core.errors import ConfigurationError, TradingSystemError
from backend.core.logging import get_logger
from backend.data.service import MarketDataService
from backend.database.repositories.market import BarRepository, InstrumentRepository
from backend.database.session import Database

log = get_logger(__name__)


def stored_or_quoted_prices(
    db: Database,
    trading: LoadedTradingConfig,
    clock: Clock,
    market_data: MarketDataService | None,
) -> Callable[[str], float | None]:
    """Prices for the simulated broker: a live quote when a quote provider is
    configured, otherwise the latest stored daily close."""
    adj = trading.config.data.bar_adjustment

    def price(symbol: str) -> float | None:
        if market_data is not None:
            try:
                market_data.registry.get(Capability.QUOTES)
                q = market_data.latest_quote(symbol)
                if q.usable and q.quote.reference_price:
                    return float(q.quote.reference_price)
            except TradingSystemError:
                pass
        with db.session() as s:
            inst = InstrumentRepository(s).get(symbol)
            if inst is None:
                return None
            frame = BarRepository(s).get_frame(
                inst.id, Timeframe.DAY_1, adj, as_of=clock.now(), limit=1
            )
            return float(frame["close"].iloc[-1]) if len(frame) else None

    return price


def build_broker(
    settings: Settings,
    trading: LoadedTradingConfig,
    clock: Clock,
    calendar: TradingCalendar,
    db: Database,
    market_data: MarketDataService | None,
) -> Broker | None:
    live = settings.trading_mode is TradingMode.LIVE
    if settings.broker is BrokerName.NONE:
        return None
    if settings.broker is BrokerName.SIMULATED:
        if live:  # settings refuse this already; never build a "live" simulation
            raise ConfigurationError("the simulated broker cannot be used in live mode")
        if settings.simulated_broker_state_path is None:
            log.warning(
                "simulated broker without SIMULATED_BROKER_STATE_PATH: its account is lost "
                "when the process exits"
            )
        return SimulatedBroker(
            clock=clock,
            calendar=calendar,
            price_of=stored_or_quoted_prices(db, trading, clock, market_data),
            starting_cash=settings.simulated_broker_starting_cash,
            state_path=settings.simulated_broker_state_path,
        )
    creds = settings.broker_credentials(live=live)
    if creds is None:
        if not live:
            log.warning("Paper broker not connected; waiting for credentials in Setup.")
            return None
        raise ConfigurationError(
            "Alpaca " + ("live" if live else "paper") + " API keys are not configured"
        )
    url = settings.alpaca_live_trading_url if live else settings.alpaca_paper_trading_url
    log.info("broker configured", extra={"broker": "alpaca", "paper": not live})
    return AlpacaBroker(
        key_id=creds[0],
        secret_key=creds[1],
        paper=not live,
        base_url=url,
        clock=clock,
        timeout=settings.http_timeout_seconds,
        max_retries=settings.http_max_retries,
    )
