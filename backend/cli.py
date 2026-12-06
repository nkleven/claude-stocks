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
    """Apply database migrations (idempotent)."""
    from backend.database.session import run_migrations

    run_migrations(get_settings().database_url)
    typer.echo("database migrated to head")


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
    try:
        settings = get_settings()
        loaded = load_trading_config(settings.trading_config_path)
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
