"""Broker adapters: Alpaca against mocked HTTP, and the simulated broker."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from backend.brokerages.alpaca import AlpacaBroker, order_body, parse_order, parse_ts
from backend.brokerages.base import OrderRequest, round_price, round_stop
from backend.brokerages.http import BrokerHTTPClient
from backend.brokerages.simulated import SimulatedBroker
from backend.core.calendar import get_calendar
from backend.core.clock import FixedClock
from backend.core.config import load_settings
from backend.core.enums import BrokerName, OrderIntent, OrderSide, OrderStatus, TradingMode
from backend.core.errors import (
    BrokerAuthError,
    BrokerError,
    BrokerRejectedError,
    BrokerUnavailableError,
    ConfigurationError,
    LiveTradingNotAuthorizedError,
    OrderStateUnknownError,
    RiskControlStateError,
)
from backend.execution.paper_connection import validate_paper_account

PAPER = "https://paper-api.alpaca.markets"
KEY, SECRET = "PKTESTKEY123", "SECRETVALUE9876543210"
NOW = datetime(2024, 7, 10, 15, 0, tzinfo=UTC)


class FakeTime:
    def __init__(self):
        self.t = 0.0
        self.sleeps: list[float] = []

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def alpaca(ft: FakeTime | None = None, **kw) -> AlpacaBroker:
    ft = ft or FakeTime()
    http = BrokerHTTPClient(
        "alpaca",
        PAPER,
        headers={"APCA-API-KEY-ID": KEY, "APCA-API-SECRET-KEY": SECRET},
        rate_per_minute=60_000,
        sleep=ft.sleep,
        monotonic=ft.monotonic,
        jitter=lambda: 1.0,
        **kw,
    )
    return AlpacaBroker(
        key_id=KEY, secret_key=SECRET, paper=True, base_url=PAPER, clock=FixedClock(NOW), http=http
    )


def order_json(
    client_id="ats-1", status="accepted", filled_qty="0", price=None, legs=None, **kw
) -> dict:
    o = {
        "id": kw.pop("id", "b-1"),
        "client_order_id": client_id,
        "created_at": "2024-07-10T15:00:00.123456789Z",
        "updated_at": "2024-07-10T15:00:00.5Z",
        "submitted_at": "2024-07-10T15:00:00.123456789Z",
        "filled_at": None,
        "symbol": "AAPL",
        "qty": "10",
        "filled_qty": filled_qty,
        "filled_avg_price": price,
        "order_class": "bracket",
        "order_type": "market",
        "type": "market",
        "side": "buy",
        "time_in_force": "gtc",
        "limit_price": None,
        "stop_price": None,
        "status": status,
        "legs": legs,
    }
    o.update(kw)
    return o


def request(**kw) -> OrderRequest:
    base = dict(
        client_order_id="ats-1",
        symbol="AAPL",
        side=OrderSide.BUY,
        intent=OrderIntent.OPEN,
        qty=10,
        stop_loss=95.123,
        take_profit=110.456,
        time_in_force="gtc",
    )
    base.update(kw)
    return OrderRequest(**base)


# -- prices and bodies --------------------------------------------------------------------


def test_stops_round_toward_the_entry_so_risk_never_grows():
    assert round_stop(95.123, OrderSide.BUY) == 95.13  # long stop rounds up
    assert round_stop(105.127, OrderSide.SELL) == 105.12  # short stop rounds down
    assert round_stop(95.12, OrderSide.BUY) == 95.12  # already valid: unchanged
    assert round_stop(0.51234, OrderSide.BUY) == 0.5124  # sub-dollar: 4 decimals
    assert round_price(110.456) == 110.46
    assert round_price(0.123456) == 0.1235


def test_order_bodies():
    bracket = order_body(request())
    assert bracket == {
        "symbol": "AAPL",
        "qty": "10",
        "side": "buy",
        "type": "market",
        "time_in_force": "gtc",
        "client_order_id": "ats-1",
        "order_class": "bracket",
        "stop_loss": {"stop_price": "95.1300"},
        "take_profit": {"limit_price": "110.4600"},
    }
    oto = order_body(request(take_profit=None))
    assert oto["order_class"] == "oto" and "take_profit" not in oto
    exit_ = order_body(
        request(side=OrderSide.SELL, intent=OrderIntent.CLOSE, stop_loss=None, take_profit=None)
    )
    assert "order_class" not in exit_ and exit_["side"] == "sell"
    with pytest.raises(ValueError):
        order_body(request(qty=0))
    with pytest.raises(ValueError):
        order_body(request(order_type="limit"))


def test_parse_order_maps_statuses_and_legs():
    o = parse_order(
        order_json(
            status="filled",
            filled_qty="10",
            price="100.5",
            filled_at="2024-07-10T15:00:01Z",
            legs=[
                order_json("leg-1", "held", id="b-2", order_type="limit", limit_price="110.46"),
                order_json("leg-2", "new", id="b-3", order_type="stop", stop_price="95.13"),
            ],
        )
    )
    assert o.status is OrderStatus.FILLED and o.filled_qty == 10 and o.filled_avg_price == 100.5
    assert [leg.status for leg in o.legs] == [OrderStatus.SUBMITTED, OrderStatus.SUBMITTED]
    assert o.legs[1].stop_price == 95.13 and len(o.walk()) == 3
    assert o.submitted_at == datetime(2024, 7, 10, 15, 0, 0, 123456, tzinfo=UTC)
    for raw, expected in [
        ("partially_filled", OrderStatus.PARTIALLY_FILLED),
        ("canceled", OrderStatus.CANCELED),
        ("expired", OrderStatus.EXPIRED),
        ("rejected", OrderStatus.REJECTED),
        ("replaced", OrderStatus.CANCELED),
        ("done_for_day", OrderStatus.SUBMITTED),
        ("pending_cancel", OrderStatus.SUBMITTED),
    ]:
        assert parse_order(order_json(status=raw)).status is expected
    assert parse_ts(None) is None
    assert parse_ts("2024-07-10T11:00:00-04:00") == datetime(2024, 7, 10, 15, tzinfo=UTC)


# -- Alpaca reads --------------------------------------------------------------------------


def _setup_connection_routes(router, **overrides):
    account = {
        "id": "test-paper-account",
        "status": "ACTIVE",
        "currency": "USD",
        "equity": "100000",
        "cash": "100000",
        "buying_power": "100000",
    }
    account.update(overrides)
    router.get(f"{PAPER}/v2/account").mock(return_value=httpx.Response(200, json=account))
    positions = router.get(f"{PAPER}/v2/positions").mock(return_value=httpx.Response(200, json=[]))
    orders = router.get(f"{PAPER}/v2/orders").mock(return_value=httpx.Response(200, json=[]))
    router.get(f"{PAPER}/v2/clock").mock(
        return_value=httpx.Response(
            200,
            json={
                "timestamp": NOW.isoformat(),
                "is_open": True,
                "next_open": (NOW + timedelta(days=1)).isoformat(),
                "next_close": (NOW + timedelta(hours=5)).isoformat(),
            },
        )
    )
    return positions, orders


@respx.mock
def test_setup_validates_only_paper_reads_even_with_an_invalid_configured_url(clock):
    _setup_connection_routes(respx)
    settings = load_settings(_env_file=None).model_copy(
        update={
            "alpaca_paper_trading_url": "https://api.alpaca.markets",
        }
    )
    account = validate_paper_account(settings, clock, KEY, SECRET)
    assert account.account_id == "test-paper-account" and account.equity == 100000
    assert all(
        call.request.method == "GET" and call.request.url.host == "paper-api.alpaca.markets"
        for call in respx.calls
    )
    assert len(respx.calls) == 4


@respx.mock
def test_liquidating_a_paper_account_cancels_orders_before_closing_positions(clock):
    orders = respx.delete(f"{PAPER}/v2/orders").mock(return_value=httpx.Response(207, json=[]))
    positions = respx.delete(f"{PAPER}/v2/positions").mock(
        return_value=httpx.Response(207, json=[])
    )
    alpaca().liquidate_paper_account()
    assert [c.request.method + " " + c.request.url.path for c in respx.calls] == [
        "DELETE /v2/orders",
        "DELETE /v2/positions",
    ]
    assert orders.called and positions.calls[0].request.url.params["cancel_orders"] == "true"


@respx.mock
def test_liquidation_is_refused_for_anything_but_the_paper_endpoint(clock):
    live = AlpacaBroker(
        key_id=KEY,
        secret_key=SECRET,
        paper=False,
        base_url="https://api.alpaca.markets",
        clock=clock,
    )
    with pytest.raises(BrokerError, match="only for paper"):
        live.liquidate_paper_account()
    assert len(respx.calls) == 0


@pytest.mark.parametrize("case", ["blocked", "invalid", "positions", "orders"])
def test_setup_refuses_unusable_or_nonempty_accounts_without_cancelling_anything(clock, case):
    overrides = (
        {"account_blocked": True} if case == "blocked" else {"id": ""} if case == "invalid" else {}
    )
    with respx.mock(assert_all_called=False) as router:
        positions, orders = _setup_connection_routes(router, **overrides)
        if case == "positions":
            positions.mock(
                return_value=httpx.Response(
                    200,
                    json=[
                        {
                            "symbol": "AAPL",
                            "qty": "1",
                            "avg_entry_price": "100",
                            "current_price": "100",
                            "market_value": "100",
                        }
                    ],
                )
            )
        if case == "orders":
            orders.mock(return_value=httpx.Response(200, json=[order_json()]))
        with pytest.raises((BrokerError, RiskControlStateError)):
            validate_paper_account(load_settings(_env_file=None), clock, KEY, SECRET)
        assert all(call.request.method == "GET" for call in router.calls)


@respx.mock
def test_setup_rejects_live_keys_at_paper_endpoint_without_checking_live(clock):
    respx.get(f"{PAPER}/v2/account").mock(return_value=httpx.Response(401))
    with pytest.raises(BrokerAuthError, match="live keys cannot"):
        validate_paper_account(load_settings(_env_file=None), clock, KEY, SECRET)
    assert len(respx.calls) == 1 and respx.calls[0].request.url.host == "paper-api.alpaca.markets"


@respx.mock
def test_setup_refuses_live_mode_before_any_broker_request(clock):
    settings = load_settings(_env_file=None).model_copy(update={"trading_mode": TradingMode.LIVE})
    with pytest.raises(RiskControlStateError, match="paper mode"):
        validate_paper_account(settings, clock, KEY, SECRET)
    assert len(respx.calls) == 0


@respx.mock
def test_account_positions_clock():
    respx.get(f"{PAPER}/v2/account").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "acc-1",
                "account_number": "PA123",
                "status": "ACTIVE",
                "currency": "USD",
                "equity": "100250.5",
                "cash": "50000",
                "buying_power": "200000",
                "long_market_value": "50250.5",
                "short_market_value": "0",
                "pattern_day_trader": False,
                "daytrade_count": 2,
                "trading_blocked": False,
                "account_blocked": False,
                "multiplier": "2",
            },
        )
    )
    respx.get(f"{PAPER}/v2/positions").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "symbol": "AAPL",
                    "qty": "10",
                    "side": "long",
                    "avg_entry_price": "100",
                    "current_price": "101",
                    "market_value": "1010",
                },
                {
                    "symbol": "TSLA",
                    "qty": "-5",
                    "side": "short",
                    "avg_entry_price": "200",
                    "current_price": None,
                    "market_value": None,
                },
            ],
        )
    )
    respx.get(f"{PAPER}/v2/clock").mock(
        return_value=httpx.Response(
            200,
            json={
                "timestamp": "2024-07-10T11:00:00.123-04:00",
                "is_open": True,
                "next_open": "2024-07-11T09:30:00-04:00",
                "next_close": "2024-07-10T16:00:00-04:00",
            },
        )
    )
    b = alpaca()
    a = b.get_account()
    assert (a.account_id, a.equity, a.cash, a.daytrade_count, a.can_trade) == (
        "acc-1",
        100250.5,
        50000.0,
        2,
        True,
    )
    assert a.gross_exposure == 50250.5 and a.valid() and a.extra["multiplier"] == "2"
    pos = {p.symbol: p for p in b.get_positions()}
    assert pos["AAPL"].qty == 10 and pos["TSLA"].qty == -5 and pos["TSLA"].market_price is None
    assert pos["AAPL"].whole_qty == 10
    c = b.get_clock()
    assert c.is_open and c.next_close == datetime(2024, 7, 10, 20, tzinfo=UTC)
    sent = respx.calls.last.request
    assert sent.headers["APCA-API-KEY-ID"] == KEY and sent.headers["APCA-API-SECRET-KEY"] == SECRET


@respx.mock
def test_get_order_by_client_id_and_404():
    route = respx.get(f"{PAPER}/v2/orders:by_client_order_id").mock(
        side_effect=[
            httpx.Response(200, json=order_json()),
            httpx.Response(404, json={"code": 40410000, "message": "order not found"}),
        ]
    )
    b = alpaca()
    assert b.get_order("ats-1").broker_order_id == "b-1"
    assert route.calls[0].request.url.params["client_order_id"] == "ats-1"
    assert b.get_order("ats-2") is None


@respx.mock
def test_list_orders_pages_by_submission_time():
    first = [
        order_json(f"c{i}", id=f"b{i}", submitted_at=f"2024-07-10T15:00:0{i}Z") for i in range(2)
    ]
    second = [order_json("c2", id="b2", submitted_at="2024-07-10T15:00:05Z")]
    route = respx.get(f"{PAPER}/v2/orders").mock(
        side_effect=[httpx.Response(200, json=first), httpx.Response(200, json=second)]
    )
    out = alpaca().list_orders(status="all", after=NOW - timedelta(hours=1), limit=2)
    assert [o.client_order_id for o in out] == ["c0", "c1", "c2"]
    params = route.calls[1].request.url.params
    assert params["after"] == "2024-07-10T15:00:01Z" and params["nested"] == "true"


@respx.mock
def test_reads_retry_and_auth_errors_hide_secrets():
    ft = FakeTime()
    respx.get(f"{PAPER}/v2/account").mock(
        side_effect=[httpx.Response(503), httpx.ConnectError("boom"), httpx.Response(401)]
    )
    with pytest.raises(BrokerAuthError) as err:
        alpaca(ft).get_account()
    assert len(ft.sleeps) == 2
    assert SECRET not in str(err.value) and KEY not in str(err.value)


@respx.mock
def test_cancel_order():
    respx.delete(f"{PAPER}/v2/orders/b-1").mock(return_value=httpx.Response(204))
    respx.delete(f"{PAPER}/v2/orders/b-2").mock(
        return_value=httpx.Response(422, json={"message": "order is not cancelable"})
    )
    b = alpaca()
    b.cancel_order("b-1")
    with pytest.raises(BrokerRejectedError, match="not cancelable"):
        b.cancel_order("b-2")


# -- Alpaca submission ---------------------------------------------------------------------


@respx.mock
def test_submit_sends_a_bracket_once():
    post = respx.post(f"{PAPER}/v2/orders").mock(
        return_value=httpx.Response(200, json=order_json())
    )
    ack = alpaca().submit_order(request())
    assert (ack.broker_order_id, ack.status, ack.existing) == ("b-1", "submitted", False)
    assert post.call_count == 1
    body = json.loads(post.calls.last.request.content)
    assert body["client_order_id"] == "ats-1" and body["order_class"] == "bracket"


@respx.mock
def test_a_repeated_client_order_id_returns_the_existing_order():
    respx.post(f"{PAPER}/v2/orders").mock(
        return_value=httpx.Response(
            422, json={"code": 40010001, "message": "client_order_id must be unique"}
        )
    )
    respx.get(f"{PAPER}/v2/orders:by_client_order_id").mock(
        return_value=httpx.Response(200, json=order_json(status="filled", filled_qty="10"))
    )
    ack = alpaca().submit_order(request())
    assert ack.existing and ack.status == "filled"


@respx.mock
def test_after_a_timeout_the_order_is_looked_up_not_resent():
    post = respx.post(f"{PAPER}/v2/orders").mock(side_effect=httpx.ReadTimeout("slow"))
    lookup = respx.get(f"{PAPER}/v2/orders:by_client_order_id").mock(
        return_value=httpx.Response(200, json=order_json())
    )
    ack = alpaca().submit_order(request())
    assert ack.existing and post.call_count == 1 and lookup.call_count == 1


@respx.mock
def test_after_a_5xx_and_a_negative_lookup_it_sends_again():
    post = respx.post(f"{PAPER}/v2/orders").mock(
        side_effect=[httpx.Response(502), httpx.Response(200, json=order_json())]
    )
    respx.get(f"{PAPER}/v2/orders:by_client_order_id").mock(
        return_value=httpx.Response(404, json={"message": "not found"})
    )
    ack = alpaca().submit_order(request())
    assert not ack.existing and post.call_count == 2
    bodies = {json.loads(c.request.content)["client_order_id"] for c in post.calls}
    assert bodies == {"ats-1"}  # the same id every time


@respx.mock
def test_without_a_definite_answer_the_state_is_unknown():
    post = respx.post(f"{PAPER}/v2/orders").mock(side_effect=httpx.ReadError("reset"))
    respx.get(f"{PAPER}/v2/orders:by_client_order_id").mock(
        return_value=httpx.Response(404, json={"message": "not found"})
    )
    with pytest.raises(OrderStateUnknownError):
        alpaca().submit_order(request())
    assert post.call_count == 3


@respx.mock
def test_a_failed_lookup_after_a_timeout_is_unknown():
    respx.post(f"{PAPER}/v2/orders").mock(side_effect=httpx.ReadTimeout("slow"))
    respx.get(f"{PAPER}/v2/orders:by_client_order_id").mock(side_effect=httpx.ConnectError("x"))
    with pytest.raises(OrderStateUnknownError, match="lookup failed"):
        alpaca().submit_order(request())


@respx.mock
def test_unsent_and_rate_limited_requests_are_retried_without_lookup():
    post = respx.post(f"{PAPER}/v2/orders").mock(
        side_effect=[
            httpx.ConnectError("refused"),
            httpx.Response(429),
            httpx.Response(200, json=order_json()),
        ]
    )
    lookup = respx.get(f"{PAPER}/v2/orders:by_client_order_id")
    ack = alpaca().submit_order(request())
    assert ack.broker_order_id == "b-1" and post.call_count == 3 and lookup.call_count == 0


@respx.mock
def test_refusals_are_final():
    respx.post(f"{PAPER}/v2/orders").mock(
        side_effect=[
            httpx.Response(403, json={"code": 40310000, "message": "insufficient buying power"}),
            httpx.Response(401, json={"message": "unauthorized"}),
            httpx.Response(422, json={"message": "qty must be > 0"}),
        ]
    )
    b = alpaca()
    with pytest.raises(BrokerRejectedError, match="insufficient buying power"):
        b.submit_order(request())
    with pytest.raises(BrokerAuthError):
        b.submit_order(request())
    with pytest.raises(BrokerRejectedError, match="qty"):
        b.submit_order(request())


@respx.mock
def test_breaker_opens_after_repeated_failures():
    ft = FakeTime()
    respx.get(f"{PAPER}/v2/account").mock(return_value=httpx.Response(500))
    b = alpaca(ft)
    for _ in range(5):
        with pytest.raises(BrokerUnavailableError):
            b.get_account()
    with pytest.raises(BrokerUnavailableError, match="circuit open"):
        b.get_account()


# -- settings ------------------------------------------------------------------------------


def test_broker_settings_validation(monkeypatch):
    for name in ("ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigurationError, match="live trading host"):
        load_settings(_env_file=None, alpaca_paper_trading_url="https://api.alpaca.markets/")
    with pytest.raises(ConfigurationError, match="https"):
        load_settings(_env_file=None, alpaca_paper_trading_url="http://paper.example.com")
    assert load_settings(_env_file=None, alpaca_paper_trading_url="http://127.0.0.1:9000")
    with pytest.raises(ConfigurationError, match="paper keys"):
        load_settings(_env_file=None, broker="alpaca")
    s = load_settings(
        _env_file=None, broker="alpaca", alpaca_api_key_id="DATA", alpaca_api_secret_key="DS"
    )
    assert s.broker is BrokerName.ALPACA
    assert s.broker_credentials(live=False) == ("DATA", "DS")  # paper falls back to data keys
    assert s.broker_credentials(live=True) is None  # live never falls back
    s = load_settings(_env_file=None, alpaca_paper_api_key_id="P", alpaca_paper_api_secret_key="PS")
    assert s.broker_credentials(live=False) == ("P", "PS")


def test_live_mode_needs_alpaca_and_separate_live_keys():
    from backend.core.config import LIVE_TRADING_CONFIRMATION_PHRASE as PHRASE

    gate = dict(trading_mode="live", live_trading_enabled=True, live_trading_confirmation=PHRASE)
    with pytest.raises(LiveTradingNotAuthorizedError, match="BROKER=alpaca"):
        load_settings(_env_file=None, **gate, broker="simulated")
    with pytest.raises(LiveTradingNotAuthorizedError, match="ALPACA_LIVE_API_KEY_ID"):
        load_settings(_env_file=None, **gate, broker="alpaca")
    with pytest.raises(LiveTradingNotAuthorizedError, match="differ"):
        load_settings(
            _env_file=None,
            **gate,
            broker="alpaca",
            alpaca_paper_api_key_id="SAME",
            alpaca_paper_api_secret_key="x",
            alpaca_live_api_key_id="SAME",
            alpaca_live_api_secret_key="y",
        )
    s = load_settings(
        _env_file=None,
        **gate,
        broker="alpaca",
        alpaca_live_api_key_id="LIVEKEY",
        alpaca_live_api_secret_key="LIVESECRET",
    )
    assert s.trading_mode is TradingMode.LIVE
    assert s.broker_credentials(live=True) == ("LIVEKEY", "LIVESECRET")
    assert {"LIVEKEY", "LIVESECRET"} <= set(s.secret_values())  # redacted from logs


# -- simulated broker ----------------------------------------------------------------------


class Prices(dict):
    def __call__(self, symbol):
        return self.get(symbol)


def sim(tmp_path=None, **kw) -> tuple[SimulatedBroker, Prices]:
    prices = Prices(AAPL=100.0, MSFT=200.0)
    b = SimulatedBroker(
        clock=FixedClock(NOW),
        calendar=get_calendar(),
        price_of=prices,
        starting_cash=10_000,
        state_path=(tmp_path / "sim.json") if tmp_path else None,
        **kw,
    )
    return b, prices


def test_simulated_bracket_fills_and_legs_protect_the_position():
    b, _ = sim()
    ack = b.submit_order(request(stop_loss=95.0, take_profit=110.0))
    assert ack.status == "filled" and not ack.existing
    order = b.get_order("ats-1")
    assert [leg.order_type for leg in order.legs] == ["limit", "stop"]
    assert all(leg.status is OrderStatus.SUBMITTED for leg in order.legs)
    acct = b.get_account()
    assert acct.cash == 9_000 and acct.equity == 10_000 and acct.long_market_value == 1_000
    # A repeat returns the same order and places nothing.
    again = b.submit_order(request(stop_loss=95.0, take_profit=110.0))
    assert again.existing and again.broker_order_id == ack.broker_order_id and b.submissions == 1
    # The legs hold the shares: a separate sell is refused until they are cancelled.
    exit_req = request(
        client_order_id="ats-2",
        side=OrderSide.SELL,
        intent=OrderIntent.CLOSE,
        stop_loss=None,
        take_profit=None,
    )
    with pytest.raises(BrokerRejectedError, match="insufficient qty"):
        b.submit_order(exit_req)
    for leg in order.legs:
        b.cancel_order(leg.broker_order_id)
    with pytest.raises(BrokerRejectedError, match="not cancelable"):
        b.cancel_order(order.legs[0].broker_order_id)
    assert b.submit_order(exit_req).status == "filled"
    assert b.get_positions() == [] and b.get_account().cash == 10_000


def test_simulated_stop_fills_and_cancels_the_target():
    b, prices = sim(slippage_bps=10)
    b.submit_order(request(stop_loss=95.0, take_profit=110.0))
    assert b.get_positions()[0].avg_entry_price == pytest.approx(100.1)
    prices["AAPL"] = 96.0
    assert b.process() == []
    prices["AAPL"] = 94.0
    filled = b.process()
    order = b.get_order("ats-1")
    stop = next(leg for leg in order.legs if leg.order_type == "stop")
    target = next(leg for leg in order.legs if leg.order_type == "limit")
    assert filled == [stop.broker_order_id]
    assert stop.status is OrderStatus.FILLED and stop.filled_avg_price == 94.0
    assert target.status is OrderStatus.CANCELED
    assert b.get_positions() == []
    assert b.list_orders(status="open") == [] and len(b.list_orders(status="closed")) == 1


def test_simulated_refusals():
    b, prices = sim()
    with pytest.raises(BrokerRejectedError, match="buying power"):
        b.submit_order(request(qty=1000))
    with pytest.raises(BrokerRejectedError, match="no price"):
        b.submit_order(request(symbol="ZZZ"))
    with pytest.raises(BrokerRejectedError, match="insufficient qty"):
        b.submit_order(request(side=OrderSide.SELL, stop_loss=None, take_profit=None))
    with pytest.raises(BrokerRejectedError):
        b.cancel_order("nope")
    assert b.submissions == 0
    with pytest.raises(ValueError):
        SimulatedBroker(
            clock=FixedClock(NOW), calendar=get_calendar(), price_of=prices, starting_cash=0
        )


def test_simulated_state_survives_a_restart(tmp_path):
    b, _ = sim(tmp_path)
    b.submit_order(request(stop_loss=95.0, take_profit=110.0))
    again, _ = sim(tmp_path)
    assert again.account_id == b.account_id and again.submissions == 1
    assert again.get_order("ats-1").filled_qty == 10
    assert again.submit_order(request(stop_loss=95.0, take_profit=110.0)).existing


def test_two_processes_share_one_simulated_account(tmp_path):
    """The API and the worker each build a broker on the same state file: every
    operation reads the file, so neither overwrites the other's orders."""
    api, prices = sim(tmp_path)
    worker, _ = sim(tmp_path)
    worker.price_of = prices
    assert worker.account_id == api.account_id
    api.submit_order(request(stop_loss=95.0, take_profit=110.0))
    assert worker.get_order("ats-1").filled_qty == 10  # seen by the other process
    assert worker.submit_order(request(stop_loss=95.0, take_profit=110.0)).existing
    worker.submit_order(
        request(client_order_id="ats-2", symbol="MSFT", qty=5, stop_loss=190.0, take_profit=None)
    )
    assert {p.symbol for p in api.get_positions()} == {"AAPL", "MSFT"}
    assert api.get_account().cash == pytest.approx(10_000 - 1_000 - 1_000)
    prices["AAPL"] = 94.0
    assert len(api.process()) == 1  # the stop fills in one process...
    stop = next(leg for leg in worker.get_order("ats-1").legs if leg.order_type == "stop")
    assert stop.status is OrderStatus.FILLED  # ...and the other sees it
    assert worker.submissions == api.submissions == 2
    assert (tmp_path / "sim.json.lock").exists()


def test_simulated_fault_after_submit_leaves_the_order_placed():
    class Lost(Exception):
        pass

    def fault(stage, req):
        if stage == "after_submit":
            raise Lost

    b, _ = sim(fault=fault)
    with pytest.raises(Lost):
        b.submit_order(request())
    assert b.get_order("ats-1") is not None and b.submissions == 1


def test_simulated_clock_follows_the_calendar():
    b, _ = sim()
    assert b.get_clock().is_open  # 11:00 New York on a Wednesday
    b.clock = FixedClock(datetime(2024, 7, 13, 15, tzinfo=UTC))  # Saturday
    assert not b.get_clock().is_open
