"""Architecture rules that keep every order behind the risk engine.

These tests read the source (imports and call sites) rather than trusting
convention:

* the risk engine depends on nothing that proposes orders and on no I/O layer;
* strategy code cannot reach a broker, the order gateway or the risk controls,
  directly or through any chain of imports;
* only the execution package imports broker code; only the order gateway calls
  ``submit_order`` and only the execution package cancels orders;
* only the approval module can build an ``ApprovedOrder``, only the risk
  service asks it for one, and the gateway refuses anything that is not a
  valid, unexpired, unused approval;
* no code changes the trading mode or the live-trading settings: paper never
  turns into live on its own;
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


def test_only_the_execution_package_imports_broker_code():
    for module, deps in GRAPH.items():
        if in_package(module, "backend.brokerages", "backend.execution"):
            continue
        bad = {d for d in deps if in_package(d, "backend.brokerages")}
        assert not bad, f"{module} imports {bad}"
    assert "backend.risk.approval" in GRAPH["backend.execution.gateway"]


@pytest.mark.parametrize(
    "module",
    [
        "backend.execution.autopilot",
        "backend.execution.schedule",
        "backend.execution.recovery",
        "backend.execution.worker_health",
        "backend.execution.performance",
        "backend.execution.watchlist",
        "backend.execution.replay_data",
        "backend.settings",
        "backend.database.repositories.paper_runs",
        "backend.api.browser_session",
        "backend.core.recovery_codes",
        "backend.core.credentials",
        "backend.core.setup",
        "backend.core.credential_settings",
        "backend.execution.fencing",
        "backend.execution.event_cursor",
    ],
)
def test_autopilot_controls_cannot_reach_orders_or_modify_risk(module):
    forbidden = (
        "backend.brokerages",
        "backend.execution.gateway",
        "backend.execution.live_gate",
        "backend.risk",
        "backend.database.repositories.risk",
    )
    assert not {d for d in closure(module) if in_package(d, *forbidden)}
    assert not {
        "submit_order",
        "cancel_order",
        "approve",
        "reset_halt",
        "deactivate_kill_switch",
    } & set(calls(module))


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


@pytest.mark.parametrize(
    "module",
    [
        "backend.execution.overview",
        "backend.execution.operator_records",
        "backend.execution.operator_health",
        "backend.execution.operator_metrics",
        "backend.execution.digest",
    ],
)
def test_operator_projections_cannot_trade_or_modify_database_or_risk(module):
    forbidden = (
        "backend.brokerages",
        "backend.execution.gateway",
        "backend.execution.service",
        "backend.execution.live_gate",
        "backend.risk.service",
        "backend.risk.engine",
        "backend.risk.approval",
        "backend.database.repositories.risk",
    )
    assert not {dep for dep in closure(module) if in_package(dep, *forbidden)}
    assert not {
        "submit_order",
        "cancel_order",
        "approve",
        "reset_halt",
        "deactivate_kill_switch",
        "add",
        "add_all",
        "delete",
        "commit",
        "record",
    } & set(calls(module))


@pytest.mark.parametrize(
    "module",
    [
        "backend.notifications.channels",
        "backend.notifications.outbound",
        "backend.notifications.service",
    ],
)
def test_notification_delivery_has_no_trading_or_model_authority(module):
    forbidden = (
        "backend.brokerages",
        "backend.execution",
        "backend.risk",
        "backend.ai",
        "backend.settings",
        "backend.database.repositories.risk",
    )
    assert not {dep for dep in closure(module) if in_package(dep, *forbidden)}
    assert not {
        "submit_order",
        "cancel_order",
        "approve",
        "reset_halt",
        "deactivate_kill_switch",
    } & set(calls(module))


@pytest.mark.parametrize("module", ["backend.api.routers.events", "backend.api.routers.operator"])
def test_operator_routers_do_not_trade_change_settings_or_expose_token_payloads(module):
    assert not {
        "submit_order",
        "cancel_order",
        "approve",
        "reset_halt",
        "deactivate_kill_switch",
        "change",
        "record",
        "create_access_token",
    } & set(calls(module))


def test_replay_composes_only_the_simulator_and_never_submits_or_approves_directly():
    module = "backend.execution.replay"
    assert {
        dependency for dependency in GRAPH[module] if in_package(dependency, "backend.brokerages")
    } == {"backend.brokerages.simulated"}
    assert not {
        "submit_order",
        "cancel_order",
        "approve",
        "reset_halt",
        "deactivate_kill_switch",
        "authorize",
    } & set(calls(module))


def test_paper_runtime_only_composes_services_and_never_sends_or_approves_orders():
    module = "backend.execution.runtime"
    assert not {d for d in GRAPH[module] if in_package(d, "backend.brokerages")}
    assert not {
        "submit_order",
        "cancel_order",
        "approve",
        "reset_halt",
        "deactivate_kill_switch",
        "authorize",
    } & set(calls(module))


def test_paper_connection_validation_has_no_order_or_risk_control_path():
    module = "backend.execution.paper_connection"
    assert not {
        "submit_order",
        "cancel_order",
        "approve",
        "reset_halt",
        "reset_paper_run",
        "deactivate_kill_switch",
        "authorize",
        "rollover",
    } & set(calls(module))
    assert not {
        dependency
        for dependency in closure(module)
        if in_package(dependency, "backend.risk", "backend.execution.live_gate")
    }


def test_model_maintenance_cannot_reach_brokers_or_risk_controls():
    module = "backend.execution.model_maintenance"
    assert not {
        dependency
        for dependency in closure(module)
        if in_package(
            dependency,
            "backend.risk",
            "backend.brokerages",
            "backend.execution.gateway",
            "backend.execution.service",
            "backend.execution.live_gate",
        )
    }
    assert not {
        "submit_order",
        "cancel_order",
        "reset_halt",
        "deactivate_kill_switch",
        "authorize",
    } & set(calls(module))


def test_paper_setup_connection_never_places_cancels_or_approves_orders_or_changes_risk_state():
    module = "backend.execution.setup_connection"
    assert not {
        "submit_order",
        "cancel_order",
        "approve",
        "reset_halt",
        "deactivate_kill_switch",
        "authorize",
        "RiskState",
    } & set(calls(module))
    assert "backend.risk.approval" not in GRAPH[module]
    assert "RiskState" not in {n.id for n in ast.walk(TREES[module]) if isinstance(n, ast.Name)}
    assert {m for m in MODULES if "start_paper_connection" in set(calls(m))} == {module}


@pytest.mark.parametrize("module", ["backend.execution.setup_review", "backend.api.routers.setup"])
def test_setup_review_and_api_never_trade_or_reset_risk_controls(module):
    assert not {d for d in GRAPH[module] if in_package(d, "backend.brokerages")}
    assert not {
        "submit_order",
        "cancel_order",
        "approve",
        "run_cycle",
        "_submit",
        "reset_halt",
        "reset_paper_run",
        "start_paper_connection",
        "liquidate_paper_account",
        "deactivate_kill_switch",
        "authorize",
        "RiskState",
    } & set(calls(module))


def test_account_liquidation_has_one_caller_and_no_risk_or_order_authority():
    """Closing a paper account's positions exists only for the human-approved flatten
    service, which never mints approvals, moves risk state or submits orders itself."""
    module = "backend.execution.paper_flatten"
    assert {m for m in MODULES if "liquidate_paper_account" in set(calls(m))} == {module}
    assert not {
        d
        for d in GRAPH[module]
        if in_package(d, "backend.risk", "backend.execution.gateway", "backend.execution.live_gate")
    }
    assert not {
        "submit_order",
        "cancel_order",
        "approve",
        "reset_halt",
        "deactivate_kill_switch",
        "authorize",
        "rollover",
        "start_paper_connection",
        "RiskState",
    } & set(calls(module))


def test_paper_reset_never_mints_approvals_or_changes_the_live_gate_or_kill_switch():
    module = "backend.execution.paper_reset"
    assert not {
        "submit_order",
        "approve",
        "deactivate_kill_switch",
        "authorize",
        "RiskEngine",
        "RiskState",
        "reset_halt",
    } & set(calls(module))
    assert "backend.risk.approval" not in GRAPH[module]
    assert "RiskState" not in {n.id for n in ast.walk(TREES[module]) if isinstance(n, ast.Name)}
    assert {m for m in MODULES if "reset_paper_run" in set(calls(m))} == {
        module,
        "backend.risk.service",
    }


def test_advisory_sources_cannot_request_settings_or_account_resets():
    for module in MODULES:
        if in_package(
            module, "backend.ai", "backend.scanner", "backend.regime", "backend.strategies"
        ):
            assert not {
                "rollover",
                "reset_paper_run",
                "start_paper_connection",
                "PaperAccountReset",
                "PaperSettings",
                "deactivate_kill_switch",
            } & set(calls(module)), module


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


def test_llm_client_cannot_reach_risk_brokers_execution_or_strategies():
    """The Claude API client (backend.llm) only talks to the model provider. Like
    backend.ai, no chain of imports from it reaches risk code, a broker, the
    execution package (gateway, orders), strategies or the API, and it calls no
    order or risk-control function, so an LLM response can never place an order
    or change a limit, a halt or the kill switch: it becomes a strategy signal
    that passes the risk engine like any other."""
    forbidden = (
        "backend.risk",
        "backend.database.repositories.risk",
        "backend.execution",
        "backend.brokerages",
        "backend.strategies",
        "backend.backtesting",
        "backend.api",
        "backend.container",
        "backend.settings",
    )
    sources = [m for m in MODULES if in_package(m, "backend.llm")]
    assert {"backend.llm.client", "backend.llm.prompt"} <= set(sources)
    for module in sources:
        bad = {d for d in closure(module) if in_package(d, *forbidden)}
        assert not bad, f"{module} can reach {bad}"
        assert not {
            "submit_order",
            "cancel_order",
            "approve",
            "reset_halt",
            "deactivate_kill_switch",
            "activate_kill_switch",
        } & set(calls(module)), module
    # The strategy that uses it is covered by the strategy rules above.
    assert "backend.strategies.claude_trader.service" in MODULES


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


def test_only_the_risk_service_asks_for_approvals():
    """An approval is minted only after the risk engine decided and the decision
    was recorded (RiskService.decide)."""
    importers = set()
    for module, tree in TREES.items():
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module == "backend.risk.approval"
                and "approve" in {a.name for a in node.names}
            ):
                importers.add(module)
    assert importers == {"backend.risk.service"}
    named = {
        m
        for m, tree in TREES.items()
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "approve"
    }
    assert named == {"backend.risk.service"}


def test_orders_are_cancelled_only_by_the_execution_package():
    callers = {m for m in MODULES if "cancel_order" in set(calls(m))}
    assert callers and all(in_package(m, "backend.execution") for m in callers), callers


MODE_ATTRS = {"trading_mode", "live_trading_enabled", "live_trading_confirmation"}
MODE_ENV = {"TRADING_MODE", "LIVE_TRADING_ENABLED", "LIVE_TRADING_CONFIRMATION", "BROKER"}


def mode_changes(tree: ast.AST) -> list[str]:
    found = []
    for node in ast.walk(tree):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        for t in targets:
            if isinstance(t, ast.Attribute) and t.attr in MODE_ATTRS:
                found.append(f"assigns .{t.attr} (line {node.lineno})")
            if (
                isinstance(t, ast.Subscript)
                and isinstance(t.slice, ast.Constant)
                and t.slice.value in MODE_ENV
            ):
                found.append(f"sets {t.slice.value} (line {node.lineno})")
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            consts = {a.value for a in node.args if isinstance(a, ast.Constant)}
            if name in ("setattr", "putenv", "setdefault") and consts & (MODE_ATTRS | MODE_ENV):
                found.append(f"{name} {consts & (MODE_ATTRS | MODE_ENV)} (line {node.lineno})")
            if name == "model_copy":
                for kw in node.keywords:
                    keys = {
                        k.value
                        for k in getattr(kw.value, "keys", [])
                        if isinstance(k, ast.Constant)
                    }
                    if keys & MODE_ATTRS:
                        found.append(f"model_copy {keys & MODE_ATTRS} (line {node.lineno})")
    return found


def test_nothing_changes_the_trading_mode():
    """Paper never becomes live automatically: no backend code assigns the mode,
    the live switches, or sets their (or BROKER's) environment variables. The
    operator changes them and restarts the process."""
    for module, tree in TREES.items():
        assert not mode_changes(tree), f"{module}: {mode_changes(tree)}"
    # the detector itself works
    probe = ast.parse(
        "settings.trading_mode = 'live'\n"
        "os.environ['TRADING_MODE'] = 'live'\n"
        "setattr(s, 'live_trading_enabled', True)\n"
        "s.model_copy(update={'trading_mode': 'live'})\n"
    )
    assert len(mode_changes(probe)) == 4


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


def test_scanner_and_regime_cannot_reach_orders_or_risk_controls():
    """The scanner ranks and the regime engine labels; neither can place an order,
    mint an approval or change a risk control. Their outputs reach trading only as
    inputs (candidates for review; the human-configured regime policy)."""
    forbidden = (
        "backend.execution",
        "backend.brokerages",
        "backend.risk.service",
        "backend.risk.approval",
        "backend.database.repositories.risk",
        "backend.api",
        "backend.container",
    )
    sources = [m for m in MODULES if in_package(m, "backend.scanner", "backend.regime")]
    assert {"backend.scanner.service", "backend.regime.service"} <= set(sources)
    for module in sources:
        bad = {d for d in closure(module) if in_package(d, *forbidden)}
        assert not bad, f"{module} can reach {bad}"
    assert "backend.risk.engine" in GRAPH["backend.scanner.risk"]
