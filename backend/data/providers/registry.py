"""Builds configured providers and routes each capability to one of them."""

from __future__ import annotations

from typing import Any

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import Settings, TradingConfig
from backend.core.enums import Capability
from backend.core.errors import CapabilityNotSupportedError
from backend.data.providers.base import MarketDataProvider

# Fallback order when a capability has no routing entry.
_PREFERENCE = ("alpaca", "polygon", "finnhub", "alpha_vantage", "csv")


class ProviderRegistry:
    def __init__(self, providers: dict[str, MarketDataProvider], routing: dict[Capability, str]):
        self.providers = providers
        self.routing = routing

    def get(self, capability: Capability, override: str | None = None) -> MarketDataProvider:
        name = override or self.routing.get(capability)
        if name is None:
            ordered = [n for n in _PREFERENCE if n in self.providers]
            ordered += [n for n in self.providers if n not in _PREFERENCE]
            for candidate in ordered:
                p = self.providers[candidate]
                if p.supports(capability):
                    return p
            raise CapabilityNotSupportedError(
                f"no configured provider supports {capability.value}; add an API key "
                "(see docs/DATA_PROVIDERS.md)"
            )
        provider = self.providers.get(name)
        if provider is None:
            raise CapabilityNotSupportedError(
                f"provider '{name}' is routed for {capability.value} but is not configured "
                "(missing API key?); see docs/DATA_PROVIDERS.md"
            )
        if not provider.supports(capability):
            raise CapabilityNotSupportedError(
                f"provider '{name}' does not support {capability.value}"
            )
        return provider

    def status(self) -> list[dict[str, Any]]:
        return [p.status() for p in self.providers.values()]

    def routing_table(self) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for cap in Capability:
            try:
                out[cap.value] = self.get(cap).name
            except CapabilityNotSupportedError:
                out[cap.value] = None
        return out

    def close(self) -> None:
        for p in self.providers.values():
            p.close()


def build_registry(
    settings: Settings, config: TradingConfig, clock: Clock, calendar: TradingCalendar
) -> ProviderRegistry:
    data = config.data
    latency = data.provider_latency
    rates = data.rate_limits_per_minute
    common = {
        "clock": clock,
        "calendar": calendar,
        "timeout": settings.http_timeout_seconds,
        "max_retries": settings.http_max_retries,
    }
    providers: dict[str, MarketDataProvider] = {}

    if settings.alpaca_api_key_id and settings.alpaca_api_secret_key:
        from backend.data.providers.alpaca import AlpacaProvider

        providers["alpaca"] = AlpacaProvider(
            key_id=settings.alpaca_api_key_id.get_secret_value(),
            secret_key=settings.alpaca_api_secret_key.get_secret_value(),
            base_url=settings.alpaca_data_url,
            assets_url=settings.alpaca_paper_trading_url,
            feed=settings.alpaca_data_feed,
            latency=latency.get("alpaca", "realtime"),
            rate_per_minute=rates.get("alpaca", 180),
            **common,
        )
    if settings.polygon_api_key:
        from backend.data.providers.polygon import PolygonProvider

        providers["polygon"] = PolygonProvider(
            api_key=settings.polygon_api_key.get_secret_value(),
            base_url=settings.polygon_base_url,
            latency=latency.get("polygon", "delayed"),
            rate_per_minute=rates.get("polygon", 5),
            **common,
        )
    if settings.finnhub_api_key:
        from backend.data.providers.finnhub import FinnhubProvider

        providers["finnhub"] = FinnhubProvider(
            api_key=settings.finnhub_api_key.get_secret_value(),
            base_url=settings.finnhub_base_url,
            latency=latency.get("finnhub", "delayed"),
            rate_per_minute=rates.get("finnhub", 55),
            **common,
        )
    if settings.alpha_vantage_api_key:
        from backend.data.providers.alpha_vantage import AlphaVantageProvider

        providers["alpha_vantage"] = AlphaVantageProvider(
            api_key=settings.alpha_vantage_api_key.get_secret_value(),
            base_url=settings.alpha_vantage_base_url,
            latency=latency.get("alpha_vantage", "delayed"),
            rate_per_minute=rates.get("alpha_vantage", 5),
            **common,
        )
    if settings.csv_data_dir:
        from backend.data.providers.csv_provider import CSVProvider

        providers["csv"] = CSVProvider(
            directory=settings.csv_data_dir,
            clock=clock,
            calendar=calendar,
            latency=latency.get("csv", "delayed"),
        )
    routing = {cap: name for cap, name in data.routing.items()}
    return ProviderRegistry(providers, routing)
