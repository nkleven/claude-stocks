"""Architecture rules that keep every order behind the risk engine.

These tests read the source (imports and call sites) rather than trusting
convention:

* the risk engine depends on nothing that proposes orders and on no I/O layer;
* strategy code cannot reach a broker, the order gateway or the risk controls,
  directly or through any chain of imports;
* only the order gateway imports broker code or calls ``submit_order``;
* only the approval module can build an ``ApprovedOrder``, and the gateway
  refuses anything that is not a valid, unexpired, unused approval;
* the backtester sizes orders through the risk engine, not by itself;
* model and text-analysis code (backend.ai) reaches no risk module at all, so a
  model output cannot change a limit, a halt or the kill switch, and the data
  layer does not depend on it.
"""

from __future__ import annotations

import ast
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from backend.brokerages.base import OrderAck, OrderRequest
from backend.core.clock import FixedClock
from backend.core.config import RiskConfig, TradingConfig
from backend.core.errors import DuplicateOrderError, RiskViolationError
from backend.execution.gateway import OrderGateway
from backend.risk.approval import ApprovedOrder, approve, verify
from tests.unit.test_risk_engine import buy, run

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"


def module_name(path: Path) -> str:
    rel = path.relative_to(ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


MODULES = {module_name(p): p for p in BACKEND.rglob("*.py")}
TREES = {name: ast.parse(path.read_text(), str(path)) for name, path in MODULES.items()}


def resolve(name: str) -> str | None:
    """The backend module an import refers to (``from a.b import c`` may name module a.b.c)."""
    while name and name not in MODULES:
        name = name.rpartition(".")[0]
    return name or None


def imports(module: str) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(TREES[module]):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names = [f"{node.module}.{a.name}" for a in node.names] + [node.module]
        for n in names:
            if n.startswith("backend"):
                target = resolve(n)
                if target and target != module:
                    found.add(target)
    return found


GRAPH = {m: imports(m) for m in MODULES}


def closure(start: str) -> set[str]:
    seen, todo = set(), [start]
    while todo:
        m = todo.pop()
        for dep in GRAPH.get(m, ()):
            if dep not in seen:
                seen.add(dep)
                todo.append(dep)
    return seen


def in_package(module: str, *packages: str) -> bool:
    return any(module == p or module.startswith(p + ".") for p in packages)


def calls(module: str):
    for node in ast.walk(TREES[module]):
        if isinstance(node, ast.Call):
            f = node.func
            yield f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)


# -- import rules ------------------------------------------------------------------------


def test_the_graph_is_real():
    assert len(MODULES) > 60
    assert "backend.risk.engine" in GRAPH["backend.backtesting.engine"]
    assert "backend.core.config" in GRAPH["backend.risk.engine"]


PURE_RISK = ("backend.risk.engine", "backend.risk.models", "backend.risk.approval")
PURE_ALLOWED = (
    "backend.core.config",
    "backend.core.enums",
    "backend.core.errors",
    "backend.core.sizing",
    "backend.risk.models",
    "backend.risk.engine",
    "backend.risk",
)


@pytest.mark.parametrize("module", PURE_RISK)
def test_risk_engine_is_pure(module):
    """No database, data layer, strategies, AI, backtesting, execution or broker code.
    (backend.core.config itself imports only settings and enums.)"""
    assert GRAPH[module] <= set(PURE_ALLOWED), GRAPH[module] - set(PURE_ALLOWED)


def test_no_risk_module_imports_order_sources_or_brokers():
    banned = (
        "backend.strategies",
        "backend.ai",
        "backend.backtesting",
        "backend.execution",
        "backend.brokerages",
        "backend.api",
    )
    for module in MODULES:
        if in_package(module, "backend.risk"):
            bad = {d for d in GRAPH[module] if in_package(d, *banned)}
            assert not bad, f"{module} imports {bad}"


def test_only_the_gateway_imports_broker_code():
    for module, deps in GRAPH.items():
        if in_package(module, "backend.brokerages", "backend.execution"):
            continue
        bad = {d for d in deps if in_package(d, "backend.brokerages")}
        assert not bad, f"{module} imports {bad}"
    assert "backend.risk.approval" in GRAPH["backend.execution.gateway"]


def test_strategy_code_cannot_reach_a_broker_or_the_risk_controls():
    """Transitively: no chain of imports from strategy (or future AI) code reaches
    the gateway, a broker, the approval minting or the risk service."""
    forbidden = (
        "backend.execution",
        "backend.brokerages",
        "backend.risk.approval",
        "backend.risk.service",
        "backend.database.repositories.risk",
    )
    sources = [m for m in MODULES if in_package(m, "backend.strategies", "backend.ai")]
    assert sources
    for module in sources:
        bad = {d for d in closure(module) if in_package(d, *forbidden)}
        assert not bad, f"{module} can reach {bad}"


def test_ai_code_cannot_reach_risk_controls_strategies_or_the_api():
    """Model outputs are inputs to strategies, which pass the risk engine like any
    other signal. No chain of imports from backend.ai reaches risk code (limits,
    halts, the kill switch, approvals), strategies, the backtester or the API."""
    forbidden = (
        "backend.risk",
        "backend.database.repositories.risk",
        "backend.execution",
        "backend.brokerages",
        "backend.strategies",
        "backend.backtesting.engine",
        "backend.api",
        "backend.container",
    )
    sources = [m for m in MODULES if in_package(m, "backend.ai")]
    assert {"backend.ai.service", "backend.ai.training", "backend.ai.text"} <= set(sources)
    for module in sources:
        bad = {d for d in closure(module) if in_package(d, *forbidden)}
        assert not bad, f"{module} can reach {bad}"


def test_the_data_layer_does_not_depend_on_ai_code():
    for module in MODULES:
        if in_package(module, "backend.data", "backend.database", "backend.core"):
            bad = {d for d in closure(module) if in_package(d, "backend.ai")}
            assert not bad, f"{module} can reach {bad}"


def test_the_backtester_cannot_reach_a_broker_either():
    for module in MODULES:
        if in_package(module, "backend.backtesting"):
            bad = {
                d
                for d in closure(module)
                if in_package(d, "backend.execution", "backend.brokerages")
            }
            assert not bad, f"{module} can reach {bad}"


# -- call-site rules ---------------------------------------------------------------------


def test_submit_order_is_called_only_by_the_gateway():
    callers = {m for m in MODULES if "submit_order" in set(calls(m))}
    assert callers == {"backend.execution.gateway"}


def test_only_the_approval_module_builds_or_seals_approvals():
    builders = {m for m in MODULES if {"ApprovedOrder", "_seal"} & set(calls(m))}
    assert builders == {"backend.risk.approval"}
    tests = ROOT / "tests"
    for path in tests.rglob("*.py"):
        tree = ast.parse(path.read_text())
        names = {getattr(n.func, "id", None) for n in ast.walk(tree) if isinstance(n, ast.Call)}
        assert "_seal" not in names, f"{path} calls the sealing function"


def test_the_backtester_sizes_orders_through_the_risk_engine():
    engine = "backend.backtesting.engine"
    assert "backend.risk.engine" in GRAPH[engine]
    called = set(calls(engine))
    assert "evaluate" in called
    for module in MODULES:
        if in_package(module, "backend.backtesting"):
            assert "risk_based_quantity" not in set(calls(module)), module


def test_limits_cannot_be_changed_at_runtime():
    cfg = RiskConfig()
    with pytest.raises(Exception):  # noqa: B017 - pydantic frozen model
        cfg.max_risk_per_trade_pct = 0.02
    assert TradingConfig.model_config.get("frozen") is True


# -- the gateway accepts only valid approvals --------------------------------------------

NOW = datetime(2024, 7, 10, 15, 0, tzinfo=UTC)


class RecordingBroker:
    name = "recording"

    def __init__(self):
        self.requests: list[OrderRequest] = []

    def submit_order(self, request: OrderRequest) -> OrderAck:
        self.requests.append(request)
        return OrderAck(request.client_order_id, f"b{len(self.requests)}", "accepted", NOW)


def gateway():
    broker = RecordingBroker()
    clock = FixedClock(NOW)
    return OrderGateway(broker, clock), broker, clock


def approved_decision():
    d = run(buy(stop=99.0))
    assert d.approved
    return d


def test_gateway_submits_a_valid_approval_once():
    gw, broker, _ = gateway()
    approval = approve(approved_decision(), now=NOW, ttl_seconds=60, decision_id=7)
    ack = gw.submit(approval)
    assert ack.status == "accepted" and len(broker.requests) == 1
    req = broker.requests[0]
    assert (req.symbol, req.qty, req.stop_loss, req.client_order_id) == (
        "AAA",
        approval.qty,
        99.0,
        "k1",
    )
    with pytest.raises(DuplicateOrderError):
        gw.submit(approval)
    assert len(broker.requests) == 1


def test_rejected_decisions_cannot_be_approved():
    rejected = run(buy(stop=None))
    assert not rejected.approved
    with pytest.raises(RiskViolationError, match="did not approve"):
        approve(rejected, now=NOW, ttl_seconds=60)


@pytest.mark.parametrize(
    "tamper",
    [
        {"qty": 10_000},
        {"symbol": "BBB"},
        {"stop": None},
        {"expires_at": NOW + timedelta(days=1)},
        {"seal": "0" * 64},
        {"seal": ""},
    ],
)
def test_gateway_refuses_altered_approvals(tamper):
    gw, broker, _ = gateway()
    approval = approve(approved_decision(), now=NOW, ttl_seconds=60)
    with pytest.raises(RiskViolationError):
        gw.submit(replace(approval, **tamper))
    assert broker.requests == []


def test_gateway_refuses_hand_built_and_foreign_objects():
    gw, broker, _ = gateway()
    forged = ApprovedOrder(
        "AAA",
        buy().side,
        buy().intent,
        10,
        99.0,
        None,
        "x",
        None,
        "sha",
        NOW,
        NOW + timedelta(seconds=60),
    )
    for thing in (forged, {"symbol": "AAA", "qty": 10}, buy()):
        with pytest.raises(RiskViolationError):
            gw.submit(thing)
    assert broker.requests == []


def test_gateway_refuses_expired_and_future_approvals():
    gw, broker, clock = gateway()
    approval = approve(approved_decision(), now=NOW, ttl_seconds=60)
    clock.advance(timedelta(seconds=61))
    with pytest.raises(RiskViolationError, match="expired"):
        gw.submit(approval)
    future = approve(approved_decision(), now=NOW + timedelta(minutes=5), ttl_seconds=600)
    with pytest.raises(RiskViolationError, match="future"):
        verify(future, NOW)
    assert broker.requests == []
