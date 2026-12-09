"""Ingestion pipeline: provider -> validation -> idempotent upsert -> run record + audit.

Guarantees
* Idempotent: re-running any ingestion inserts nothing new (ON CONFLICT on natural keys).
* Incomplete bars (period not finished) are never stored.
* Every run is recorded in ``ingestion_runs`` with counts and issues, and audited.
* One symbol failing does not roll back the others (one transaction per symbol);
  credential/capability errors abort the run because every symbol would fail.
* Adjusted series: incremental runs re-fetch the last stored bar; if the provider's
  value changed (a split/dividend re-based history), the symbol's full history is
  re-fetched and overwritten so the stored series stays internally consistent.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Literal

from backend.core.cache import Cache
from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import TradingConfig, normalize_symbol
from backend.core.enums import (
    Adjustment,
    Capability,
    DataFeedType,
    Dataset,
    IngestionStatus,
    IssueSeverity,
    Timeframe,
)
from backend.core.errors import (
    CapabilityNotSupportedError,
    ConfigurationError,
    ProviderAuthError,
    ProviderError,
)
from backend.core.logging import get_logger, redact
from backend.data.models import NewsItem
from backend.data.providers.base import MarketDataProvider
from backend.data.providers.registry import ProviderRegistry
from backend.data.providers.sec_edgar import USER_AGENT_HELP, SecEdgarClient, document_url
from backend.data.quality import classify_feed_type, missing_sessions
from backend.data.validation import ValidationIssue, validate_bars
from backend.database.repositories.market import (
    BarRepository,
    EarningsRepository,
    EconomicRepository,
    FinancialsRepository,
    InstrumentRepository,
    NewsRepository,
)
from backend.database.repositories.system import (
    MAX_STORED_ISSUES,
    AuditRepository,
    IngestionRunRepository,
)
from backend.database.repositories.text import SecFilingRepository
from backend.database.session import Database

log = get_logger(__name__)

BarMode = Literal["incremental", "full", "refresh"]
ADJUSTMENT_TOLERANCE = 1e-4
NEWS_SYMBOL_CHUNK = 50


@dataclass
class IngestionResult:
    run_id: int
    dataset: str
    provider: str
    status: IngestionStatus = IngestionStatus.RUNNING
    rows_received: int = 0
    rows_inserted: int = 0
    rows_rejected: int = 0
    rows_warned: int = 0
    rows_skipped_incomplete: int = 0
    symbols_succeeded: list[str] = field(default_factory=list)
    symbols_failed: list[str] = field(default_factory=list)
    issues: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None

    def add_issues(self, issues: Sequence[ValidationIssue]) -> None:
        self.issues.extend(i.to_dict() for i in issues)

    def warn(self, code: str, message: str, symbol: str | None = None) -> None:
        self.rows_warned += 1
        self.issues.append(ValidationIssue(code, IssueSeverity.WARNING, message, symbol).to_dict())

    def fail(self, symbol: str, exc: Exception) -> None:
        self.symbols_failed.append(symbol)
        self.issues.append(
            ValidationIssue(
                "provider_error", IssueSeverity.ERROR, redact(str(exc)), symbol
            ).to_dict()
        )

    def decide_status(self) -> IngestionStatus:
        if self.error and not self.symbols_succeeded:
            return IngestionStatus.FAILED
        if self.symbols_failed and not self.symbols_succeeded:
            return IngestionStatus.FAILED
        if self.error or self.symbols_failed or self.rows_rejected:
            return IngestionStatus.PARTIAL
        return IngestionStatus.SUCCEEDED

    def summary(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "rows_received": self.rows_received,
            "rows_inserted": self.rows_inserted,
            "rows_rejected": self.rows_rejected,
            "rows_warned": self.rows_warned,
            "rows_skipped_incomplete": self.rows_skipped_incomplete,
            "symbols_failed": self.symbols_failed,
        }


class IngestionService:
    def __init__(
        self,
        db: Database,
        registry: ProviderRegistry,
        config: TradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        cache: Cache | None = None,
        edgar: Callable[[], SecEdgarClient] | None = None,
    ):
        self.db = db
        self.registry = registry
        self.config = config
        self.clock = clock
        self.calendar = calendar
        self.cache = cache
        # Builds an EDGAR client; None when SEC_EDGAR_USER_AGENT is not configured.
        self.edgar = edgar

    # -- run lifecycle ---------------------------------------------------------------

    def _run(
        self,
        dataset: Dataset,
        provider: MarketDataProvider | SecEdgarClient,
        parameters: dict[str, Any],
        triggered_by: str,
        work: Callable[[IngestionResult], None],
        lock_name: str,
    ) -> IngestionResult:
        if self.cache is not None:
            with self.cache.lock(lock_name, ttl_seconds=3600):
                return self._execute(dataset, provider, parameters, triggered_by, work)
        return self._execute(dataset, provider, parameters, triggered_by, work)

    def _execute(
        self,
        dataset: Dataset,
        provider: MarketDataProvider | SecEdgarClient,
        parameters: dict[str, Any],
        triggered_by: str,
        work: Callable[[IngestionResult], None],
    ) -> IngestionResult:
        with self.db.session() as s:
            run = IngestionRunRepository(s).start(
                dataset.value, provider.name, parameters, triggered_by, self.clock.now()
            )
            result = IngestionResult(run_id=run.id, dataset=dataset.value, provider=provider.name)
        try:
            work(result)
        except Exception as exc:  # record and surface every unexpected failure
            result.error = f"{type(exc).__name__}: {redact(str(exc))}"
            log.exception("ingestion run failed", extra={"run_id": result.run_id})
        result.status = result.decide_status()
        self._finish(result, triggered_by)
        log.info(
            "ingestion run finished",
            extra={
                "run_id": result.run_id,
                "dataset": dataset.value,
                "provider": provider.name,
                **result.summary(),
            },
        )
        return result

    def _finish(self, result: IngestionResult, actor: str) -> None:
        now = self.clock.now()
        with self.db.session() as s:
            run = IngestionRunRepository(s).get(result.run_id)
            assert run is not None
            run.status = result.status.value
            run.rows_received = result.rows_received
            run.rows_inserted = result.rows_inserted
            run.rows_rejected = result.rows_rejected
            run.rows_warned = result.rows_warned
            run.issues = result.issues[:MAX_STORED_ISSUES]
            run.error = result.error
            run.finished_at = now
            AuditRepository(s).record(
                actor,
                "ingestion.completed",
                now,
                entity_type="ingestion_run",
                entity_id=result.run_id,
                details={
                    "dataset": result.dataset,
                    "provider": result.provider,
                    **result.summary(),
                },
            )

    def _for_each_symbol(
        self,
        result: IngestionResult,
        symbols: Sequence[str],
        handle: Callable[[str], None],
    ) -> None:
        for symbol in symbols:
            try:
                handle(symbol)
                result.symbols_succeeded.append(symbol)
            except (ProviderAuthError, CapabilityNotSupportedError) as exc:
                # Every remaining symbol would fail the same way: stop calling the provider.
                result.fail(symbol, exc)
                result.error = redact(str(exc))
                return
            except ProviderError as exc:
                result.fail(symbol, exc)

    # -- bars ------------------------------------------------------------------------

    def ingest_bars(
        self,
        symbols: Sequence[str],
        *,
        timeframe: Timeframe | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        adjustment: Adjustment | None = None,
        provider: str | None = None,
        mode: BarMode = "incremental",
        triggered_by: str = "system",
    ) -> IngestionResult:
        symbols = [normalize_symbol(s) for s in symbols]
        timeframe = timeframe or self.config.data.default_timeframe
        adjustment = adjustment or self.config.data.bar_adjustment
        start = start or self.calendar.daily_bar_timestamp(
            date.fromisoformat(self.config.data.history_start)
        )
        end = end or self.clock.now()
        if start > end:
            raise ValueError("start must be before end")
        prov = self.registry.get(Capability.BARS, provider)
        params = {
            "symbols": symbols,
            "timeframe": timeframe.value,
            "adjustment": adjustment.value,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "mode": mode,
        }

        def work(result: IngestionResult) -> None:
            self._for_each_symbol(
                result,
                symbols,
                lambda sym: self._ingest_symbol_bars(
                    prov, sym, timeframe, adjustment, start, end, mode, result
                ),
            )

        return self._run(
            Dataset.BARS,
            prov,
            params,
            triggered_by,
            work,
            lock_name=f"ingest:bars:{prov.name}:{timeframe.value}:{adjustment.value}",
        )

    def _ingest_symbol_bars(
        self,
        provider: MarketDataProvider,
        symbol: str,
        timeframe: Timeframe,
        adjustment: Adjustment,
        start: datetime,
        end: datetime,
        mode: BarMode,
        result: IngestionResult,
    ) -> None:
        now = self.clock.now()
        with self.db.session() as s:
            instrument_id = InstrumentRepository(s).get_or_create(symbol, now).id
            bars_repo = BarRepository(s)
            latest = bars_repo.latest_ts(instrument_id, timeframe, adjustment)
            stored_latest = (
                bars_repo.get_at(instrument_id, timeframe, adjustment, latest) if latest else None
            )
            latest_close = stored_latest.close if stored_latest else None

        policy: Literal["ignore", "update"] = "update" if mode == "refresh" else "ignore"
        fetch_start = start
        overlap = mode == "incremental" and latest is not None and latest >= start
        if overlap:
            assert latest is not None
            fetch_start = latest  # re-fetch the last stored bar to detect re-based history
        if fetch_start > end:
            return

        bars = provider.get_bars(symbol, timeframe, fetch_start, end, adjustment)
        result.rows_received += len(bars)

        if overlap and latest_close:
            same = next((b for b in bars if b.ts == latest), None)
            if same is not None and abs(same.close / latest_close - 1) > ADJUSTMENT_TOLERANCE:
                if adjustment is Adjustment.RAW:
                    result.warn(
                        "stored_bar_mismatch",
                        f"provider close {same.close} differs from stored {latest_close} at "
                        f"{latest.isoformat() if latest else ''}; stored value kept",
                        symbol,
                    )
                else:
                    result.warn(
                        "adjustment_changed",
                        "adjusted history was re-based by the provider (split/dividend); "
                        "re-fetching full history and overwriting",
                        symbol,
                    )
                    bars = provider.get_bars(symbol, timeframe, start, end, adjustment)
                    result.rows_received += len(bars)
                    policy = "update"

        validation = validate_bars(
            bars, now=now, calendar=self.calendar, quality=self.config.data.quality
        )
        result.rows_rejected += len(validation.rejected)
        result.rows_warned += len(validation.warnings)
        result.rows_skipped_incomplete += len(validation.skipped_incomplete)
        result.add_issues(validation.issues)

        valid = []
        available = []
        for bar in validation.valid:
            avail = self.calendar.bar_available_at(bar.ts, timeframe)
            if bar.available_at is not None:
                avail = max(avail, bar.available_at)
            latency = "delayed" if bar.feed_type is DataFeedType.DELAYED else provider.latency
            valid.append(
                dataclasses.replace(bar, feed_type=classify_feed_type(avail, now, latency))
            )
            available.append(avail)

        with self.db.session() as s:
            result.rows_inserted += BarRepository(s).upsert(
                instrument_id, valid, available, now, policy=policy
            )

        if timeframe is Timeframe.DAY_1 and valid:
            self._report_daily_gaps(instrument_id, symbol, adjustment, result)

    def _report_daily_gaps(
        self, instrument_id: int, symbol: str, adjustment: Adjustment, result: IngestionResult
    ) -> None:
        with self.db.session() as s:
            stamps = BarRepository(s).timestamps(
                instrument_id,
                Timeframe.DAY_1,
                adjustment,
                datetime.min.replace(tzinfo=self.clock.now().tzinfo),
                self.clock.now(),
            )
        dates = sorted({self.calendar.local_date(ts) for ts in stamps})
        if len(dates) < 2:
            return
        gaps = missing_sessions(dates, dates[0], dates[-1], self.calendar)
        if gaps:
            sample = ", ".join(d.isoformat() for d in gaps[:5])
            result.warn(
                "missing_sessions",
                f"{len(gaps)} trading session(s) missing between {dates[0]} and {dates[-1]} "
                f"(first: {sample})",
                symbol,
            )

    # -- news ------------------------------------------------------------------------

    def ingest_news(
        self,
        symbols: Sequence[str],
        *,
        start: datetime,
        end: datetime | None = None,
        provider: str | None = None,
        triggered_by: str = "system",
    ) -> IngestionResult:
        symbols = [normalize_symbol(s) for s in symbols]
        end = end or self.clock.now()
        prov = self.registry.get(Capability.NEWS, provider)
        params = {"symbols": symbols, "start": start.isoformat(), "end": end.isoformat()}

        def work(result: IngestionResult) -> None:
            chunks = [
                symbols[i : i + NEWS_SYMBOL_CHUNK]
                for i in range(0, len(symbols), NEWS_SYMBOL_CHUNK)
            ]

            def handle_chunk(label: str) -> None:
                chunk = chunks[int(label)]
                items = prov.get_news(chunk, start, end)
                result.rows_received += len(items)
                accepted = self._validate_news(items, result)
                with self.db.session() as s:
                    result.rows_inserted += NewsRepository(s).upsert(accepted, self.clock.now())

            self._for_each_symbol(result, [str(i) for i in range(len(chunks))], handle_chunk)

        return self._run(Dataset.NEWS, prov, params, triggered_by, work, f"ingest:news:{prov.name}")

    def _validate_news(self, items: Sequence[NewsItem], result: IngestionResult) -> list[NewsItem]:
        now = self.clock.now()
        accepted: list[NewsItem] = []
        for item in items:
            problem = None
            if not item.headline:
                problem = ("empty_headline", "news item without headline")
            elif item.published_at.tzinfo is None:
                problem = ("naive_timestamp", "news timestamp has no timezone")
            elif item.published_at > now + timedelta(days=1):
                problem = ("future_timestamp", "news published more than a day in the future")
            if problem:
                result.rows_rejected += 1
                result.add_issues(
                    [ValidationIssue(problem[0], IssueSeverity.ERROR, problem[1], None, None)]
                )
                continue
            clean_symbols = []
            for sym in item.symbols:
                try:
                    clean_symbols.append(normalize_symbol(sym))
                except ValueError:
                    continue  # providers sometimes tag crypto pairs or foreign tickers
            accepted.append(dataclasses.replace(item, symbols=tuple(clean_symbols)))
        return accepted

    # -- earnings, financials, economic, instruments ---------------------------------

    def ingest_earnings(
        self,
        symbols: Sequence[str],
        *,
        start: date,
        end: date,
        provider: str | None = None,
        triggered_by: str = "system",
    ) -> IngestionResult:
        symbols = [normalize_symbol(s) for s in symbols]
        prov = self.registry.get(Capability.EARNINGS, provider)
        params = {"symbols": symbols, "start": start.isoformat(), "end": end.isoformat()}

        def work(result: IngestionResult) -> None:
            def handle(symbol: str) -> None:
                records = [r for r in prov.get_earnings([symbol], start, end) if r.symbol == symbol]
                self._store_keyed(result, records, EarningsRepository, symbol)

            self._for_each_symbol(result, symbols, handle)

        return self._run(
            Dataset.EARNINGS, prov, params, triggered_by, work, f"ingest:earnings:{prov.name}"
        )

    def ingest_financials(
        self, symbols: Sequence[str], *, provider: str | None = None, triggered_by: str = "system"
    ) -> IngestionResult:
        symbols = [normalize_symbol(s) for s in symbols]
        prov = self.registry.get(Capability.FINANCIALS, provider)

        def work(result: IngestionResult) -> None:
            def handle(symbol: str) -> None:
                self._store_keyed(result, prov.get_financials(symbol), FinancialsRepository, symbol)

            self._for_each_symbol(result, symbols, handle)

        return self._run(
            Dataset.FINANCIALS,
            prov,
            {"symbols": symbols},
            triggered_by,
            work,
            f"ingest:financials:{prov.name}",
        )

    def _store_keyed(
        self, result: IngestionResult, records: Sequence[Any], repo_cls: Any, symbol: str
    ) -> None:
        result.rows_received += len(records)
        now = self.clock.now()
        with self.db.session() as s:
            ids = {symbol: InstrumentRepository(s).get_or_create(symbol, now).id}
            result.rows_inserted += repo_cls(s).upsert(records, ids, now)

    def ingest_economic(
        self,
        series_ids: Sequence[str],
        *,
        provider: str | None = None,
        triggered_by: str = "system",
    ) -> IngestionResult:
        series_ids = [s.strip().upper() for s in series_ids]
        prov = self.registry.get(Capability.ECONOMIC, provider)

        def work(result: IngestionResult) -> None:
            def handle(series_id: str) -> None:
                records = prov.get_economic_series(series_id)
                result.rows_received += len(records)
                with self.db.session() as s:
                    result.rows_inserted += EconomicRepository(s).upsert(records, self.clock.now())

            self._for_each_symbol(result, series_ids, handle)

        return self._run(
            Dataset.ECONOMIC,
            prov,
            {"series": series_ids},
            triggered_by,
            work,
            f"ingest:economic:{prov.name}",
        )

    def ingest_instruments(
        self, symbols: Sequence[str], *, provider: str | None = None, triggered_by: str = "system"
    ) -> IngestionResult:
        symbols = [normalize_symbol(s) for s in symbols]
        prov = self.registry.get(Capability.INSTRUMENTS, provider)

        def work(result: IngestionResult) -> None:
            def handle(symbol: str) -> None:
                info = prov.get_instrument(symbol)
                result.rows_received += 1
                with self.db.session() as s:
                    InstrumentRepository(s).upsert_info(info, self.clock.now())
                result.rows_inserted += 1

            self._for_each_symbol(result, symbols, handle)

        return self._run(
            Dataset.INSTRUMENTS,
            prov,
            {"symbols": symbols},
            triggered_by,
            work,
            f"ingest:instruments:{prov.name}",
        )

    # -- SEC filings -----------------------------------------------------------------

    def edgar_client(self) -> SecEdgarClient:
        if self.edgar is None:
            raise ConfigurationError(USER_AGENT_HELP)
        return self.edgar()

    def ingest_filings(
        self,
        symbols: Sequence[str],
        *,
        forms: Sequence[str] | None = None,
        triggered_by: str = "system",
    ) -> IngestionResult:
        """Filing metadata (form, items, acceptance time, primary document) from EDGAR's
        recent-filings list of each symbol's company. Documents are not stored."""
        symbols = [normalize_symbol(s) for s in symbols]
        cfg = self.config.ai.sec_edgar
        wanted = set(forms or cfg.forms)
        client = self.edgar_client()
        params = {"symbols": symbols, "forms": sorted(wanted)}

        def work(result: IngestionResult) -> None:
            def handle(symbol: str) -> None:
                cik = client.cik_for(symbol)
                if cik is None:
                    result.warn("no_cik", f"{symbol} is not in EDGAR's ticker list", symbol)
                    return
                filings = client.recent_filings(cik, wanted)
                result.rows_received += len(filings)
                now = self.clock.now()
                with self.db.session() as s:
                    inst = InstrumentRepository(s).get_or_create(symbol, now)
                    rows = [
                        {
                            "instrument_id": inst.id,
                            "cik": f.cik,
                            "accession_number": f.accession_number,
                            "form": f.form,
                            "filing_date": f.filing_date,
                            "report_date": f.report_date,
                            "accepted_at": f.accepted_at,
                            "available_at": f.available_at,
                            "items": list(f.items),
                            "primary_document": f.primary_document,
                            "document_url": document_url(client.base_url, f),
                            "description": f.description,
                            # "sentiment" is left out: SQL NULL until scored (a Python
                            # None would be stored as JSON null).
                            "ingested_at": now,
                            "updated_at": now,
                        }
                        for f in filings
                    ]
                    result.rows_inserted += SecFilingRepository(s).upsert(rows)

            self._for_each_symbol(result, symbols, handle)

        try:
            return self._run(
                Dataset.FILINGS, client, params, triggered_by, work, "ingest:filings:sec_edgar"
            )
        finally:
            client.close()
