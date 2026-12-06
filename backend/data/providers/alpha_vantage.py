"""Alpha Vantage API (https://www.alphavantage.co/documentation/).

Auth: the ``apikey`` query parameter (the only option this API offers). Exceptions
never include URLs and the key is registered for log redaction.

Alpha Vantage reports errors and rate limits with HTTP 200 and a JSON body containing
``Error Message``, ``Note`` or ``Information``; these are detected and raised.
Daily bars only (intraday timestamp conventions are not used, to avoid ambiguity).
Financial statements carry no filing date, so availability is estimated
conservatively (period end + 45 days quarterly / + 90 days annual).
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from backend.core.calendar import NY, TradingCalendar
from backend.core.clock import Clock
from backend.core.enums import (
    Adjustment,
    Capability,
    DataFeedType,
    EarningsTime,
    StatementType,
    Timeframe,
)
from backend.core.errors import (
    CapabilityNotSupportedError,
    ProviderNotFoundError,
    ProviderRateLimitError,
    ProviderRequestError,
)
from backend.data.models import (
    Bar,
    EarningsRecord,
    EconomicObservationRecord,
    FinancialStatementRecord,
    NewsItem,
    Quote,
)
from backend.data.providers.base import MarketDataProvider, ny_datetime, to_date, to_float
from backend.data.providers.http import ProviderHTTPClient

QUARTERLY_FILING_LAG = timedelta(days=45)
ANNUAL_FILING_LAG = timedelta(days=90)


@dataclass(frozen=True)
class EconomicSeries:
    function: str
    params: dict[str, str]
    # Conservative delay from the observation date to public release.
    release_lag: timedelta


ECONOMIC_SERIES: dict[str, EconomicSeries] = {
    "CPI": EconomicSeries("CPI", {"interval": "monthly"}, timedelta(days=45)),
    "INFLATION": EconomicSeries("INFLATION", {}, timedelta(days=400)),
    "FEDERAL_FUNDS_RATE": EconomicSeries(
        "FEDERAL_FUNDS_RATE", {"interval": "monthly"}, timedelta(days=32)
    ),
    "UNEMPLOYMENT": EconomicSeries("UNEMPLOYMENT", {}, timedelta(days=40)),
    "NONFARM_PAYROLL": EconomicSeries("NONFARM_PAYROLL", {}, timedelta(days=40)),
    "RETAIL_SALES": EconomicSeries("RETAIL_SALES", {}, timedelta(days=45)),
    "REAL_GDP": EconomicSeries("REAL_GDP", {"interval": "quarterly"}, timedelta(days=125)),
    "TREASURY_YIELD_10Y": EconomicSeries(
        "TREASURY_YIELD", {"interval": "daily", "maturity": "10year"}, timedelta(days=1)
    ),
    "TREASURY_YIELD_2Y": EconomicSeries(
        "TREASURY_YIELD", {"interval": "daily", "maturity": "2year"}, timedelta(days=1)
    ),
}

_REPORT_TIME = {"pre-market": EarningsTime.BEFORE_OPEN, "post-market": EarningsTime.AFTER_CLOSE}
_STATEMENT_FUNCTIONS = {
    StatementType.INCOME: "INCOME_STATEMENT",
    StatementType.BALANCE: "BALANCE_SHEET",
    StatementType.CASH_FLOW: "CASH_FLOW",
}


class AlphaVantageProvider(MarketDataProvider):
    name = "alpha_vantage"
    capabilities = frozenset(
        {
            Capability.BARS,
            Capability.QUOTES,
            Capability.NEWS,
            Capability.EARNINGS,
            Capability.FINANCIALS,
            Capability.ECONOMIC,
        }
    )

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        clock: Clock,
        calendar: TradingCalendar,
        latency: str = "delayed",
        rate_per_minute: float = 5,
        timeout: float = 30.0,
        max_retries: int = 4,
        http: ProviderHTTPClient | None = None,
    ):
        http = http or ProviderHTTPClient(
            self.name,
            base_url,
            rate_per_minute=rate_per_minute,
            timeout=timeout,
            max_retries=max_retries,
        )
        super().__init__(clock=clock, calendar=calendar, latency=latency, http=http)
        self._api_key = api_key

    def _query(self, function: str, **params: Any) -> dict[str, Any]:
        assert self.http is not None
        data = self.http.get_json(
            "/query", {"function": function, **params, "apikey": self._api_key}
        )
        if not isinstance(data, dict):
            raise ProviderRequestError(self.name, f"unexpected response type for {function}")
        if "Error Message" in data:
            raise ProviderRequestError(
                self.name, f"{function}: invalid request (check symbol/parameters)"
            )
        for key in ("Note", "Information"):
            if key in data and len(data) <= 2:
                text = str(data[key]).lower()
                if "premium" in text:
                    raise ProviderRequestError(self.name, f"{function}: requires a premium plan")
                raise ProviderRateLimitError(self.name, f"{function}: rate limit reached")
        return data

    # -- bars ------------------------------------------------------------------------

    def get_bars(
        self,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        adjustment: Adjustment,
    ) -> list[Bar]:
        if timeframe is not Timeframe.DAY_1:
            raise CapabilityNotSupportedError("alpha_vantage provider serves daily bars only")
        if adjustment is Adjustment.SPLIT:
            raise CapabilityNotSupportedError("alpha_vantage offers raw or fully adjusted bars")
        adjusted = adjustment is Adjustment.ALL
        function = "TIME_SERIES_DAILY_ADJUSTED" if adjusted else "TIME_SERIES_DAILY"
        recent = (self.clock.now() - start) < timedelta(days=130)
        data = self._query(function, symbol=symbol, outputsize="compact" if recent else "full")
        series = data.get("Time Series (Daily)")
        if series is None:
            raise ProviderRequestError(self.name, f"{function}: no time series in response")
        start_d, end_d = start.astimezone(NY).date(), end.astimezone(NY).date()
        bars: list[Bar] = []
        for day_str, row in series.items():
            d = to_date(day_str)
            if d is None or not (start_d <= d <= end_d):
                continue
            o, h, low, c = (
                to_float(row.get(k)) for k in ("1. open", "2. high", "3. low", "4. close")
            )
            if adjusted:
                adj_close = to_float(row.get("5. adjusted close"))
                volume = to_float(row.get("6. volume"))
                factor = (adj_close / c) if (adj_close and c) else float("nan")
                o, h, low, c = (
                    x * factor if x is not None else float("nan") for x in (o, h, low, c)
                )
            else:
                volume = to_float(row.get("5. volume"))
            bars.append(
                Bar(
                    symbol=symbol,
                    timeframe=timeframe,
                    ts=self.calendar.daily_bar_timestamp(d),
                    open=o if o is not None else float("nan"),
                    high=h if h is not None else float("nan"),
                    low=low if low is not None else float("nan"),
                    close=c if c is not None else float("nan"),
                    volume=volume if volume is not None else float("nan"),
                    provider=self.name,
                    adjustment=adjustment,
                )
            )
        bars.sort(key=lambda b: b.ts)
        return bars

    def get_latest_quote(self, symbol: str) -> Quote:
        data = self._query("GLOBAL_QUOTE", symbol=symbol)
        q = data.get("Global Quote") or {}
        price = to_float(q.get("05. price"))
        day = to_date(q.get("07. latest trading day"))
        if not price or day is None:
            raise ProviderNotFoundError(self.name, f"no quote for {symbol}")
        # Only the trading *date* is given: stamp conservatively so it reads as old.
        now = self.clock.now()
        if self.calendar.is_session(day):
            session = self.calendar.session(day)
            ts = session.close if session.close <= now else session.open
        else:
            ts = ny_datetime(day, time(0, 0))
        return Quote(
            symbol=symbol,
            ts=ts,
            provider=self.name,
            feed_type=DataFeedType.DELAYED,
            received_at=now,
            last=price,
        )

    # -- news ------------------------------------------------------------------------

    def get_news(
        self, symbols: Sequence[str], start: datetime, end: datetime, limit: int = 1000
    ) -> list[NewsItem]:
        fmt = "%Y%m%dT%H%M"
        data = self._query(
            "NEWS_SENTIMENT",
            tickers=",".join(symbols),
            time_from=start.astimezone(NY).strftime(fmt),
            time_to=end.astimezone(NY).strftime(fmt),
            limit=min(limit, 1000),
            sort="EARLIEST",
        )
        items: list[NewsItem] = []
        for n in data.get("feed") or []:
            raw_ts = str(n.get("time_published") or "")
            try:
                # Interpreted as US/Eastern. If the true zone were UTC this would make the
                # story available *later* than reality, never earlier (no look-ahead).
                published = datetime.strptime(raw_ts, "%Y%m%dT%H%M%S").replace(tzinfo=NY)
            except ValueError:
                continue
            url = n.get("url") or ""
            ticker_sentiment = n.get("ticker_sentiment") or []
            items.append(
                NewsItem(
                    provider=self.name,
                    provider_id=hashlib.sha256(url.encode() or raw_ts.encode()).hexdigest()[:40],
                    headline=str(n.get("title") or "").strip(),
                    published_at=published.astimezone(UTC),
                    symbols=tuple(
                        str(t.get("ticker", "")).upper()
                        for t in ticker_sentiment
                        if t.get("ticker")
                    ),
                    summary=n.get("summary") or None,
                    url=url or None,
                    source=n.get("source") or None,
                    author=", ".join(n.get("authors") or []) or None,
                    provider_sentiment={
                        "overall_score": to_float(n.get("overall_sentiment_score")),
                        "overall_label": n.get("overall_sentiment_label"),
                        "tickers": [
                            {
                                "ticker": t.get("ticker"),
                                "relevance": to_float(t.get("relevance_score")),
                                "score": to_float(t.get("ticker_sentiment_score")),
                                "label": t.get("ticker_sentiment_label"),
                            }
                            for t in ticker_sentiment
                        ],
                    },
                )
            )
        return items

    # -- fundamentals ----------------------------------------------------------------

    def get_earnings(self, symbols: Sequence[str], start: date, end: date) -> list[EarningsRecord]:
        records: list[EarningsRecord] = []
        for symbol in symbols:
            data = self._query("EARNINGS", symbol=symbol)
            for e in data.get("quarterlyEarnings") or []:
                reported = to_date(e.get("reportedDate"))
                if reported is None or not (start <= reported <= end):
                    continue
                records.append(
                    EarningsRecord(
                        symbol=symbol,
                        provider=self.name,
                        report_date=reported,
                        time_of_day=_REPORT_TIME.get(
                            str(e.get("reportTime") or ""), EarningsTime.UNKNOWN
                        ),
                        fiscal_period_end=to_date(e.get("fiscalDateEnding")),
                        eps_estimate=to_float(e.get("estimatedEPS")),
                        eps_actual=to_float(e.get("reportedEPS")),
                    )
                )
        return records

    def get_financials(self, symbol: str) -> list[FinancialStatementRecord]:
        records: list[FinancialStatementRecord] = []
        for statement_type, function in _STATEMENT_FUNCTIONS.items():
            data = self._query(function, symbol=symbol)
            for key, period, lag in (
                ("quarterlyReports", "Q", QUARTERLY_FILING_LAG),
                ("annualReports", "FY", ANNUAL_FILING_LAG),
            ):
                for report in data.get(key) or []:
                    period_end = to_date(report.get("fiscalDateEnding"))
                    if period_end is None:
                        continue
                    items = {
                        k: to_float(v)
                        for k, v in report.items()
                        if k not in {"fiscalDateEnding", "reportedCurrency"}
                    }
                    records.append(
                        FinancialStatementRecord(
                            symbol=symbol,
                            provider=self.name,
                            statement_type=statement_type,
                            fiscal_period=period,
                            period_end=period_end,
                            available_at=ny_datetime(period_end + lag, time(0, 0)),
                            available_at_estimated=True,
                            currency=report.get("reportedCurrency"),
                            line_items=items,
                        )
                    )
        return records

    def get_economic_series(self, series_id: str) -> list[EconomicObservationRecord]:
        spec = ECONOMIC_SERIES.get(series_id)
        if spec is None:
            raise CapabilityNotSupportedError(
                f"unknown economic series {series_id!r}; known: {sorted(ECONOMIC_SERIES)}"
            )
        data = self._query(spec.function, **spec.params)
        unit = data.get("unit")
        out: list[EconomicObservationRecord] = []
        for row in data.get("data") or []:
            obs = to_date(row.get("date"))
            if obs is None:
                continue
            out.append(
                EconomicObservationRecord(
                    series_id=series_id,
                    observation_date=obs,
                    value=to_float(row.get("value")),
                    unit=unit,
                    provider=self.name,
                    available_at=ny_datetime(obs + spec.release_lag, time(8, 30)),
                    available_at_estimated=True,
                )
            )
        return out
