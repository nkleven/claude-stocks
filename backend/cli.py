"""Operator CLI: ``trading --help``."""

from __future__ import annotations

import json
import sys
from datetime import UTC, date, datetime
from typing import Annotated

import typer

from backend.core.config import (
    LIVE_TRADING_CONFIRMATION_PHRASE,
    get_settings,
    load_trading_config,
)
from backend.core.enums import Adjustment, Role, Timeframe
from backend.core.errors import ConfigurationError, TradingSystemError

app = typer.Typer(help="AI trading system operator CLI.", no_args_is_help=True)
ingest = typer.Typer(help="Ingest market data from the configured providers.", no_args_is_help=True)
app.add_typer(ingest, name="ingest")
signals_app = typer.Typer(
    help="Generate and inspect strategy signals (proposals only; nothing is traded).",
    no_args_is_help=True,
)
app.add_typer(signals_app, name="signals")
backtest_app = typer.Typer(
    help="Backtest strategies on stored bars (simulation only; nothing is traded).",
    no_args_is_help=True,
)
app.add_typer(backtest_app, name="backtest")
risk_app = typer.Typer(
    help="Risk controls: status, kill switch, halt reset, dry-run evaluations.",
    no_args_is_help=True,
)
app.add_typer(risk_app, name="risk")
kill_switch_app = typer.Typer(
    help="Block (on) or allow again (off) every order.", no_args_is_help=True
)
risk_app.add_typer(kill_switch_app, name="kill-switch")
ai_app = typer.Typer(
    help="Prediction models, sentiment, events and filings (research outputs; "
    "nothing here places or sizes an order).",
    no_args_is_help=True,
)
app.add_typer(ai_app, name="ai")
sentiment_app = typer.Typer(help="News sentiment scores.", no_args_is_help=True)
ai_app.add_typer(sentiment_app, name="sentiment")
events_app = typer.Typer(help="Rule-based corporate event detection.", no_args_is_help=True)
ai_app.add_typer(events_app, name="events")
filings_app = typer.Typer(help="SEC EDGAR filings and their sentiment.", no_args_is_help=True)
ai_app.add_typer(filings_app, name="filings")
worker_app = typer.Typer(
    help="The scheduled worker: trading cycles, reconciliation, ingestion, daily report.",
    no_args_is_help=True,
)
app.add_typer(worker_app, name="worker")
trade_app = typer.Typer(
    help="Paper trading through the configured broker: cycles, reconciliation, records.",
    no_args_is_help=True,
)
app.add_typer(trade_app, name="trade")
live_app = typer.Typer(
    help="The live-trading gate: status, administrator authorization, revocation.",
    no_args_is_help=True,
)
app.add_typer(live_app, name="live")
notify_app = typer.Typer(
    help="Notifications: delivery status, stored events, a test message.",
    no_args_is_help=True,
)
app.add_typer(notify_app, name="notify")

RESUME_PHRASE = "RESUME TRADING"


@app.command("replay")
def replay_worker(
    start: Annotated[str, typer.Option(help="First historical date (YYYY-MM-DD)")],
    end: Annotated[str, typer.Option(help="Last historical date (YYYY-MM-DD)")],
    output: Annotated[
        str | None, typer.Option(help="New directory for isolated replay records")
    ] = None,
) -> None:
    """Replay the real paper worker over stored sessions; never contact a broker."""
    import uuid
    from pathlib import Path

    from sqlalchemy.exc import SQLAlchemyError

    from backend.core.clock import SystemClock
    from backend.core.enums import TradingMode
    from backend.database.session import Database
    from backend.execution.replay import WorkerReplay
    from backend.settings import PaperSettings

    settings = get_settings()
    if settings.trading_mode is not TradingMode.PAPER:
        typer.secho(
            "Worker replay is paper-only; live mode is refused.", fg=typer.colors.RED, err=True
        )
        raise typer.Exit(2)
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError as exc:
        raise typer.BadParameter("Dates must use YYYY-MM-DD.") from exc
    destination = Path(output) if output else Path("data/replays") / uuid.uuid4().hex
    source = Database(settings.database_url)
    try:
        base = load_trading_config(settings.trading_config_path)
        effective = PaperSettings(source, base, SystemClock(), "paper").effective()
        with WorkerReplay(
            source,
            effective,
            settings,
            first,
            last,
            destination,
            source_config_sha256=base.sha256,
        ) as replay:
            result = replay.run()
    except (TradingSystemError, FileExistsError) as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None
    except SQLAlchemyError as exc:
        typer.secho(
            f"Replay database operation failed ({type(exc).__name__}); "
            "check the source connection/schema and the replay directory.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2) from None
    finally:
        source.dispose()
    _echo({"output": str(destination.resolve()), **result})
    if result["status"] != "passed":
        raise typer.Exit(1)


def _container():
    from backend.container import AppContainer

    try:
        return AppContainer.build(get_settings())
    except ConfigurationError as exc:
        typer.secho(f"configuration error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None


def _parse_dt(value: str | None) -> datetime | None:
    if value is None:
        return None
    if len(value) == 10:
        from backend.core.calendar import get_calendar

        return get_calendar().daily_bar_timestamp(date.fromisoformat(value))
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise typer.BadParameter("timestamps need a UTC offset, e.g. 2024-01-02T14:30:00Z")
    return dt.astimezone(UTC)


def _symbols(container, symbols: str | None, universe_only: bool = False) -> list[str]:
    if symbols:
        return [s.strip() for s in symbols.split(",") if s.strip()]
    u = container.trading.config.universe
    return list(u.symbols) if universe_only else u.all_symbols()


def _print_result(result) -> None:
    typer.echo(
        json.dumps(
            {"run_id": result.run_id, **result.summary(), "issues": result.issues[:20]},
            indent=2,
            default=str,
        )
    )
    if result.status.value == "failed":
        raise typer.Exit(1)


@app.command("init-db")
def init_db() -> None:
    """Apply database migrations (idempotent). On a database with no users, also
    create the bootstrap administrator (docs/SETUP.md), who must change the default
    password at first login."""
    from backend.core.clock import SystemClock
    from backend.core.security import DEFAULT_ADMIN_USERNAME
    from backend.database.bootstrap import ensure_default_admin
    from backend.database.session import Database, run_migrations

    settings = get_settings()
    run_migrations(settings.database_url)
    typer.echo("database migrated to head")
    db = Database(settings.database_url)
    try:
        if ensure_default_admin(db, SystemClock()):
            typer.echo(
                f"created administrator '{DEFAULT_ADMIN_USERNAME}' with the default password "
                "from docs/SETUP.md; it must be changed at first login"
            )
    finally:
        db.dispose()


@app.command("grant-app-role")
def grant_app_role() -> None:
    """Create or update the least-privilege PostgreSQL role the API and worker use.

    Run as the schema owner after `init-db`. Needs APP_DATABASE_PASSWORD; the role
    name is APP_DATABASE_ROLE (default trading_app). The role can read and write
    rows but not change the schema, and row-level security applies to it.
    """
    from backend.database.roles import RoleSetupError, ensure_app_role
    from backend.database.session import Database

    settings = get_settings()
    if settings.app_database_password is None:
        typer.secho("APP_DATABASE_PASSWORD is not set", fg=typer.colors.RED, err=True)
        raise typer.Exit(2)
    db = Database(settings.database_url)
    try:
        result = ensure_app_role(
            db.engine, settings.app_database_role, settings.app_database_password.get_secret_value()
        )
    except RoleSetupError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None
    finally:
        db.dispose()
    action = "created" if result["created"] else "updated"
    typer.echo(f"application role {result['role']} {action} (no superuser, no BYPASSRLS)")


@app.command("create-user")
def create_user(
    username: str,
    role: Annotated[Role, typer.Option(help="viewer, trader or admin")] = Role.VIEWER,
    email: str | None = None,
) -> None:
    """Create a user. The password is prompted for and never echoed."""
    from backend.core.security import hash_password, validate_password_strength
    from backend.database.repositories.system import AuditRepository, UserRepository

    password = typer.prompt("Password", hide_input=True, confirmation_prompt=True)
    try:
        validate_password_strength(password)
    except ValueError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None
    with _container() as c:
        with c.db.session() as s:
            users = UserRepository(s)
            if users.get(username):
                typer.secho("user already exists", fg=typer.colors.RED, err=True)
                raise typer.Exit(1)
            users.create(username, hash_password(password), role, c.clock.now(), email)
            AuditRepository(s).record(
                "cli", "user.created", c.clock.now(), "user", username, {"role": role.value}
            )
        typer.echo(f"created {role.value} '{username}'")


@app.command("config-check")
def config_check() -> None:
    """Validate settings and trading config; show mode, live gate and providers."""
    from backend.strategies.registry import build_strategies

    try:
        settings = get_settings()
        loaded = load_trading_config(settings.trading_config_path)
        strategies = build_strategies(loaded.config.strategies)
    except ConfigurationError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None
    risk = loaded.config.risk
    typer.echo(
        json.dumps(
            {
                "environment": settings.environment.value,
                "trading_mode": settings.trading_mode.value,
                "live_trading_enabled": settings.live_trading_enabled,
                "broker": settings.broker.value,
                "live_confirmation_phrase_set": bool(
                    settings.live_trading_confirmation
                    and settings.live_trading_confirmation.get_secret_value()
                    == LIVE_TRADING_CONFIRMATION_PHRASE
                ),
                "trading_config": {"path": loaded.path, "sha256": loaded.sha256},
                "providers_configured": settings.configured_providers(),
                "routing": {k.value: v for k, v in loaded.config.data.routing.items()},
                "universe_size": len(loaded.config.universe.all_symbols()),
                "risk": {
                    "max_risk_per_trade_pct": risk.max_risk_per_trade_pct,
                    "max_daily_loss_pct": risk.max_daily_loss_pct,
                    "max_drawdown_pct": risk.max_drawdown_pct,
                },
                "strategies_enabled": {s.name: s.version for s in strategies},
            },
            indent=2,
        )
    )


@app.command("calendar")
def show_calendar(start: str, end: str) -> None:
    """List trading sessions between two dates (YYYY-MM-DD)."""
    from backend.core.calendar import get_calendar

    cal = get_calendar()
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    for d in cal.sessions(s, e):
        sess = cal.session(d)
        flag = " (early close)" if sess.early_close else ""
        typer.echo(f"{d}  {sess.open:%H:%M}-{sess.close:%H:%M} UTC{flag}")


@app.command("providers")
def providers() -> None:
    """Show configured providers, capabilities and routing (no secrets)."""
    with _container() as c:
        typer.echo(
            json.dumps(
                {"providers": c.registry.status(), "routing": c.registry.routing_table()}, indent=2
            )
        )


@app.command("coverage")
def coverage() -> None:
    """Show stored bar coverage per symbol/timeframe."""
    from backend.database.repositories.market import BarRepository

    with _container() as c:
        with c.db.session() as s:
            for row in BarRepository(s).coverage():
                typer.echo(
                    f"{row['symbol']:<8} {row['timeframe']:<6} {row['adjustment']:<6} "
                    f"{row['bars']:>7} bars  "
                    f"{row['first_ts']:%Y-%m-%d} .. {row['last_ts']:%Y-%m-%d}"
                )


@app.command("gaps")
def gaps(
    symbol: str,
    start: str,
    end: str,
    timeframe: Timeframe = Timeframe.DAY_1,
    adjustment: Adjustment = Adjustment.ALL,
) -> None:
    """Report missing bars for a symbol against the trading calendar."""
    with _container() as c:
        report = c.market_data.gaps(
            symbol, timeframe, adjustment, date.fromisoformat(start), date.fromisoformat(end)
        )
        typer.echo(json.dumps(report, indent=2, default=str))


@ingest.command("bars")
def ingest_bars(
    symbols: Annotated[
        str | None, typer.Option(help="Comma-separated; default: whole universe")
    ] = None,
    timeframe: Timeframe | None = None,
    adjustment: Adjustment | None = None,
    start: Annotated[
        str | None, typer.Option(help="YYYY-MM-DD or ISO timestamp with offset")
    ] = None,
    end: str | None = None,
    provider: str | None = None,
    mode: Annotated[str, typer.Option(help="incremental | full | refresh")] = "incremental",
) -> None:
    if mode not in ("incremental", "full", "refresh"):
        raise typer.BadParameter("mode must be incremental, full or refresh")
    with _container() as c:
        _print_result(
            c.ingestion.ingest_bars(
                _symbols(c, symbols),
                timeframe=timeframe,
                adjustment=adjustment,
                start=_parse_dt(start),
                end=_parse_dt(end),
                provider=provider,
                mode=mode,
                triggered_by="cli",  # type: ignore[arg-type]
            )
        )


@ingest.command("news")
def ingest_news(
    start: str, end: str | None = None, symbols: str | None = None, provider: str | None = None
) -> None:
    with _container() as c:
        start_dt = _parse_dt(start)
        assert start_dt is not None
        _print_result(
            c.ingestion.ingest_news(
                _symbols(c, symbols, True),
                start=start_dt,
                end=_parse_dt(end),
                provider=provider,
                triggered_by="cli",
            )
        )


@ingest.command("earnings")
def ingest_earnings(
    start: str, end: str, symbols: str | None = None, provider: str | None = None
) -> None:
    with _container() as c:
        _print_result(
            c.ingestion.ingest_earnings(
                _symbols(c, symbols, True),
                start=date.fromisoformat(start),
                end=date.fromisoformat(end),
                provider=provider,
                triggered_by="cli",
            )
        )


@ingest.command("financials")
def ingest_financials(symbols: str | None = None, provider: str | None = None) -> None:
    with _container() as c:
        _print_result(
            c.ingestion.ingest_financials(
                _symbols(c, symbols, True), provider=provider, triggered_by="cli"
            )
        )


@ingest.command("economic")
def ingest_economic(series: str | None = None, provider: str | None = None) -> None:
    with _container() as c:
        ids = (
            [s.strip() for s in series.split(",")]
            if series
            else c.trading.config.data.economic_series
        )
        _print_result(c.ingestion.ingest_economic(ids, provider=provider, triggered_by="cli"))


@ingest.command("instruments")
def ingest_instruments(symbols: str | None = None, provider: str | None = None) -> None:
    with _container() as c:
        _print_result(
            c.ingestion.ingest_instruments(
                _symbols(c, symbols), provider=provider, triggered_by="cli"
            )
        )


@ingest.command("filings")
def ingest_filings(
    symbols: str | None = None,
    forms: Annotated[str | None, typer.Option(help="Comma-separated, e.g. 8-K,10-Q")] = None,
) -> None:
    """Filing metadata from SEC EDGAR (needs SEC_EDGAR_USER_AGENT)."""
    with _container() as c:
        _print_result(
            c.ingestion.ingest_filings(
                _symbols(c, symbols, True),
                forms=[f.strip() for f in forms.split(",") if f.strip()] if forms else None,
                triggered_by="cli",
            )
        )


@app.command("strategies")
def list_strategies() -> None:
    """Configured strategies with versions, parameters and parameter hashes."""
    with _container() as c:
        typer.echo(json.dumps(c.signals.strategy_catalog(), indent=2))


@app.command("indicators")
def indicators(
    symbol: str,
    as_of: Annotated[
        str | None, typer.Option(help="Decision time (ISO with offset); default now")
    ] = None,
) -> None:
    """Latest standard indicator values from stored bars available at the decision time."""
    with _container() as c:
        snapshot = c.signals.indicator_snapshot(symbol, _parse_dt(as_of) if as_of else None)
        typer.echo(json.dumps(snapshot, indent=2, default=str))


@signals_app.command("generate")
def signals_generate(
    session: Annotated[
        str | None,
        typer.Option("--date", help="Session date YYYY-MM-DD: decide at that session's close"),
    ] = None,
    as_of: Annotated[
        str | None, typer.Option(help="Exact decision time, ISO 8601 with UTC offset")
    ] = None,
    symbols: Annotated[str | None, typer.Option(help="Comma-separated; default universe")] = None,
    strategies: Annotated[
        str | None, typer.Option(help="Comma-separated; default all enabled")
    ] = None,
) -> None:
    """Run the enabled strategies and store their signals. Places no orders."""
    if as_of is not None and len(as_of) == 10:
        raise typer.BadParameter("use --date for a session date; --as-of needs a time")
    with _container() as c:
        try:
            result = c.signals.generate(
                session_date=date.fromisoformat(session) if session else None,
                as_of=_parse_dt(as_of),
                symbols=_symbols(c, symbols, universe_only=True) if symbols else None,
                strategies=[s.strip() for s in strategies.split(",")] if strategies else None,
                triggered_by="cli",
            )
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from None
        summary = result.summary()
        summary["actionable"] = [
            {
                "symbol": s.symbol,
                "strategy": s.strategy,
                "action": s.action.value,
                "entry": round(s.entry, 4) if s.entry else None,
                "stop": round(s.stop, 4) if s.stop else None,
                "target": round(s.target, 4) if s.target else None,
                "confidence": round(s.confidence, 3),
                "confidence_kind": s.confidence_kind.value,
                "reason": s.reason,
            }
            for s in result.signals
            if s.is_actionable
        ]
        typer.echo(json.dumps(summary, indent=2, default=str))
        if result.status.value == "failed":
            raise typer.Exit(1)


@signals_app.command("list")
def signals_list(
    symbol: str | None = None,
    strategy: str | None = None,
    action: Annotated[str | None, typer.Option(help="buy | sell | hold")] = None,
    actionable_only: bool = False,
    run_id: int | None = None,
    limit: int = 50,
) -> None:
    """Stored signals, newest first."""
    from backend.core.config import normalize_symbol
    from backend.core.enums import SignalAction
    from backend.database.repositories.signals import SignalRepository

    with _container() as c, c.db.session() as s:
        rows = SignalRepository(s).list(
            symbol=normalize_symbol(symbol) if symbol else None,
            strategy=strategy,
            action=SignalAction(action) if action else None,
            actionable_only=actionable_only,
            run_id=run_id,
            limit=limit,
        )
        out = [
            {
                "id": r.id,
                "symbol": r.instrument.symbol,
                "strategy": f"{r.strategy}@{r.strategy_version}",
                "as_of": r.as_of.isoformat(),
                "action": r.action,
                "entry": r.entry_price,
                "stop": r.stop_price,
                "target": r.target_price,
                "confidence": r.confidence,
                "reason": r.reason,
            }
            for r in rows
        ]
    typer.echo(json.dumps(out, indent=2, default=str))


@signals_app.command("runs")
def signals_runs(limit: int = 20) -> None:
    """Recent signal-generation runs."""
    from backend.database.repositories.signals import StrategyRunRepository

    with _container() as c, c.db.session() as s:
        out = [
            {
                "id": r.id,
                "as_of": r.as_of.isoformat(),
                "status": r.status,
                "signals": r.signals_total,
                "actionable": r.actionable,
                "inserted": r.signals_inserted,
                "errors": len(r.errors),
                "triggered_by": r.triggered_by,
            }
            for r in StrategyRunRepository(s).list(limit=limit)
        ]
    typer.echo(json.dumps(out, indent=2))


# -- backtests ---------------------------------------------------------------------


def _parse_value(text: str):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _parse_params(items: list[str] | None) -> dict:
    out = {}
    for item in items or []:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise typer.BadParameter(f"expected key=value, got {item!r}")
        out[key.strip()] = _parse_value(value.strip())
    return out


def _parse_grid(items: list[str] | None) -> dict:
    out = {}
    for item in items or []:
        key, sep, values = item.partition("=")
        if not sep or not key.strip() or not values.strip():
            raise typer.BadParameter(f"expected key=v1,v2,..., got {item!r}")
        out[key.strip()] = [_parse_value(v.strip()) for v in values.split(",") if v.strip()]
    return out


def _backtest_view(row, trade_count: int, *, trades=None, equity=False) -> dict:
    """Figures always travel with their data range, provenance, costs and assumptions."""
    from backend.api.schemas import BacktestSummaryOut, BacktestTradeOut

    view = BacktestSummaryOut.from_record(row).model_dump(mode="json")
    view["benchmarks"] = row.benchmarks
    view["windows"] = [
        {k: w[k] for k in ("index", "test_start", "test_end", "selected") if k in w}
        | {"test_metrics": w.get("test_metrics")}
        for w in row.windows or []
    ] or None
    view["signal_stats"] = row.signal_stats
    view["order_stats"] = row.order_stats
    view["trade_count"] = trade_count
    if trades is not None:
        view["trades"] = [
            BacktestTradeOut.model_validate(t).model_dump(mode="json") for t in trades
        ]
    if equity:
        view["equity_curve"] = row.equity_curve
    return view


def _echo_backtests(views: list[dict]) -> None:
    typer.echo(json.dumps(views if len(views) != 1 else views[0], indent=2, default=str))
    from backend.backtesting.report import SYNTHETIC_WARNING

    if any(v.get("synthetic_data") for v in views):
        typer.secho(SYNTHETIC_WARNING, fg=typer.colors.YELLOW, err=True)


def _execute_plan(c, plan) -> None:
    from backend.database.repositories.backtests import BacktestRepository
    from backend.database.repositories.system import AuditRepository

    with c.db.session() as s:
        AuditRepository(s).record(
            "cli", "backtest.requested", c.clock.now(), details=plan.describe()
        )
    try:
        result = c.backtests.execute(plan, "cli")
    except ValueError as exc:
        typer.secho(f"backtest failed: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from None
    ids = [b["id"] for b in result.backtests if "id" in b]
    with c.db.session() as s:
        repo = BacktestRepository(s)
        views = [_backtest_view(repo.get(i), repo.count_trades(i)) for i in ids]
    failed = [b for b in result.backtests if b.get("status") == "failed"]
    if result.group_id:
        typer.secho(f"comparison group {result.group_id}", err=True)
    _echo_backtests(views)
    for b in failed:
        typer.secho(f"{b['strategy']} failed: {b['error']}", fg=typer.colors.RED, err=True)
    if failed:
        raise typer.Exit(1)


Start = Annotated[str, typer.Option(help="First session YYYY-MM-DD")]
End = Annotated[str, typer.Option(help="Last completed session YYYY-MM-DD")]
SymbolsOpt = Annotated[str | None, typer.Option(help="Comma-separated; default universe")]
ParamOpt = Annotated[
    list[str] | None,
    typer.Option("--param", help="Parameter override key=value (repeatable); research only"),
]
CapitalOpt = Annotated[float | None, typer.Option("--capital", help="Initial capital")]


def _date(value: str, name: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise typer.BadParameter(f"{name} must be YYYY-MM-DD") from None


@backtest_app.command("run")
def backtest_run(
    strategy: str,
    start: Start,
    end: End,
    symbols: SymbolsOpt = None,
    param: ParamOpt = None,
    capital: CapitalOpt = None,
) -> None:
    """Backtest one strategy on stored daily bars and store the result."""
    with _container() as c:
        try:
            plan = c.backtests.plan_backtest(
                strategy=strategy,
                start=_date(start, "start"),
                end=_date(end, "end"),
                symbols=_symbols(c, symbols, universe_only=True) if symbols else None,
                params=_parse_params(param),
                initial_capital=capital,
            )
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from None
        _execute_plan(c, plan)


@backtest_app.command("walk-forward")
def backtest_walk_forward(
    strategy: str,
    start: Start,
    end: End,
    symbols: SymbolsOpt = None,
    param: ParamOpt = None,
    grid: Annotated[
        list[str] | None,
        typer.Option(help="Values to try, key=v1,v2,... (repeatable); research only"),
    ] = None,
    train: Annotated[int | None, typer.Option(help="Training sessions per window")] = None,
    test: Annotated[int | None, typer.Option(help="Test sessions per window")] = None,
    capital: CapitalOpt = None,
) -> None:
    """Walk-forward evaluation with out-of-sample rejection rules."""
    with _container() as c:
        try:
            plan = c.backtests.plan_walk_forward(
                strategy=strategy,
                start=_date(start, "start"),
                end=_date(end, "end"),
                symbols=_symbols(c, symbols, universe_only=True) if symbols else None,
                params=_parse_params(param),
                param_grid=_parse_grid(grid),
                train_sessions=train,
                test_sessions=test,
                initial_capital=capital,
            )
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from None
        _execute_plan(c, plan)


@backtest_app.command("compare")
def backtest_compare(
    start: Start,
    end: End,
    strategies: Annotated[
        str | None, typer.Option(help="Comma-separated; default all enabled")
    ] = None,
    symbols: SymbolsOpt = None,
    capital: CapitalOpt = None,
) -> None:
    """Backtest several strategies on the same data, costs and capital."""
    with _container() as c:
        try:
            plan = c.backtests.plan_compare(
                start=_date(start, "start"),
                end=_date(end, "end"),
                strategies=[s.strip() for s in strategies.split(",")] if strategies else None,
                symbols=_symbols(c, symbols, universe_only=True) if symbols else None,
                initial_capital=capital,
            )
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from None
        _execute_plan(c, plan)


@backtest_app.command("list")
def backtest_list(
    strategy: str | None = None,
    kind: Annotated[str | None, typer.Option(help="single | walk_forward")] = None,
    group: str | None = None,
    status: Annotated[str | None, typer.Option(help="running | succeeded | failed")] = None,
    limit: int = 20,
) -> None:
    """Stored backtests, newest first (no figures: use `backtest show ID`)."""
    from backend.database.repositories.backtests import BacktestRepository

    with _container() as c, c.db.session() as s:
        rows = BacktestRepository(s).list(
            strategy=strategy, kind=kind, group_id=group, status=status, limit=limit
        )
        out = [
            {
                "id": r.id,
                "kind": r.kind,
                "status": r.status,
                "strategy": f"{r.strategy}@{r.strategy_version}:{r.params_hash[:12]}",
                "range": f"{r.start_date} .. {r.end_date}",
                "symbols": len(r.symbols),
                "synthetic_data": (r.data or {}).get("synthetic_data"),
                "verdict": r.verdict,
                "group_id": r.group_id,
                "triggered_by": r.triggered_by,
                "started_at": r.started_at.isoformat(),
            }
            for r in rows
        ]
    typer.echo(json.dumps(out, indent=2))


@backtest_app.command("show")
def backtest_show(
    backtest_id: int,
    trades: Annotated[int, typer.Option(help="Also print up to N trades")] = 0,
    equity: Annotated[bool, typer.Option(help="Also print the equity curve")] = False,
) -> None:
    """One backtest with its data range, provenance, costs, assumptions and metrics."""
    from backend.database.repositories.backtests import BacktestRepository

    with _container() as c, c.db.session() as s:
        repo = BacktestRepository(s)
        row = repo.get(backtest_id)
        if row is None:
            typer.secho("backtest not found", fg=typer.colors.RED, err=True)
            raise typer.Exit(1)
        view = _backtest_view(
            row,
            repo.count_trades(backtest_id),
            trades=repo.trades(backtest_id, limit=trades) if trades > 0 else None,
            equity=equity,
        )
    _echo_backtests([view])


# -- risk controls ---------------------------------------------------------------------

ReasonOpt = Annotated[str, typer.Option(help="Why (stored in the audit log)")]


def _confirm_resume(action: str) -> None:
    """Re-enabling trading needs the operator to type the phrase; there is no bypass flag."""
    typer.secho(f"{action} allows trading again.", fg=typer.colors.YELLOW, err=True)
    typed = typer.prompt(
        f"Type {RESUME_PHRASE!r} to confirm", default="", show_default=False, err=True
    )
    if typed.strip() != RESUME_PHRASE:
        typer.secho("not confirmed; nothing changed", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


def _risk_call(fn, *args, **kwargs):
    from backend.core.errors import DuplicateOrderError, RiskControlStateError

    try:
        return fn(*args, **kwargs)
    except (RiskControlStateError, DuplicateOrderError, ValueError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from None


@risk_app.command("status")
def risk_status() -> None:
    """The kill switch, any halt, the limits in force and the latest account equity."""
    with _container() as c:
        typer.echo(json.dumps(c.risk.status(), indent=2, default=str))


@kill_switch_app.command("on")
def kill_switch_on(reason: ReasonOpt) -> None:
    """Block every order, exits included, until it is turned off."""
    with _container() as c:
        out = _risk_call(c.risk.activate_kill_switch, "cli", reason)
    typer.secho(
        "kill switch ON: no order will pass the risk engine"
        + ("" if out["changed"] else " (it was already on)"),
        fg=typer.colors.RED,
        err=True,
    )
    typer.echo(json.dumps(out, indent=2, default=str))


@kill_switch_app.command("off")
def kill_switch_off(reason: ReasonOpt) -> None:
    """Turn the kill switch off (administrators only; asks for confirmation)."""
    with _container() as c:
        if not c.risk.controls().kill_switch:
            typer.secho("the kill switch is not active", fg=typer.colors.RED, err=True)
            raise typer.Exit(1)
        _confirm_resume("Turning the kill switch off")
        out = _risk_call(c.risk.deactivate_kill_switch, "cli", reason)
    typer.echo(json.dumps(out, indent=2, default=str))


@risk_app.command("reset-halt")
def risk_reset_halt(reason: ReasonOpt) -> None:
    """Clear an automatic daily-loss or drawdown halt (asks for confirmation).

    The limits do not change; the daily-loss reference and drawdown peak are
    re-based to the latest account equity."""
    with _container() as c:
        st = c.risk.status()
        if not st["halted"]:
            typer.secho("trading is not halted", fg=typer.colors.RED, err=True)
            raise typer.Exit(1)
        typer.echo(json.dumps({k: st[k] for k in ("halt_reason", "halted_at", "halt_details")}))
        _confirm_resume("Resetting the halt")
        out = _risk_call(c.risk.reset_halt, "cli", reason)
    typer.echo(json.dumps(out, indent=2, default=str))


def _holding(value: str):
    from backend.risk.service import HoldingInput

    try:
        symbol, qty, avg = value.split(":")
        return HoldingInput(symbol, int(qty), float(avg))
    except ValueError:
        raise typer.BadParameter(f"holding must be SYMBOL:QTY:AVG_PRICE, got {value!r}") from None


@risk_app.command("evaluate")
def risk_evaluate(
    symbol: str,
    equity: Annotated[float, typer.Option(help="Account equity")],
    cash: Annotated[float, typer.Option(help="Cash")],
    side: Annotated[str, typer.Option(help="buy | sell")] = "buy",
    intent: Annotated[str, typer.Option(help="open | close")] = "open",
    stop: Annotated[float | None, typer.Option(help="Stop-loss price")] = None,
    target: Annotated[float | None, typer.Option(help="Take-profit price")] = None,
    qty: Annotated[int | None, typer.Option(help="Requested shares (default: sized)")] = None,
    price: Annotated[
        float | None, typer.Option(help="Reference price (default: last close)")
    ] = None,
    buying_power: Annotated[float | None, typer.Option(help="Default: cash")] = None,
    start_of_day_equity: Annotated[float | None, typer.Option(help="Default: equity")] = None,
    peak_equity: Annotated[
        float | None, typer.Option(help="Default: larger of equity and start of day")
    ] = None,
    holding: Annotated[
        list[str] | None, typer.Option(help="SYMBOL:QTY:AVG_PRICE (repeatable)")
    ] = None,
    key: Annotated[str | None, typer.Option(help="Idempotency key (default: new)")] = None,
) -> None:
    """Dry run: evaluate an order against a portfolio you describe, stored prices and
    the live controls. The decision is stored with every check; nothing is placed."""
    from backend.core.enums import OrderIntent, OrderSide
    from backend.risk.service import PortfolioInput, ProposalInput

    try:
        proposal = ProposalInput(
            symbol,
            OrderSide(side),
            OrderIntent(intent),
            stop=stop,
            target=target,
            requested_qty=qty,
            reference_price=price,
            idempotency_key=key,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    portfolio = PortfolioInput(
        equity=equity,
        cash=cash,
        buying_power=buying_power,
        start_of_day_equity=start_of_day_equity,
        peak_equity=peak_equity,
        holdings=[_holding(h) for h in holding or []],
    )
    with _container() as c:
        out = _risk_call(c.risk.evaluate, proposal, portfolio, "cli")
    verdict = (
        f"APPROVED {out['approved_qty']} shares (binding: {out['binding_limit']})"
        if out["approved"]
        else f"REJECTED: {', '.join(out['failed']) or out['binding_limit']}"
    )
    typer.secho(f"dry run #{out['id']}: {verdict}", err=True)
    typer.echo(json.dumps(out, indent=2, default=str))


@risk_app.command("decisions")
def risk_decisions(
    symbol: str | None = None,
    mode: Annotated[str | None, typer.Option(help="dry_run | paper | live")] = None,
    approved: Annotated[bool | None, typer.Option("--approved/--rejected")] = None,
    limit: int = 20,
) -> None:
    """Stored risk decisions, newest first (use `risk decision ID` for the checks)."""
    with _container() as c:
        out = _risk_call(
            c.risk.list_decisions, mode=mode, symbol=symbol, approved=approved, limit=limit
        )
    typer.echo(json.dumps(out, indent=2, default=str))


@risk_app.command("decision")
def risk_decision(decision_id: int) -> None:
    """One stored decision with every check and the inputs it saw."""
    with _container() as c:
        out = c.risk.get_decision(decision_id)
    if out is None:
        typer.secho("risk decision not found", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    typer.echo(json.dumps(out, indent=2, default=str))


# -- AI: models, sentiment, events, filings ---------------------------------------------


def _echo(out) -> None:
    typer.echo(json.dumps(out, indent=2, default=str))


def _ai_call(fn, *args, **kwargs):
    from backend.core.errors import ModelArtifactError, ModelRegistryError

    try:
        return fn(*args, **kwargs)
    except (ModelRegistryError, ModelArtifactError, LookupError, ValueError) as exc:
        message = str(exc.args[0]) if isinstance(exc, LookupError) and exc.args else str(exc)
        typer.secho(f"error: {message}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from None


def _confirm_model_change(phrase: str, what: str) -> None:
    """Changing which model strategies may use needs the operator to type a phrase
    naming the action and the model; there is no bypass flag."""
    typer.secho(what, fg=typer.colors.YELLOW, err=True)
    typed = typer.prompt(f"Type {phrase!r} to confirm", default="", show_default=False, err=True)
    if typed.strip() != phrase:
        typer.secho("not confirmed; nothing changed", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


def _model_or_exit(c, model_id: int) -> dict:
    model = c.ai.get_model(model_id)
    if model is None:
        typer.secho("model not found", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    return model


def _warn_synthetic(model: dict) -> None:
    for warning in model.get("warnings", []):
        typer.secho(f"warning: {warning}", fg=typer.colors.YELLOW, err=True)


@ai_app.command("train")
def ai_train(
    target: Annotated[str, typer.Argument(help="direction | volatility | trend | momentum")],
    algorithm: Annotated[str, typer.Argument(help="baseline | logistic | ridge | gbm")],
    start: Start,
    end: End,
    horizon: Annotated[int | None, typer.Option(help="Sessions ahead; default per target")] = None,
    symbols: SymbolsOpt = None,
    param: ParamOpt = None,
    calibration: Annotated[
        str | None, typer.Option(help="auto | isotonic | platt | none (classifiers)")
    ] = None,
    feature_set: Annotated[str | None, typer.Option(help="tech-v1 | tech-sent-v1")] = None,
) -> None:
    """Train with purged walk-forward validation and store a *candidate* model.

    Nothing uses it until an administrator approves and promotes it."""
    with _container() as c:
        plan = _ai_call(
            c.ai.plan,
            target=target,
            algorithm=algorithm,
            start=_date(start, "start"),
            end=_date(end, "end"),
            horizon=horizon,
            symbols=_symbols(c, symbols, universe_only=True) if symbols else None,
            params=_parse_params(param) or None,
            calibration=calibration,
            feature_set=feature_set,
        )
        typer.secho(f"training: {json.dumps(plan.describe())}", err=True)
        result = _ai_call(c.ai.train, plan, "cli")
    _warn_synthetic(result.model)
    _echo(result.summary())


@ai_app.command("models")
def ai_models(
    name: Annotated[str | None, typer.Option(help="Family, e.g. direction-5d")] = None,
    status: Annotated[
        str | None, typer.Option(help="candidate | approved | production | retired")
    ] = None,
    target: str | None = None,
    limit: int = 50,
) -> None:
    """Stored models, newest first."""
    with _container() as c:
        _echo(_ai_call(c.ai.list_models, name=name, status=status, target=target, limit=limit))


@ai_app.command("model")
def ai_model(model_id: int) -> None:
    """One model: specification, data, out-of-sample evaluation, calibration,
    validation checks, history and comparisons."""
    with _container() as c:
        _echo(_model_or_exit(c, model_id))


@ai_app.command("compare")
def ai_compare(model_id: int) -> None:
    """Compare a model with its family's production model (or the baseline when there
    is none) on identical rows and folds. Promotion needs a won comparison."""
    with _container() as c:
        _echo(_ai_call(c.ai.compare, model_id, "cli"))


@ai_app.command("approve")
def ai_approve(model_id: int, reason: ReasonOpt) -> None:
    """Approve a candidate that passed validation (asks for confirmation)."""
    with _container() as c:
        model = _model_or_exit(c, model_id)
        _warn_synthetic(model)
        failed = [ch["name"] for ch in model["validation"]["checks"] if not ch["passed"]]
        if failed:
            typer.secho(
                f"error: model failed validation ({', '.join(failed)}); it cannot be approved",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(1)
        _confirm_model_change(
            f"APPROVE {model_id}",
            f"Approving {model['name']} v{model['version']} lets it be promoted.",
        )
        _echo(_ai_call(c.ai.approve, model_id, "cli", reason))


@ai_app.command("promote")
def ai_promote(model_id: int, reason: ReasonOpt) -> None:
    """Make an approved model its family's production model (asks for confirmation)."""
    with _container() as c:
        model = _model_or_exit(c, model_id)
        _warn_synthetic(model)
        _confirm_model_change(
            f"PROMOTE {model_id}",
            f"Promoting {model['name']} v{model['version']} makes strategies that use "
            f"{model['name']} use it; the current production model is retired.",
        )
        _echo(_ai_call(c.ai.promote, model_id, "cli", reason))


@ai_app.command("retire")
def ai_retire(model_id: int, reason: ReasonOpt) -> None:
    """Retire a model (asks for confirmation). Retiring a production model leaves its
    family without one."""
    with _container() as c:
        model = _model_or_exit(c, model_id)
        _confirm_model_change(
            f"RETIRE {model_id}", f"Retiring {model['name']} v{model['version']}."
        )
        _echo(_ai_call(c.ai.retire, model_id, "cli", reason))


@ai_app.command("rollback")
def ai_rollback(
    name: Annotated[str, typer.Argument(help="Model family, e.g. direction-5d")],
    reason: ReasonOpt,
) -> None:
    """Retire the family's production model and restore the one it replaced
    (asks for confirmation)."""
    with _container() as c:
        _confirm_model_change(
            f"ROLLBACK {name}", f"Rolling back {name} to its previous production model."
        )
        _echo(_ai_call(c.ai.rollback, name, "cli", reason))


@ai_app.command("predict")
def ai_predict(
    symbol: str,
    name: Annotated[str | None, typer.Option(help="Model family, e.g. direction-5d")] = None,
    model_id: Annotated[int | None, typer.Option("--model-id")] = None,
    as_of: Annotated[str | None, typer.Option(help="YYYY-MM-DD or ISO timestamp")] = None,
) -> None:
    """A model's output for SYMBOL from the bars available at --as-of (default now).
    Without --model-id, the family's production model. Not a recommendation."""
    with _container() as c:
        out = _ai_call(c.ai.predict, symbol, name=name, model_id=model_id, as_of=_parse_dt(as_of))
    for warning in out["warnings"]:
        typer.secho(f"warning: {warning}", fg=typer.colors.YELLOW, err=True)
    _echo(out)


@sentiment_app.command("score")
def sentiment_score(limit: int = 5000) -> None:
    """Store local (lexicon) scores for news articles that have none."""
    with _container() as c:
        _echo(c.text.score_articles(limit=limit, actor="cli"))


@sentiment_app.command("show")
def sentiment_show(
    symbol: str,
    as_of: Annotated[str | None, typer.Option(help="YYYY-MM-DD or ISO timestamp")] = None,
    hours: Annotated[int | None, typer.Option(help="Look-back window in hours")] = None,
) -> None:
    """Point-in-time sentiment for SYMBOL: decayed news score, articles, filings, events."""
    with _container() as c:
        _echo(
            _ai_call(c.text.symbol_sentiment, symbol, as_of=_parse_dt(as_of), lookback_hours=hours)
        )


@events_app.command("detect")
def events_detect(
    since: Annotated[str | None, typer.Option(help="Only sources available after this")] = None,
) -> None:
    """Run the event detectors over news, earnings and filings (idempotent)."""
    with _container() as c:
        _echo(c.text.detect_events(since=_parse_dt(since), actor="cli"))


@events_app.command("list")
def events_list(
    symbol: str | None = None,
    event_type: Annotated[str | None, typer.Option("--type")] = None,
    source: Annotated[str | None, typer.Option(help="news | earnings | sec_filing")] = None,
    limit: int = 50,
) -> None:
    with _container() as c:
        _echo(
            _ai_call(
                c.text.list_events, symbol=symbol, event_type=event_type, source=source, limit=limit
            )
        )


@filings_app.command("score")
def filings_score(limit: int = 50) -> None:
    """Download and score unscored filing documents (needs SEC_EDGAR_USER_AGENT)."""
    with _container() as c:
        _echo(c.text.score_filings(limit=limit, actor="cli"))


@filings_app.command("list")
def filings_list(symbol: str | None = None, form: str | None = None, limit: int = 50) -> None:
    with _container() as c:
        _echo(c.text.list_filings(symbol=symbol, form=form, limit=limit))


# -- trading: worker, cycles, records, the live gate --------------------------------------

LIVE_CYCLE_PHRASE = "PLACE LIVE ORDERS"
AUTHORIZE_LIVE_PHRASE = "AUTHORIZE LIVE TRADING"
NO_BROKER = "no broker is configured (BROKER=none): set BROKER=simulated or BROKER=alpaca"


def _trader_or_exit(c):
    if c.trader is None:
        typer.secho(NO_BROKER, fg=typer.colors.RED, err=True)
        raise typer.Exit(2)
    return c.trader


def _typed(phrase: str, what: str) -> None:
    """A phrase the operator must type; there is no bypass flag."""
    typer.secho(what, fg=typer.colors.YELLOW, err=True)
    typed = typer.prompt(f"Type {phrase!r} to confirm", default="", show_default=False, err=True)
    if typed.strip() != phrase:
        typer.secho("not confirmed; nothing changed", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


@worker_app.command("run")
def worker_run(
    once: Annotated[bool, typer.Option("--once", help="Run what is due now, then exit")] = False,
    poll_seconds: Annotated[float, typer.Option(min=1.0, help="Seconds between passes")] = 15.0,
    paper_only: Annotated[
        bool, typer.Option("--paper-only", help="Refuse non-paper mode (default Docker worker)")
    ] = False,
) -> None:
    """Run the schedule. One worker holds the leader lock (Redis); others wait."""
    import signal
    import threading

    from backend.core.cache import MemoryCache
    from backend.core.enums import Environment, TradingMode
    from backend.core.leader import LeaderLock
    from backend.execution.worker import TradingWorker

    if paper_only and get_settings().trading_mode is not TradingMode.PAPER:
        typer.secho("The autopilot worker runs only in paper mode.", fg=typer.colors.RED, err=True)
        raise typer.Exit(2)
    with _container() as c:
        trader = c.trader
        if trader is None and c.settings.trading_mode is not TradingMode.PAPER:
            trader = _trader_or_exit(c)
        if isinstance(c.cache, MemoryCache):
            if c.settings.environment in (Environment.STAGING, Environment.PRODUCTION):
                typer.secho(
                    "REDIS_URL is required for the worker in staging and production (leader lock)",
                    fg=typer.colors.RED,
                    err=True,
                )
                raise typer.Exit(2)
            typer.secho(
                "no REDIS_URL: the leader lock only covers this process; run one worker",
                fg=typer.colors.YELLOW,
                err=True,
            )
        from backend.monitoring import init_error_reporting

        init_error_reporting(c.settings, "worker")
        c.record_startup("worker")
        from backend.execution.runtime import PaperRuntime

        runtime = PaperRuntime(c)
        worker = TradingWorker(
            db=c.db,
            trading_config=c.trading,
            clock=c.clock,
            calendar=c.calendar,
            trading=trader,
            ingestion=c.ingestion,
            reporter=c.reports,
            leader=LeaderLock(c.cache),
            poll_seconds=poll_seconds,
            events=c.notifications,
            regime=c.regime,
            scanner=c.scanner,
            monitor=c.monitor,
            reload_config=runtime.refresh,
            allow_unconfigured_paper=c.settings.trading_mode is TradingMode.PAPER,
            ai=c.ai,
            claude_trader=c.claude_trader,
        )
        if c.settings.trading_mode is TradingMode.PAPER:
            from backend.execution.recovery import PaperDataRecovery

            worker.recovery = PaperDataRecovery(
                c.db,
                c.trading.config,
                c.clock,
                c.calendar,
                c.ingestion,
                c.market_data,
                "paper",
                c.notifications,
            )
        if once:
            try:
                jobs = worker.tick()
            finally:
                worker.leader.release()
            _echo(jobs)
            if any(j.get("status") == "failed" for j in jobs):
                raise typer.Exit(1)
            return
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        health = None
        if c.settings.worker_health_port:
            from backend.execution.worker_health import WorkerHealthServer, WorkerHeartbeat

            worker.heartbeat = WorkerHeartbeat(c.settings.worker_health_max_stall_seconds)
            health = WorkerHealthServer(
                worker.heartbeat,
                c.settings.worker_health_port,
                leader=lambda: worker.leader.held,
            )
            health.start()
        watchdog = None
        if paper_only and worker.heartbeat is not None:
            import os

            from backend.execution.worker_health import WorkerWatchdog

            watchdog = WorkerWatchdog(worker.heartbeat, fatal=os._exit)
            watchdog.start()
        ping = None
        if c.settings.trading_mode is TradingMode.PAPER and c.settings.heartbeat_url:
            from backend.execution.worker_health import ExternalHeartbeat

            ping = ExternalHeartbeat(c.settings.heartbeat_url.get_secret_value())
            worker.external_heartbeat = ping
        try:
            worker.run(stop)
        finally:
            if watchdog is not None:
                watchdog.stop()
            if ping is not None:
                ping.close()
            if health is not None:
                health.stop()


@trade_app.command("status")
def trade_status() -> None:
    """Open orders and trades, the latest cycle and reconciliation (database only)."""
    with _container() as c:
        out = c.records.overview()
        out["broker"] = c.settings.broker.value
        out["broker_paper"] = getattr(c.broker, "paper", None)
        out["trading_allowed"] = c.risk.status()["trading_allowed"]
    _echo(out)


@trade_app.command("account")
def trade_account() -> None:
    """The account and positions as the broker reports them now (read-only)."""
    from backend.execution.reconcile import account_dict, position_dict

    with _container() as c:
        trader = _trader_or_exit(c)
        account = trader.broker.get_account()
        positions = trader.broker.get_positions()
        _echo(
            {
                "broker": trader.broker.name,
                "paper": trader.broker.paper,
                "account": account_dict(account),
                "positions": [position_dict(p) for p in positions],
            }
        )


@trade_app.command("cycle")
def trade_cycle(
    yes: Annotated[bool, typer.Option("--yes", help="Paper mode: skip the prompt")] = False,
) -> None:
    """Run one trading cycle for the current slot (reconcile, signals, risk,
    orders, reconcile). Re-running a slot sends nothing twice. In live mode the
    operator must type a phrase every time; there is no bypass."""
    with _container() as c:
        trader = _trader_or_exit(c)
        if trader.mode == "live":
            _typed(LIVE_CYCLE_PHRASE, "This cycle may place LIVE orders with real money.")
        elif not yes and not typer.confirm(
            f"Run a trading cycle against the {trader.broker.name} paper account?", err=True
        ):
            raise typer.Exit(1)
        result = trader.run_cycle(triggered_by="cli")
    _echo(result.summary())
    if result.status.value == "failed":
        raise typer.Exit(1)


@trade_app.command("reconcile")
def trade_reconcile() -> None:
    """Compare the order journal with the broker now (places no orders)."""
    with _container() as c:
        result = _trader_or_exit(c).reconcile("cli")
    _echo(result.summary())
    if not result.ok:
        raise typer.Exit(1)


@trade_app.command("orders")
def trade_orders(
    symbol: Annotated[str | None, typer.Option(help="Only this symbol")] = None,
    status: Annotated[str | None, typer.Option(help="e.g. filled, unknown, rejected")] = None,
    leg: Annotated[str | None, typer.Option(help="entry | stop_loss | take_profit | exit")] = None,
    limit: Annotated[int, typer.Option(min=1, max=500)] = 20,
) -> None:
    """The order journal, newest first."""
    with _container() as c:
        rows = c.records.orders(symbol=symbol, status=status, leg=leg, limit=limit)
    _echo(rows)


@trade_app.command("trades")
def trade_trades(
    symbol: Annotated[str | None, typer.Option(help="Only this symbol")] = None,
    status: Annotated[str | None, typer.Option(help="open | closed")] = None,
    limit: Annotated[int, typer.Option(min=1, max=500)] = 20,
) -> None:
    """Round trips, newest first (paper fills are simulated by the broker)."""
    with _container() as c:
        rows = c.records.trades(symbol=symbol, status=status, limit=limit)
    _echo(rows)


@trade_app.command("reconciliations")
def trade_reconciliations(
    rec_id: Annotated[int | None, typer.Argument(help="Show one in full")] = None,
    limit: Annotated[int, typer.Option(min=1, max=500)] = 20,
) -> None:
    with _container() as c:
        if rec_id is not None:
            out = c.records.reconciliation(rec_id)
            if out is None:
                typer.secho("reconciliation not found", fg=typer.colors.RED, err=True)
                raise typer.Exit(1)
            _echo(out)
            return
        _echo(c.records.reconciliations(limit=limit))


@trade_app.command("runs")
def trade_runs(
    kind: Annotated[
        str | None, typer.Option(help="trading_cycle | ingestion | daily_report")
    ] = None,
    limit: Annotated[int, typer.Option(min=1, max=500)] = 20,
) -> None:
    """Worker and manual runs, newest first."""
    with _container() as c:
        _echo(c.records.worker_runs(kind=kind, limit=limit))


@trade_app.command("report")
def trade_report(
    day: Annotated[str | None, typer.Option("--date", help="YYYY-MM-DD (default: today)")] = None,
    generate: Annotated[bool, typer.Option(help="Build and store it now")] = False,
) -> None:
    """The daily report for a session, from the stored records."""
    with _container() as c:
        d = _date(day, "--date") if day else c.calendar.local_date(c.clock.now())
        if generate:
            if d > c.calendar.local_date(c.clock.now()):
                typer.secho("that date is in the future", fg=typer.colors.RED, err=True)
                raise typer.Exit(1)
            out = c.reports.generate(d, triggered_by="cli")
        else:
            out = c.reports.get(d)
            if out is None:
                typer.secho(
                    f"no report stored for {d} (use --generate)", fg=typer.colors.RED, err=True
                )
                raise typer.Exit(1)
    _echo(out)


@trade_app.command("period-report")
def trade_period_report(
    period: Annotated[str, typer.Option(help="weekly or monthly")] = "weekly",
    day: Annotated[
        str | None, typer.Option("--date", help="Any date in the period (default: today)")
    ] = None,
    text: Annotated[bool, typer.Option(help="Plain-text summary instead of JSON")] = False,
) -> None:
    """Weekly or monthly report for this account mode, from the stored records."""
    from backend.execution.reports import period_summary_text

    if period not in ("weekly", "monthly"):
        typer.secho("--period must be weekly or monthly", fg=typer.colors.RED, err=True)
        raise typer.Exit(2)
    with _container() as c:
        d = _date(day, "--date") if day else c.calendar.local_date(c.clock.now())
        out = c.period_reports.build(period, d)
    if text:
        typer.echo(period_summary_text(out))
    else:
        _echo(out)


@live_app.command("status")
def live_status() -> None:
    """Every live-trading gate, what still blocks live orders, the paper record."""
    with _container() as c:
        _echo(c.live_gate.status())


@live_app.command("authorize")
def live_authorize(reason: ReasonOpt) -> None:
    """Record an administrator's authorization for the trading config in force
    (asks for a typed confirmation). It switches nothing on: live orders also need
    TRADING_MODE=live and the other live settings, and a restart."""
    from backend.core.errors import LiveTradingGateError

    with _container() as c:
        record = c.live_gate.track_record()
        _echo({"track_record": record, "config_sha256": c.trading.sha256})
        if not record["meets_minimums"]:
            typer.secho(
                "the paper track record does not meet the minimums", fg=typer.colors.RED, err=True
            )
            raise typer.Exit(1)
        _typed(
            AUTHORIZE_LIVE_PHRASE,
            "Live trading uses real money. Paper results do not predict live results.",
        )
        try:
            out = c.live_gate.authorize("cli", reason)
        except (LiveTradingGateError, ValueError) as exc:
            typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(1) from None
    _echo(out)


@live_app.command("revoke")
def live_revoke(reason: ReasonOpt) -> None:
    """Revoke every active live-trading authorization (no confirmation: it only stops)."""
    from backend.core.errors import LiveTradingGateError

    with _container() as c:
        try:
            out = c.live_gate.revoke("cli", reason)
        except (LiveTradingGateError, ValueError) as exc:
            typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(1) from None
    _echo(out)


@notify_app.command("status")
def notify_status() -> None:
    """Channels configured and the routing rules in force."""
    with _container() as c:
        _echo(c.notifications.status())


@notify_app.command("list")
def notify_list(
    kind: Annotated[str | None, typer.Option(help="e.g. stop_loss_hit, risk_breach")] = None,
    status: Annotated[str | None, typer.Option(help="sent|failed|suppressed|skipped")] = None,
    limit: Annotated[int, typer.Option(min=1, max=500)] = 20,
) -> None:
    """Stored notifications, newest first (sent or not)."""
    with _container() as c:
        _echo(c.notifications.list(kind=kind, status=status, limit=limit))


@notify_app.command("test")
def notify_test() -> None:
    """Send a test message through every configured channel."""
    from backend.core.events import EventKind

    with _container() as c:
        out = c.notifications.emit(
            EventKind.TEST,
            "Test notification",
            "Test message from the CLI. If you received this, e-mail notifications work.",
        )
    _echo(out)
    if out is None or out["status"] != "sent":
        raise typer.Exit(1)


# -- Phase 8: regime, forecast suite ------------------------------------------------------

regime_app = typer.Typer(
    help="Market regime (descriptive; policy in config).", no_args_is_help=True
)
app.add_typer(regime_app, name="regime")


@regime_app.command("show")
def regime_show(
    as_of: Annotated[str | None, typer.Option(help="ISO time with offset; default now")] = None,
) -> None:
    """Compute the regime from stored bars (stores nothing)."""
    with _container() as c:
        result, info = c.regime.compute(_parse_dt(as_of))
    _echo({**result.to_dict(), **info})


@regime_app.command("record")
def regime_record() -> None:
    """Compute and store the regime for the last completed session."""
    with _container() as c:
        _echo(c.regime.record(actor="cli"))


@regime_app.command("history")
def regime_history(limit: int = 30) -> None:
    with _container() as c:
        _echo(c.regime.history(limit=limit))


@ai_app.command("train-suite")
def ai_train_suite(
    start: Start,
    end: End,
    symbols: SymbolsOpt = None,
    algorithm: Annotated[str | None, typer.Option(help="xgboost | gbm")] = None,
) -> None:
    """Train every (target, horizon) family of ai.horizon_suite as *candidates*.

    Each family still needs validation, administrator approval and promotion."""
    with _container() as c:
        plans = _ai_call(
            c.ai.plan_suite,
            start=_date(start, "start"),
            end=_date(end, "end"),
            symbols=_symbols(c, symbols, universe_only=True) if symbols else None,
            algorithm=algorithm,
        )
        out = []
        for plan in plans:
            typer.secho(f"training: {json.dumps(plan.describe())}", err=True)
            result = _ai_call(c.ai.train, plan, "cli")
            _warn_synthetic(result.model)
            out.append(result.summary())
    _echo(out)


@ai_app.command("forecast")
def ai_forecast(
    symbol: str,
    as_of: Annotated[str | None, typer.Option(help="ISO time with offset; default now")] = None,
) -> None:
    """Multi-horizon forecast from production models (missing models reported)."""
    with _container() as c:
        _echo(_ai_call(c.ai.forecast, symbol, _parse_dt(as_of)))


@app.command("serve")
def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Run the API server."""
    import uvicorn

    uvicorn.run(
        "backend.api.app:app_factory", factory=True, host=host, port=port, proxy_headers=True
    )


def main() -> None:
    try:
        app()
    except TradingSystemError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        sys.exit(1)


if __name__ == "__main__":
    main()


# -- Phase 9: scanner -----------------------------------------------------------------------

scanner_app = typer.Typer(help="Ranked swing-trade candidates.", no_args_is_help=True)
app.add_typer(scanner_app, name="scanner")


@scanner_app.command("run")
def scanner_run(
    as_of: Annotated[str | None, typer.Option(help="ISO time with offset; default now")] = None,
    rerun: Annotated[bool, typer.Option(help="Explicitly rerun the completed session")] = False,
) -> None:
    """Screen the universe, rank setups and store the run."""
    with _container() as c:
        _echo(c.scanner.run(_parse_dt(as_of), triggered_by="cli", rerun=rerun))


@scanner_app.command("status")
def scanner_status() -> None:
    """Show scan status; scanning never submits orders."""
    with _container() as c:
        _echo(c.scanner.status())


@scanner_app.command("show")
def scanner_show(
    run_id: Annotated[int | None, typer.Option(help="default: the latest run")] = None,
) -> None:
    with _container() as c:
        out = c.scanner.get(run_id) if run_id else c.scanner.latest()
    if out is None:
        typer.echo("no scanner run found", err=True)
        raise typer.Exit(1)
    _echo(out)


@live_app.command("validation")
def live_validation(
    write: Annotated[str | None, typer.Option(help="also write a Markdown report here")] = None,
) -> None:
    """Evaluate the paper-trading validation program (never enables live trading)."""
    from pathlib import Path

    from backend.execution.validation import report_markdown

    with _container() as c:
        out = c.validation.evaluate()
    if write:
        Path(write).write_text(report_markdown(out))
    _echo(out)


@ai_app.command("monitor")
def ai_monitor(
    report_only: Annotated[bool, typer.Option(help="do not resolve labels")] = False,
) -> None:
    """Compare logged predictions with realized outcomes; report drift (no changes)."""
    with _container() as c:
        if not report_only:
            _echo(c.monitor.run())
        _echo(c.monitor.report())
