"""Provider parsing tests.

Mocked responses follow each provider's documented response format. All values are
synthetic test values, not market data.
"""

from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
import respx

from backend.core.calendar import TradingCalendar
from backend.core.clock import FixedClock
from backend.core.config import load_settings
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
from backend.data.providers.alpaca import AlpacaProvider
from backend.data.providers.alpha_vantage import AlphaVantageProvider
from backend.data.providers.csv_provider import CSVProvider
from backend.data.providers.finnhub import FinnhubProvider
from backend.data.providers.http import ProviderHTTPClient
from backend.data.providers.polygon import PolygonProvider
from backend.data.providers.registry import build_registry

CAL = TradingCalendar()
CLOCK = FixedClock(datetime(2024, 1, 5, 22, 0, tzinfo=UTC))
START = datetime(2024, 1, 2, tzinfo=UTC)
END = datetime(2024, 1, 5, 23, tzinfo=UTC)


def http(name, base, headers=None):
    return ProviderHTTPClient(
        name, base, headers=headers, rate_per_minute=6000, sleep=lambda s: None
    )


# -- Alpaca ---------------------------------------------------------------------------

ALPACA = "https://data.alpaca.markets"


def alpaca(feed="iex"):
    return AlpacaProvider(
        key_id="AKTEST",
        secret_key="SKTEST",
        base_url=ALPACA,
        feed=feed,
        clock=CLOCK,
        calendar=CAL,
        http=http("alpaca", ALPACA, {"APCA-API-KEY-ID": "AKTEST", "APCA-API-SECRET-KEY": "SKTEST"}),
    )


@respx.mock
def test_alpaca_bars_paginate():
    route = respx.get(f"{ALPACA}/v2/stocks/AAPL/bars").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "bars": [
                        {
                            "t": "2024-01-02T05:00:00Z",
                            "o": 10.0,
                            "h": 11.0,
                            "l": 9.5,
                            "c": 10.5,
                            "v": 1000,
                            "n": 10,
                            "vw": 10.2,
                        },
                    ],
                    "symbol": "AAPL",
                    "next_page_token": "abc",
                },
            ),
            httpx.Response(
                200,
                json={
                    "bars": [
                        {
                            "t": "2024-01-03T05:00:00Z",
                            "o": 10.5,
                            "h": 11.5,
                            "l": 10.0,
                            "c": 11.0,
                            "v": 2000,
                            "n": 20,
                            "vw": 10.8,
                        },
                    ],
                    "symbol": "AAPL",
                    "next_page_token": None,
                },
            ),
        ]
    )
    bars = alpaca().get_bars("AAPL", Timeframe.DAY_1, START, END, Adjustment.ALL)
    assert [b.close for b in bars] == [10.5, 11.0]
    assert bars[0].ts == CAL.daily_bar_timestamp(date(2024, 1, 2))
    assert (
        bars[0].vwap == 10.2 and bars[0].trade_count == 10 and bars[0].adjustment is Adjustment.ALL
    )
    first, second = route.calls[0].request, route.calls[1].request
    assert first.url.params["timeframe"] == "1Day" and first.url.params["adjustment"] == "all"
    assert first.url.params["feed"] == "iex"
    assert second.url.params["page_token"] == "abc"
    assert first.headers["APCA-API-KEY-ID"] == "AKTEST"


@respx.mock
def test_alpaca_quote_and_feed_latency():
    respx.get(f"{ALPACA}/v2/stocks/AAPL/quotes/latest").mock(
        return_value=httpx.Response(
            200,
            json={
                "symbol": "AAPL",
                "quote": {
                    "t": "2024-01-05T20:59:59.123456789Z",
                    "bp": 10.0,
                    "bs": 3,
                    "ap": 10.02,
                    "as": 4,
                    "ax": "V",
                    "bx": "V",
                    "c": ["R"],
                    "z": "C",
                },
            },
        )
    )
    q = alpaca().get_latest_quote("AAPL")
    assert (q.bid, q.ask, q.bid_size, q.ask_size) == (10.0, 10.02, 3.0, 4.0)
    assert q.ts == datetime(2024, 1, 5, 20, 59, 59, 123456, tzinfo=UTC)
    assert q.feed_type is DataFeedType.REALTIME
    assert alpaca(feed="delayed_sip").get_latest_quote("AAPL").feed_type is DataFeedType.DELAYED


@respx.mock
def test_alpaca_news():
    respx.get(f"{ALPACA}/v1beta1/news").mock(
        return_value=httpx.Response(
            200,
            json={
                "news": [
                    {
                        "id": 42,
                        "headline": " Test headline ",
                        "author": "a",
                        "created_at": "2024-01-03T14:00:00Z",
                        "updated_at": "2024-01-03T14:00:00Z",
                        "summary": "s",
                        "url": "https://n.test/1",
                        "symbols": ["AAPL", "MSFT"],
                        "source": "benzinga",
                    }
                ],
                "next_page_token": None,
            },
        )
    )
    items = alpaca().get_news(["AAPL"], START, END)
    assert items[0].provider_id == "42" and items[0].headline == "Test headline"
    assert items[0].symbols == ("AAPL", "MSFT")


# -- Polygon --------------------------------------------------------------------------

POLY = "https://api.polygon.io"


def polygon():
    return PolygonProvider(
        api_key="PKTEST",
        base_url=POLY,
        clock=CLOCK,
        calendar=CAL,
        http=http("polygon", POLY, {"Authorization": "Bearer PKTEST"}),
    )


@respx.mock
def test_polygon_aggregates_follow_next_url_and_flag_delayed():
    respx.get(url__regex=rf"{POLY}/v2/aggs/ticker/AAPL/range/1/day/\d+/\d+").mock(
        return_value=httpx.Response(
            200,
            json={
                "ticker": "AAPL",
                "status": "OK",
                "adjusted": True,
                "results": [
                    {
                        "t": 1704171600000,
                        "o": 10,
                        "h": 11,
                        "l": 9,
                        "c": 10.5,
                        "v": 100.0,
                        "vw": 10.1,
                        "n": 5,
                    }
                ],
                "next_url": f"{POLY}/v2/aggs/ticker/AAPL/range/1/day/next?cursor=xyz",
            },
        )
    )
    respx.get(f"{POLY}/v2/aggs/ticker/AAPL/range/1/day/next").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "DELAYED",
                "results": [
                    {"t": 1704258000000, "o": 10.5, "h": 11, "l": 10, "c": 10.8, "v": 120.0}
                ],
            },
        )
    )
    bars = polygon().get_bars("AAPL", Timeframe.DAY_1, START, END, Adjustment.SPLIT)
    assert [b.ts for b in bars] == [
        CAL.daily_bar_timestamp(date(2024, 1, 2)),
        CAL.daily_bar_timestamp(date(2024, 1, 3)),
    ]
    assert bars[0].feed_type is DataFeedType.HISTORICAL
    assert bars[1].feed_type is DataFeedType.DELAYED
    assert bars[1].vwap is None


def test_polygon_rejects_dividend_adjustment():
    with pytest.raises(CapabilityNotSupportedError, match="split-adjusted"):
        polygon().get_bars("AAPL", Timeframe.DAY_1, START, END, Adjustment.ALL)


@respx.mock
def test_polygon_financials_use_filing_date():
    respx.get(f"{POLY}/vX/reference/financials").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "start_date": "2023-07-02",
                            "end_date": "2023-09-30",
                            "filing_date": "2023-11-03",
                            "fiscal_period": "Q4",
                            "fiscal_year": "2023",
                            "financials": {
                                "income_statement": {
                                    "revenues": {
                                        "value": 1000.0,
                                        "unit": "USD",
                                        "label": "Revenues",
                                    }
                                },
                                "balance_sheet": {
                                    "assets": {"value": 5000.0, "unit": "USD", "label": "Assets"}
                                },
                            },
                        }
                    ]
                },
            ),
            httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "start_date": "2022-10-01",
                            "end_date": "2023-09-30",
                            "fiscal_period": "FY",
                            "fiscal_year": "2023",
                            "financials": {"income_statement": {"revenues": {"value": 4000.0}}},
                        }
                    ]
                },
            ),
        ]
    )
    recs = polygon().get_financials("AAPL")
    q = [r for r in recs if r.fiscal_period == "Q4"]
    assert {r.statement_type for r in q} == {StatementType.INCOME, StatementType.BALANCE}
    income = next(r for r in q if r.statement_type is StatementType.INCOME)
    assert income.line_items == {"revenues": 1000.0}
    assert income.filed_date == date(2023, 11, 3) and not income.available_at_estimated
    assert income.available_at == datetime(2023, 11, 4, 4, 0, tzinfo=UTC)  # next day 00:00 ET
    annual = next(r for r in recs if r.fiscal_period == "FY")
    assert annual.available_at_estimated  # no filing date -> conservative estimate


@respx.mock
def test_polygon_quote_and_instrument():
    respx.get(f"{POLY}/v2/last/nbbo/AAPL").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "OK",
                "results": {"P": 10.02, "S": 2, "p": 10.0, "s": 3, "t": 1704488399000000000},
            },
        )
    )
    q = polygon().get_latest_quote("AAPL")
    assert (q.bid, q.ask) == (10.0, 10.02)
    assert q.ts == datetime(2024, 1, 5, 20, 59, 59, tzinfo=UTC)
    respx.get(f"{POLY}/v3/reference/tickers/OLD").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": {
                    "ticker": "OLD",
                    "name": "Old Co",
                    "market": "stocks",
                    "primary_exchange": "XNYS",
                    "type": "CS",
                    "active": False,
                    "currency_name": "usd",
                    "list_date": "1999-01-04",
                    "delisted_utc": "2020-05-01T00:00:00Z",
                }
            },
        )
    )
    info = polygon().get_instrument("OLD")
    assert (
        not info.is_active
        and info.delisted_date == date(2020, 5, 1)
        and info.listed_date == date(1999, 1, 4)
    )


# -- Finnhub --------------------------------------------------------------------------

FINN = "https://finnhub.io/api/v1"


def finnhub():
    return FinnhubProvider(
        api_key="FKTEST",
        base_url=FINN,
        clock=CLOCK,
        calendar=CAL,
        http=http("finnhub", FINN, {"X-Finnhub-Token": "FKTEST"}),
    )


@respx.mock
def test_finnhub_quote_is_last_price_only():
    respx.get(f"{FINN}/quote", params={"symbol": "AAPL"}).mock(
        return_value=httpx.Response(
            200,
            json={
                "c": 10.5,
                "d": 0.1,
                "dp": 1.0,
                "h": 11,
                "l": 10,
                "o": 10.2,
                "pc": 10.4,
                "t": 1704488400,
            },
        )
    )
    respx.get(f"{FINN}/quote", params={"symbol": "ZZZZ"}).mock(
        return_value=httpx.Response(200, json={"c": 0, "t": 0})
    )
    q = finnhub().get_latest_quote("AAPL")
    assert q.last == 10.5 and q.bid is None and q.feed_type is DataFeedType.DELAYED
    with pytest.raises(ProviderNotFoundError):
        finnhub().get_latest_quote("ZZZZ")


@respx.mock
def test_finnhub_candles_and_earnings():
    respx.get(f"{FINN}/stock/candle").mock(
        return_value=httpx.Response(
            200,
            json={
                "s": "ok",
                "t": [1704153600, 1704240000],
                "o": [10, 10.5],
                "h": [11, 11],
                "l": [9, 10],
                "c": [10.5, 10.8],
                "v": [100, 200],
            },
        )
    )
    bars = finnhub().get_bars("AAPL", Timeframe.DAY_1, START, END, Adjustment.SPLIT)
    assert [b.ts for b in bars] == [
        CAL.daily_bar_timestamp(date(2024, 1, 2)),
        CAL.daily_bar_timestamp(date(2024, 1, 3)),
    ]
    with pytest.raises(CapabilityNotSupportedError):
        finnhub().get_bars("AAPL", Timeframe.DAY_1, START, END, Adjustment.RAW)
    respx.get(f"{FINN}/calendar/earnings").mock(
        return_value=httpx.Response(
            200,
            json={
                "earningsCalendar": [
                    {
                        "date": "2024-02-01",
                        "epsActual": 2.1,
                        "epsEstimate": 2.0,
                        "hour": "amc",
                        "quarter": 1,
                        "revenueActual": 1.0e9,
                        "revenueEstimate": 0.9e9,
                        "symbol": "AAPL",
                        "year": 2024,
                    }
                ]
            },
        )
    )
    recs = finnhub().get_earnings(["AAPL"], date(2024, 1, 1), date(2024, 3, 1))
    assert recs[0].time_of_day is EarningsTime.AFTER_CLOSE and recs[0].eps_actual == 2.1


# -- Alpha Vantage --------------------------------------------------------------------

AV = "https://www.alphavantage.co"


def av():
    return AlphaVantageProvider(
        api_key="AVTESTKEY", base_url=AV, clock=CLOCK, calendar=CAL, http=http("alpha_vantage", AV)
    )


@respx.mock
def test_alpha_vantage_adjusted_daily_bars():
    route = respx.get(f"{AV}/query").mock(
        return_value=httpx.Response(
            200,
            json={
                "Meta Data": {},
                "Time Series (Daily)": {
                    "2024-01-03": {
                        "1. open": "20",
                        "2. high": "22",
                        "3. low": "19",
                        "4. close": "21",
                        "5. adjusted close": "10.5",
                        "6. volume": "100",
                        "7. dividend amount": "0",
                        "8. split coefficient": "1",
                    },
                    "2024-01-02": {
                        "1. open": "20",
                        "2. high": "21",
                        "3. low": "19",
                        "4. close": "20",
                        "5. adjusted close": "10",
                        "6. volume": "50",
                        "7. dividend amount": "0",
                        "8. split coefficient": "1",
                    },
                    "2023-12-29": {
                        "1. open": "20",
                        "2. high": "21",
                        "3. low": "19",
                        "4. close": "20",
                        "5. adjusted close": "10",
                        "6. volume": "50",
                        "7. dividend amount": "0",
                        "8. split coefficient": "1",
                    },
                },
            },
        )
    )
    bars = av().get_bars("AAPL", Timeframe.DAY_1, START, END, Adjustment.ALL)
    assert [b.close for b in bars] == [10.0, 10.5]  # sorted, filtered to range, adjusted
    assert bars[1].high == pytest.approx(11.0)
    params = route.calls.last.request.url.params
    assert params["function"] == "TIME_SERIES_DAILY_ADJUSTED" and params["apikey"] == "AVTESTKEY"


@pytest.mark.parametrize(
    ("body", "exc"),
    [
        (
            {
                "Note": "Thank you for using Alpha Vantage! Our standard API call frequency "
                "is 5 calls per minute"
            },
            ProviderRateLimitError,
        ),
        ({"Information": "This is a premium endpoint."}, ProviderRequestError),
        ({"Error Message": "Invalid API call."}, ProviderRequestError),
    ],
)
@respx.mock
def test_alpha_vantage_errors_in_200_responses(body, exc):
    respx.get(f"{AV}/query").mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(exc) as info:
        av().get_bars("AAPL", Timeframe.DAY_1, START, END, Adjustment.RAW)
    assert "AVTESTKEY" not in str(info.value)


@respx.mock
def test_alpha_vantage_economic_series_point_in_time():
    respx.get(f"{AV}/query").mock(
        return_value=httpx.Response(
            200,
            json={
                "name": "Consumer Price Index",
                "interval": "monthly",
                "unit": "index 1982-1984=100",
                "data": [
                    {"date": "2023-12-01", "value": "306.746"},
                    {"date": "2023-11-01", "value": "."},
                ],
            },
        )
    )
    recs = av().get_economic_series("CPI")
    assert recs[0].value == pytest.approx(306.746) and recs[1].value is None
    # December CPI is not treated as known until mid-January.
    assert recs[0].available_at > datetime(2024, 1, 10, tzinfo=UTC)
    assert recs[0].available_at_estimated
    with pytest.raises(CapabilityNotSupportedError):
        av().get_economic_series("NOT_A_SERIES")


@respx.mock
def test_alpha_vantage_news_sentiment():
    respx.get(f"{AV}/query").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": "1",
                "feed": [
                    {
                        "title": "T",
                        "url": "https://n.test/a",
                        "time_published": "20240103T093000",
                        "authors": ["x"],
                        "summary": "s",
                        "source": "src",
                        "overall_sentiment_score": 0.2,
                        "overall_sentiment_label": "Somewhat-Bullish",
                        "ticker_sentiment": [
                            {
                                "ticker": "AAPL",
                                "relevance_score": "0.9",
                                "ticker_sentiment_score": "0.3",
                                "ticker_sentiment_label": "Bullish",
                            }
                        ],
                    }
                ],
            },
        )
    )
    items = av().get_news(["AAPL"], START, END)
    assert items[0].published_at == datetime(2024, 1, 3, 14, 30, tzinfo=UTC)  # 09:30 ET
    assert items[0].provider_sentiment["tickers"][0]["score"] == 0.3


def test_alpha_vantage_daily_only():
    with pytest.raises(CapabilityNotSupportedError):
        av().get_bars("AAPL", Timeframe.MIN_5, START, END, Adjustment.RAW)


# -- CSV ------------------------------------------------------------------------------


def test_csv_provider(tmp_path: Path):
    (tmp_path / "AAPL_1Day_raw.csv").write_text(
        "date,open,high,low,close,volume\n2024-01-02,10,11,9,10.5,1000\n2024-01-03,10.5,11,10,x,2000\n"
    )
    p = CSVProvider(directory=tmp_path, clock=CLOCK, calendar=CAL)
    bars = p.get_bars("AAPL", Timeframe.DAY_1, START, END, Adjustment.RAW)
    assert bars[0].ts == CAL.daily_bar_timestamp(date(2024, 1, 2))
    assert bars[1].close != bars[1].close  # NaN -> rejected later by validation
    with pytest.raises(ProviderNotFoundError):
        p.get_bars("MSFT", Timeframe.DAY_1, START, END, Adjustment.RAW)
    with pytest.raises(ValueError):
        p.path_for("../etc", Timeframe.DAY_1, Adjustment.RAW)


def test_csv_intraday_requires_timezone(tmp_path: Path):
    (tmp_path / "AAPL_5Min_raw.csv").write_text(
        "timestamp,open,high,low,close,volume\n2024-01-02 09:30:00,1,1,1,1,1\n"
    )
    p = CSVProvider(directory=tmp_path, clock=CLOCK, calendar=CAL)
    with pytest.raises(ProviderRequestError, match="timestamp"):
        p.get_bars("AAPL", Timeframe.MIN_5, START, END, Adjustment.RAW)


# -- Registry -------------------------------------------------------------------------


def test_registry_routes_configured_providers(trading_config, tmp_path):
    settings = load_settings(
        _env_file=None,
        alpaca_api_key_id="AK",
        alpaca_api_secret_key="SK",
        csv_data_dir=str(tmp_path),
    )
    reg = build_registry(settings, trading_config, CLOCK, CAL)
    assert set(reg.providers) == {"alpaca", "csv"}
    assert reg.get(Capability.BARS).name == "alpaca"
    assert reg.get(Capability.BARS, "csv").name == "csv"
    with pytest.raises(CapabilityNotSupportedError, match="not configured"):
        reg.get(Capability.EARNINGS)  # routed to finnhub, which has no key
    with pytest.raises(CapabilityNotSupportedError, match="does not support"):
        reg.get(Capability.NEWS, "csv")
    table = reg.routing_table()
    assert table["bars"] == "alpaca" and table["earnings"] is None
    assert all("SK" not in str(s) for s in reg.status())
    reg.close()
