from datetime import timedelta
from unittest.mock import Mock

import httpx
import pytest
import respx

from backend.core.config import ScannerConfig
from backend.core.enums import Capability, IngestionStatus
from backend.core.errors import CapabilityNotSupportedError, ProviderError, ProviderUnavailableError
from backend.data.ingestion import IngestionResult, IngestionService
from backend.data.models import InstrumentInfo, UniverseAsset
from backend.data.providers.alpaca import AlpacaProvider
from backend.data.providers.base import MarketDataProvider
from backend.data.providers.http import ProviderHTTPClient
from backend.data.providers.polygon import PolygonProvider
from backend.data.providers.registry import ProviderRegistry, build_registry
from backend.data.universe import UniverseService
from backend.database.base import Base
from backend.database.repositories.market import InstrumentRepository
from backend.database.session import Database


def scanner_config(**kwargs):
    return ScannerConfig().model_copy(
        update={"universe_source": "provider", "refresh_market_data": False, **kwargs}
    )


def asset(symbol, **kwargs):
    return UniverseAsset(InstrumentInfo(symbol=symbol, provider="fake", **kwargs))


@pytest.fixture
def db():
    database = Database("sqlite:///:memory:")
    Base.metadata.create_all(database.engine)
    yield database
    database.dispose()


@pytest.fixture
def universe(db, clock, calendar, trading_config):
    provider = Mock(spec=MarketDataProvider)
    provider.name = "fake"
    provider.supports.return_value = True
    provider.list_assets.return_value = [asset("MSFT"), asset("aapl")]
    registry = ProviderRegistry({"fake": provider}, {Capability.BARS: "fake"})
    ingestion = IngestionService(db, registry, trading_config, clock, calendar)
    return UniverseService(db, registry, ingestion, clock, calendar), provider


def test_discovery_normalizes_bounds_and_upserts_without_changing_membership(universe, db, clock):
    service, provider = universe
    with db.session() as session:
        repo = InstrumentRepository(session)
        repo.upsert_info(InstrumentInfo("OLD", "original", name="Keep me"), clock.now())
        repo.add_membership("historic", "OLD", clock.now().date(), None, "original", clock.now())
    provider.list_assets.return_value += [asset("bad symbol"), asset("DEAD", is_active=False)]
    result = service.prepare(clock.now(), scanner_config(max_universe=1))
    assert result["symbols"] == ["AAPL"]
    assert result["scope"] == "us_market" and not result["complete"]
    assert result["counts"] == {
        "discovered": 4,
        "valid": 3,
        "invalid": 1,
        "duplicates": 0,
        "active": 2,
        "selected": 1,
        "unknown_tradability": 3,
        "unknown_halt_state": 3,
        "unknown_instrument_type": 3,
    }
    assert result["assets"]["AAPL"]["tradable"] is None
    assert any("full market coverage is incomplete" in warning for warning in result["warnings"])
    with db.session() as session:
        repo = InstrumentRepository(session)
        assert repo.get("MSFT") is not None
        assert repo.get("OLD").is_active
        assert repo.universe_as_of("historic", clock.now().date()) == ["OLD"]


def test_stored_mode_has_no_provider_calls_and_no_false_full_market_claim(universe, db, clock):
    service, provider = universe
    with db.session() as session:
        InstrumentRepository(session).upsert_info(
            InstrumentInfo("SPY", "stored", instrument_type="ETF"), clock.now()
        )
    result = service.prepare(clock.now(), scanner_config(universe_source="stored"))
    # Configured symbols without stored bars remain visible as missing-data evaluations.
    assert set(result["symbols"]) == {"SPY", *service.ingestion.config.universe.symbols}
    assert result["assets"]["SPY"]["instrument_type"] == "ETF"
    assert result["scope"] == "stored" and result["complete"]
    provider.list_assets.assert_not_called()
    provider.get_bars.assert_not_called()


def test_unsupported_discovery_never_falls_back(universe, clock):
    service, provider = universe
    provider.list_assets.side_effect = CapabilityNotSupportedError("no discovery")
    with pytest.raises(CapabilityNotSupportedError, match="no discovery"):
        service.prepare(clock.now(), scanner_config())
    provider.list_assets.side_effect = ProviderUnavailableError("fake", "unavailable")
    result = service.prepare(clock.now(), scanner_config())
    assert not result["complete"] and result["symbols"] == []
    assert result["scope"] == "us_market"


def test_past_discovery_is_explicitly_incomplete(universe, clock):
    service, _ = universe
    result = service.prepare(clock.now() - timedelta(days=10), scanner_config())
    assert not result["complete"]
    assert any("Historical discovery scope is unsupported" in w for w in result["warnings"])


def test_duplicate_normalized_assets_and_unknown_facts_are_reported(universe, clock):
    service, provider = universe
    provider.list_assets.return_value = [asset("AAPL"), asset("AAPL")]
    result = service.prepare(clock.now(), scanner_config())
    assert result["symbols"] == ["AAPL"] and result["counts"]["duplicates"] == 1
    assert result["complete"]
    assert any("account tradability is unknown" in w for w in result["warnings"])


def test_refresh_requests_proxies_and_completed_session_but_empty_success_is_incomplete(
    universe, clock, calendar
):
    service, _ = universe
    ingestion = Mock(
        return_value=IngestionResult(
            7, "bars", "fake", status=IngestionStatus.SUCCEEDED, symbols_succeeded=["AAPL", "MSFT"]
        )
    )
    service.ingestion.ingest_bars = ingestion
    result = service.prepare(clock.now(), scanner_config(refresh_market_data=True))
    request = ingestion.call_args
    assert {"AAPL", "MSFT", "SPY", "QQQ", "IWM", "XLK"} <= set(request.args[0])
    assert (
        request.kwargs["end"]
        == calendar.session(calendar.last_completed_session(clock.now())).close
    )
    assert request.kwargs["provider"] == "fake"
    assert result["ingestion"]["run_id"] == 7
    assert result["ingestion"]["missing_completed_session"]
    assert not result["complete"]


def test_refresh_provider_failure_is_reported(universe, clock):
    service, _ = universe
    service.ingestion.ingest_bars = Mock(side_effect=ProviderUnavailableError("fake", "offline"))
    result = service.prepare(clock.now(), scanner_config(refresh_market_data=True))
    assert not result["complete"]
    assert result["ingestion"]["status"] == "failed"


def test_refresh_accepts_sector_etf_ticker_values(universe, clock):
    service, _ = universe
    service.ingestion.config = service.ingestion.config.model_copy(
        update={
            "universe": service.ingestion.config.universe.model_copy(
                update={"sector_etfs": {"TECH": "XLK"}}
            )
        }
    )
    request = Mock(side_effect=ProviderUnavailableError("fake", "offline"))
    service.ingestion.ingest_bars = request
    service.prepare(clock.now(), scanner_config(refresh_market_data=True))
    assert "XLK" in request.call_args.args[0]
    assert "TECH" not in request.call_args.args[0]


def transport_http(name, base_url, handler):
    return ProviderHTTPClient(
        name, base_url, transport=httpx.MockTransport(handler), rate_per_minute=60000
    )


@respx.mock
def test_alpaca_assets_use_only_read_only_paper_endpoint_with_data_credentials(clock, calendar):
    requests = []

    def handler(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.url.host == "paper-api.alpaca.markets"
        assert request.url.path == "/v2/assets"
        assert request.headers["APCA-API-KEY-ID"] == "data-key"
        assert request.headers["APCA-API-SECRET-KEY"] == "data-secret"
        return httpx.Response(
            200,
            json=[
                {
                    "symbol": "TEST",
                    "class": "us_equity",
                    "exchange": "NASDAQ",
                    "status": "active",
                    "tradable": False,
                }
            ],
        )

    respx.get("https://paper-api.alpaca.markets/v2/assets").mock(side_effect=handler)
    provider = AlpacaProvider(
        key_id="data-key",
        secret_key="data-secret",
        base_url="https://data.alpaca.markets",
        feed="iex",
        clock=clock,
        calendar=calendar,
    )
    assets = provider.list_assets()
    assert len(requests) == 1
    assert assets[0].tradable is False
    assert assets[0].halted is None
    assert assets[0].instrument.instrument_type is None
    provider.close()


def test_base_provider_discovery_unsupported(clock, calendar):
    provider = MarketDataProvider(clock=clock, calendar=calendar)
    provider.name = "unsupported"
    with pytest.raises(CapabilityNotSupportedError, match="US asset discovery"):
        provider.list_assets()


@pytest.mark.parametrize("failure", ["cycle", "limit"])
def test_alpaca_pagination_never_silently_truncates(clock, calendar, monkeypatch, failure):
    from backend.data.providers import alpaca

    monkeypatch.setattr(alpaca, "_MAX_PAGES", 2)
    calls = []

    def handler(request):
        calls.append(request)
        token = "same" if failure == "cycle" else str(len(calls))
        return httpx.Response(200, json={"bars": [], "next_page_token": token})

    provider = AlpacaProvider(
        key_id="test",
        secret_key="test",
        base_url="https://data.alpaca.markets",
        feed="iex",
        clock=clock,
        calendar=calendar,
        http=transport_http("alpaca", "https://data.alpaca.markets", handler),
    )
    with pytest.raises(ProviderError, match="pagination"):
        provider._paged("/v2/stocks/TEST/bars", {}, "bars")
    assert len(calls) == 2
    provider.close()


def test_polygon_listing_pagination_and_unknown_tradability(clock, calendar):
    requests = []

    def handler(request):
        requests.append(request)
        row = {
            "ticker": "AAA" if len(requests) == 1 else "BBB",
            "market": "stocks",
            "locale": "us",
            "type": "CS",
            "active": True,
            "primary_exchange": "XNYS",
        }
        data = {"results": [row]}
        if len(requests) == 1:
            data["next_url"] = "https://api.polygon.io/v3/reference/tickers?cursor=two"
        return httpx.Response(200, json=data)

    provider = PolygonProvider(
        api_key="test",
        base_url="https://api.polygon.io",
        clock=clock,
        calendar=calendar,
        http=transport_http("polygon", "https://api.polygon.io", handler),
    )
    assets = provider.list_assets()
    assert [a.instrument.symbol for a in assets] == ["AAA", "BBB"]
    assert all(a.tradable is None and a.halted is None for a in assets)
    assert requests[0].url.params["locale"] == "us"
    assert requests[0].url.params["type"] == "CS"
    assert requests[1].url.params["cursor"] == "two"
    provider.close()


@pytest.mark.parametrize("failure", ["cycle", "limit", "foreign"])
def test_polygon_discovery_pagination_never_silently_truncates(
    clock, calendar, monkeypatch, failure
):
    from backend.data.providers import polygon

    monkeypatch.setattr(polygon, "_MAX_PAGES", 2)
    calls = []

    def handler(request):
        calls.append(request)
        next_url = {
            "cycle": "https://api.polygon.io/v3/reference/tickers?cursor=same",
            "limit": f"https://api.polygon.io/v3/reference/tickers?cursor={len(calls)}",
            "foreign": "https://unrelated.example/v3/reference/tickers",
        }[failure]
        return httpx.Response(200, json={"results": [], "next_url": next_url})

    provider = PolygonProvider(
        api_key="secret",
        base_url="https://api.polygon.io",
        clock=clock,
        calendar=calendar,
        http=transport_http("polygon", "https://api.polygon.io", handler),
    )
    with pytest.raises(ProviderError, match="pagination"):
        provider.list_assets()
    assert len(calls) <= 2
    provider.close()


def test_registry_assets_client_uses_paper_host_and_market_data_keys(
    clock, calendar, trading_config
):
    from backend.core.config import Settings

    registry = build_registry(
        Settings(
            alpaca_api_key_id="data-key",
            alpaca_api_secret_key="data-secret",
            alpaca_paper_api_key_id="paper-key",
            alpaca_paper_api_secret_key="paper-secret",
        ),
        trading_config,
        clock,
        calendar,
    )
    provider = registry.providers["alpaca"]
    client = provider.assets_http._client
    assert client.base_url.host == "paper-api.alpaca.markets"
    assert client.headers["APCA-API-KEY-ID"] == "data-key"
    assert client.headers["APCA-API-SECRET-KEY"] == "data-secret"
    registry.close()


@pytest.mark.parametrize("fail_symbol", [None, "QQQ"])
def test_refresh_reuses_real_ingestion_and_verifies_completed_session(
    universe, clock, calendar, fail_symbol
):
    from tests.fixtures import FakeProvider, synthetic_daily_bars

    service, _ = universe
    fake = FakeProvider(clock, calendar)
    completed = calendar.last_completed_session(clock.now())
    refs = service.ingestion.config.universe
    for symbol in {
        "AAPL",
        "MSFT",
        "SPY",
        "QQQ",
        "IWM",
        refs.benchmark,
        *refs.market_indexes,
        *refs.sector_etfs,
    }:
        fake.bars[symbol] = synthetic_daily_bars(
            symbol, completed - timedelta(days=10), completed, calendar
        )
    if fail_symbol:
        fake.errors[fail_symbol] = ProviderUnavailableError("fake", "unavailable")
    fake.list_assets = Mock(return_value=[asset("AAPL"), asset("MSFT")])
    service.registry.providers["fake"] = fake
    result = service.prepare(clock.now(), scanner_config(refresh_market_data=True))
    assert result["complete"] is (fail_symbol is None)
    assert result["ingestion"]["rows_inserted"] > 0
    assert result["ingestion"]["symbols_failed"] == ([fail_symbol] if fail_symbol else [])
