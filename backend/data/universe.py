"""Bounded scanner inputs from stored instruments or current provider reference data.

Discovery updates metadata only: it never changes historical universe membership.
Tradability, halt state and instrument type are not inferred from missing facts.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock, ensure_utc
from backend.core.config import ScannerConfig, normalize_symbol
from backend.core.enums import Capability, Timeframe
from backend.core.errors import CapabilityNotSupportedError, ProviderError
from backend.data.ingestion import IngestionService
from backend.data.models import InstrumentInfo, UniverseAsset
from backend.data.providers.registry import ProviderRegistry
from backend.database.repositories.market import BarRepository, InstrumentRepository
from backend.database.session import Database

_BATCH_SIZE = 500


class UniverseService:
    def __init__(
        self,
        db: Database,
        registry: ProviderRegistry,
        ingestion: IngestionService,
        clock: Clock,
        calendar: TradingCalendar,
    ):
        self.db = db
        self.registry = registry
        self.ingestion = ingestion
        self.clock = clock
        self.calendar = calendar

    def prepare(self, as_of: datetime, cfg: ScannerConfig) -> dict[str, Any]:
        """Return sorted bounded symbols, current asset facts and coverage diagnostics.

        ``assets`` includes all valid discovered records, even beyond the scanning
        bound. ``counts`` preserves discovery, invalid and duplicate counts.
        Unsupported discovery raises rather than falling back to stored symbols.
        """
        as_of = ensure_utc(as_of)
        now = ensure_utc(self.clock.now())
        if as_of > now:
            raise ValueError("universe as_of cannot be in the future")
        completed = self.calendar.last_completed_session(as_of)
        provider_mode = cfg.universe_source == "provider"
        result: dict[str, Any] = {
            "symbols": [],
            "assets": {},
            "scope": "us_market" if provider_mode else "stored",
            "complete": True,
            "provider": None,
            "warnings": [],
            "ingestion": None,
            "counts": {},
            "provider_requests": {},
        }
        before = self.request_counts()
        warnings = result["warnings"]
        if provider_mode:
            provider = self.registry.get(Capability.BARS)
            result["provider"] = provider.name
            warnings.append(
                "Provider discovery is a current reference snapshot, not historical "
                "universe membership or historical account tradability."
            )
            if completed < self.calendar.last_completed_session(now):
                result["complete"] = False
                warnings.append(
                    "Historical discovery scope is unsupported: current metadata cannot "
                    "establish listings or tradability for this past session."
                )
            try:
                discovered = provider.list_assets()
            except ProviderError as exc:
                result["complete"] = False
                warnings.append(f"Asset discovery failed ({type(exc).__name__}); no fallback used.")
                return result
        else:
            discovered = self._stored()
            have = {a.instrument.symbol for a in discovered}
            discovered.extend(
                UniverseAsset(InstrumentInfo(symbol=symbol, provider="configured"))
                for symbol in self.ingestion.config.universe.symbols
                if symbol not in have
            )
            warnings.append(
                "Stored scope is not a full US market universe; account tradability "
                "and halt state are unknown."
            )
        if provider_mode:
            # Complementary reference sources: type and account eligibility are different facts.
            for name in ("alpaca", "polygon"):
                reference = self.registry.providers.get(name)
                if reference is None or reference is provider:
                    continue
                try:
                    supplements = {a.instrument.symbol: a for a in reference.list_assets()}
                except ProviderError as exc:
                    warnings.append(
                        f"{name} reference enrichment unavailable: {type(exc).__name__}."
                    )
                    continue
                enriched = []
                for asset in discovered:
                    extra = supplements.get(asset.instrument.symbol)
                    if extra is None:
                        enriched.append(asset)
                        continue
                    info = asset.instrument
                    enriched.append(
                        replace(
                            asset,
                            instrument=replace(
                                info,
                                instrument_type=info.instrument_type
                                or extra.instrument.instrument_type,
                                exchange=info.exchange or extra.instrument.exchange,
                            ),
                            tradable=asset.tradable
                            if asset.tradable is not None
                            else extra.tradable,
                            halted=asset.halted if asset.halted is not None else extra.halted,
                        )
                    )
                discovered = enriched
        if provider_mode and not discovered:
            result["complete"] = False
            warnings.append("Provider discovery returned no assets; market coverage is unverified.")

        valid: dict[str, UniverseAsset] = {}
        invalid = duplicates = 0
        for asset in discovered:
            try:
                symbol = normalize_symbol(asset.instrument.symbol)
            except (ValueError, AttributeError):
                invalid += 1
                continue
            if symbol in valid:
                duplicates += 1
                if valid[symbol] != asset:
                    result["complete"] = False
                    warnings.append(f"Conflicting duplicate asset metadata for {symbol}.")
                continue
            valid[symbol] = replace(asset, instrument=replace(asset.instrument, symbol=symbol))
        if invalid:
            warnings.append(f"Excluded {invalid} invalid provider symbols.")
            result["complete"] = False
        if duplicates:
            warnings.append(f"Deduplicated {duplicates} discovered asset records.")
        if provider_mode:
            records = list(valid.values())
            for offset in range(0, len(records), _BATCH_SIZE):
                with self.db.session() as session:
                    repo = InstrumentRepository(session)
                    for asset in records[offset : offset + _BATCH_SIZE]:
                        repo.upsert_info(asset.instrument, now)

        active = sorted(symbol for symbol, asset in valid.items() if asset.instrument.is_active)
        if len(active) > cfg.max_universe:
            result["complete"] = False
            warnings.append(
                f"Universe limit {cfg.max_universe} selects only {cfg.max_universe} of "
                f"{len(active)} active symbols; full market coverage is incomplete."
            )
        result["symbols"] = active[: cfg.max_universe]
        result["assets"] = {
            symbol: {
                "name": asset.instrument.name,
                "exchange": asset.instrument.exchange,
                "instrument_type": asset.instrument.instrument_type,
                "is_active": asset.instrument.is_active,
                "tradable": asset.tradable,
                "halted": asset.halted,
                "source": asset.instrument.provider,
            }
            for symbol, asset in sorted(valid.items())
        }
        result["counts"] = {
            "discovered": len(discovered),
            "valid": len(valid),
            "invalid": invalid,
            "duplicates": duplicates,
            "active": len(active),
            "selected": len(result["symbols"]),
            "unknown_tradability": sum(a.tradable is None for a in valid.values()),
            "unknown_halt_state": sum(a.halted is None for a in valid.values()),
            "unknown_instrument_type": sum(
                a.instrument.instrument_type is None for a in valid.values()
            ),
        }
        for field, count_key in (
            ("account tradability", "unknown_tradability"),
            ("halt state", "unknown_halt_state"),
            ("instrument type (us_equity does not prove common stock)", "unknown_instrument_type"),
        ):
            if count := result["counts"][count_key]:
                warnings.append(f"{field} is unknown for {count} discovered assets.")
        if cfg.refresh_market_data:
            self._refresh(result, self.calendar.session(completed).close)
            self._refresh_events(result, as_of)
        after = self.request_counts()
        result["provider_requests"] = {
            key: value - before.get(key, 0) for key, value in after.items()
        }
        return result

    def request_counts(self) -> dict[str, int]:
        return {
            f"{name}:{client_name}": getattr(client, "request_count", 0)
            for name, provider in self.registry.providers.items()
            for client_name in ("http", "assets_http")
            if (client := getattr(provider, client_name, None)) is not None
        }

    def _refresh_events(self, result: dict[str, Any], as_of: datetime) -> None:
        result["event_ingestion"] = {}
        for capability in (Capability.EARNINGS, Capability.NEWS):
            try:
                provider = self.registry.get(capability)
            except CapabilityNotSupportedError:
                result["warnings"].append(f"{capability.value} provider is unavailable.")
                continue
            if capability is Capability.EARNINGS:
                run = self.ingestion.ingest_earnings(
                    result["symbols"],
                    start=(as_of - timedelta(days=14)).date(),
                    end=(as_of + timedelta(days=21)).date(),
                    provider=provider.name,
                    triggered_by="daily_market_scanner",
                )
            else:
                run = self.ingestion.ingest_news(
                    result["symbols"],
                    start=as_of - timedelta(days=7),
                    end=as_of,
                    provider=provider.name,
                    triggered_by="daily_market_scanner",
                )
            result["event_ingestion"][capability.value] = {
                "run_id": run.run_id,
                **run.summary(),
            }
            if run.status.value != "succeeded":
                result["warnings"].append(
                    f"{capability.value} refresh {run.status.value}; event coverage is incomplete."
                )

    def _stored(self) -> list[UniverseAsset]:
        assets: list[UniverseAsset] = []
        with self.db.session() as session:
            repo = InstrumentRepository(session)
            offset = 0
            while rows := repo.list(limit=_BATCH_SIZE, offset=offset):
                assets.extend(
                    UniverseAsset(
                        instrument=InstrumentInfo(
                            symbol=row.symbol,
                            provider=row.source,
                            name=row.name,
                            exchange=row.exchange,
                            instrument_type=row.instrument_type,
                            is_active=row.is_active,
                        )
                    )
                    for row in rows
                )
                offset += len(rows)
        return assets

    def _refresh(self, result: dict[str, Any], end: datetime) -> None:
        universe = self.ingestion.config.universe
        # Existing configuration maps ticker -> sector name; accept ticker-valued
        # mappings as well, without requesting descriptive sector labels.
        references = {"SPY", "QQQ", "IWM", universe.benchmark, *universe.market_indexes}
        for key, value in universe.sector_etfs.items():
            try:
                ticker = normalize_symbol(value) if value == value.upper() else None
            except ValueError:
                ticker = None
            references.add(ticker or normalize_symbol(key))
        symbols = sorted({*result["symbols"], *references})
        provider = self.registry.get(Capability.BARS)
        result["provider"] = provider.name
        try:
            ingestion = self.ingestion.ingest_bars(
                symbols,
                timeframe=Timeframe.DAY_1,
                end=end,
                provider=provider.name,
                triggered_by="daily_market_scanner",
            )
        except ProviderError as exc:
            result["complete"] = False
            result["ingestion"] = {"status": "failed", "error": type(exc).__name__}
            result["warnings"].append(f"Market-data refresh failed ({type(exc).__name__}).")
            return
        summary = ingestion.summary()
        summary["run_id"] = ingestion.run_id
        summary["provider"] = provider.name
        summary["symbols_requested"] = symbols
        adjustment = self.ingestion.config.data.bar_adjustment
        stamp = self.calendar.daily_bar_timestamp(self.calendar.local_date(end))
        missing: list[str] = []
        with self.db.session() as session:
            instruments = InstrumentRepository(session)
            bars = BarRepository(session)
            for symbol in symbols:
                instrument = instruments.get(symbol)
                bar = (
                    bars.get_at(instrument.id, Timeframe.DAY_1, adjustment, stamp)
                    if instrument is not None
                    else None
                )
                if bar is None:
                    missing.append(symbol)
        summary["missing_completed_session"] = missing
        result["ingestion"] = summary
        if (
            summary["status"] != "succeeded"
            or ingestion.error
            or summary["symbols_failed"]
            or summary["rows_rejected"]
            or summary["rows_skipped_incomplete"]
            or missing
            or any(issue.get("code") == "missing_sessions" for issue in ingestion.issues)
        ):
            result["complete"] = False
            result["warnings"].append(
                "Market-data ingestion is incomplete; see ingestion summary and run issues."
            )
