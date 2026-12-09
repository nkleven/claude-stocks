"""Versioned paper settings. No credentials, execution or risk-control access."""

from __future__ import annotations

from copy import deepcopy
from math import isfinite
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig, TradingConfig, format_validation_errors
from backend.core.errors import ConfigurationError, LockNotAcquiredError
from backend.core.events import EventKind
from backend.core.logging import redact
from backend.core.provenance import document_fingerprint, json_document
from backend.database.models import PaperSettingsVersion
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database
from backend.execution.performance import PaperStrategyPerformance

MAX_RISK_LIMITS = frozenset(
    (
        "max_risk_per_trade_pct",
        "max_position_pct",
        "max_gross_exposure_pct",
        "max_daily_loss_pct",
        "max_drawdown_pct",
        "max_correlated_exposure_pct",
        "max_open_positions",
        "max_orders_per_day",
        "max_participation_of_adv",
        "max_portfolio_risk_pct",
        "max_sector_exposure_pct",
    )
)
EDITABLE = {
    "ai": {"weekly_maintenance_enabled", "auto_promote_in_paper", "paper_promotion_margin"},
    "risk": MAX_RISK_LIMITS | {"min_avg_dollar_volume"},
    "schedule": {"trading_window_start", "trading_window_end"},
    "autopilot": {
        "universe_mode",
        "max_scanner_symbols",
        "auto_clear_daily_loss_halt",
        "auto_disable_strategy",
        "strategy_min_closed_trades",
        "strategy_max_drawdown_pct",
    },
    "notifications": {
        "enabled",
        "min_severity",
        "disabled_kinds",
        "dedup_minutes",
        "max_per_hour",
        "routes",
    },
}


def _merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(base)
    for key, value in patch.items():
        result[key] = (
            _merge(result[key], value)
            if isinstance(value, dict) and isinstance(result.get(key), dict)
            else deepcopy(value)
        )
    return result


def _diff(before: dict[str, Any], after: dict[str, Any], prefix: str = "") -> list[dict[str, Any]]:
    changes = []
    for key in sorted(before.keys() | after.keys()):
        previous, current = before.get(key), after.get(key)
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(previous, dict) and isinstance(current, dict):
            changes.extend(_diff(previous, current, path))
        elif previous != current:
            changes.append({"path": path, "before": previous, "after": current})
    return changes


def version_dict(row: PaperSettingsVersion) -> dict[str, Any]:
    return json_document(
        {
            "version": row.id,
            "base_sha256": row.base_sha256,
            "config_sha256": row.config_sha256,
            "overlay": row.overlay,
            "actor": row.actor,
            "reason": row.reason,
            "rollback_of": row.rollback_of,
            "created_at": row.created_at,
        }
    )


class PaperSettings:
    def __init__(self, db: Database, base: LoadedTradingConfig, clock: Clock, mode: str):
        self.db, self.base, self.clock, self.mode = db, base, clock, mode

    def risk_ceilings(self) -> dict[str, Any]:
        limits = self.base.config.risk.model_dump()
        positions = self.base.config.paper_settings_ceilings.max_open_positions
        if positions is not None:
            limits["max_open_positions"] = positions
        return limits

    def _latest(self, s: Session) -> PaperSettingsVersion | None:
        return s.scalar(
            select(PaperSettingsVersion).order_by(PaperSettingsVersion.id.desc()).limit(1)
        )

    def _validate(self, overlay: dict[str, Any]) -> LoadedTradingConfig:
        if not isinstance(overlay, dict):
            raise ConfigurationError("Settings must be an object.")
        for section, values in overlay.items():
            if section not in {*EDITABLE, "strategies"} or not isinstance(values, dict):
                raise ConfigurationError("Only documented paper settings are editable.")
            if section == "strategies":
                if any(
                    name not in self.base.config.strategies
                    or not isinstance(value, dict)
                    or set(value) != {"enabled"}
                    for name, value in values.items()
                ):
                    raise ConfigurationError("Only configured strategy enable/disable is editable.")
            elif set(values) - EDITABLE[section]:
                raise ConfigurationError(f"Unsupported field in {section} settings.")
        raw = _merge(self.base.config.model_dump(), overlay)
        try:
            config = TradingConfig.model_validate(raw, strict=True)
        except ValidationError as exc:
            raise ConfigurationError(format_validation_errors(exc)) from None
        risk, ceiling = config.risk, self.risk_ceilings()
        if not isfinite(risk.min_avg_dollar_volume):
            raise ConfigurationError("Minimum liquidity must be a finite number.")
        for field in MAX_RISK_LIMITS:
            if getattr(risk, field) > ceiling[field]:
                raise ConfigurationError(f"risk.{field} cannot exceed the installation ceiling.")
        if risk.min_avg_dollar_volume < ceiling["min_avg_dollar_volume"]:
            raise ConfigurationError("Minimum liquidity cannot be reduced below the default.")
        window, allowed = config.schedule, self.base.config.schedule
        if (
            window.trading_window_start < allowed.trading_window_start
            or window.trading_window_end > allowed.trading_window_end
        ):
            raise ConfigurationError("The trading window can only narrow the installation window.")
        auto, maximum = config.autopilot, self.base.config.autopilot
        if config.ai.paper_promotion_margin < self.base.config.ai.paper_promotion_margin:
            raise ConfigurationError("The paper promotion evidence margin can only be tightened.")
        if config.ai.auto_promote_in_paper and not config.ai.weekly_maintenance_enabled:
            raise ConfigurationError("Enable weekly paper maintenance before automatic promotion.")
        # Safety switches are tighten-only too: the installation config's stricter
        # choice (human review of daily-loss halts, automatic benching) is binding.
        if auto.auto_clear_daily_loss_halt and not maximum.auto_clear_daily_loss_halt:
            raise ConfigurationError(
                "Automatic daily-loss halt clearing is disabled by the installation config."
            )
        if maximum.auto_disable_strategy and not auto.auto_disable_strategy:
            raise ConfigurationError(
                "Automatic strategy benching is required by the installation config."
            )
        if auto.max_scanner_symbols > maximum.max_scanner_symbols:
            raise ConfigurationError("Scanner size cannot exceed the installation ceiling.")
        if auto.strategy_min_closed_trades < maximum.strategy_min_closed_trades:
            raise ConfigurationError("The automatic strategy review sample cannot be reduced.")
        if auto.strategy_max_drawdown_pct > maximum.strategy_max_drawdown_pct:
            raise ConfigurationError("Strategy drawdown cannot exceed the installation ceiling.")
        return self.base.model_copy(
            update={
                "config": config,
                "sha256": document_fingerprint(config.model_dump(mode="json")),
            }
        )

    def resolve(self) -> tuple[int, LoadedTradingConfig]:
        if self.mode != "paper":
            return 0, self.base
        with self.db.session() as s:
            row = self._latest(s)
            return (row.id, self._validate(row.overlay)) if row else (0, self.base)

    def effective(self) -> LoadedTradingConfig:
        return self.resolve()[1]

    def inspect(self) -> dict[str, Any]:
        with self.db.session() as s:
            row = self._latest(s)
            effective, invalid = self.base, None
            if row and self.mode == "paper":
                try:
                    effective = self._validate(row.overlay)
                except ConfigurationError as exc:
                    # Still show the page so an admin can roll back or save a fix; the
                    # runtime keeps its last good configuration meanwhile.
                    invalid = str(exc)
            return {
                "version": row.id if row else 0,
                "overlay_error": invalid,
                "writable": self.mode == "paper",
                "base_sha256": self.base.sha256,
                "base_changed": bool(row and row.base_sha256 != self.base.sha256),
                "config_sha256": effective.sha256,
                "overlay": row.overlay if row else {},
                "config": effective.config.model_dump(mode="json"),
                "defaults": self.base.config.model_dump(mode="json"),
                "risk_ceilings": self.risk_ceilings(),
                "editable": {key: sorted(value) for key, value in EDITABLE.items()},
                "notification_kinds": [
                    kind.value for kind in EventKind if kind is not EventKind.LIVE_GATE
                ],
            }

    def history(self, limit: int = 100) -> list[dict[str, Any]]:
        if not 1 <= limit <= 500:
            raise ValueError("History limit must be 1-500.")
        with self.db.session() as s:
            return [
                version_dict(row)
                for row in s.scalars(
                    select(PaperSettingsVersion)
                    .order_by(PaperSettingsVersion.id.desc())
                    .limit(limit)
                )
            ]

    def preview(self, patch: dict[str, Any], expected_version: int) -> dict[str, Any]:
        state = self.inspect()
        if state["version"] != expected_version:
            raise LockNotAcquiredError("Settings changed. Reload and review the new diff.")
        if not isinstance(patch, dict):
            raise ConfigurationError("Settings must be an object.")
        draft = self._validate(_merge(state["overlay"], patch))
        config = draft.config.model_dump(mode="json")
        return {
            "version": expected_version,
            "config_sha256": draft.sha256,
            "changes": _diff(state["config"], config),
            "config": config,
        }

    def save(
        self,
        patch: dict[str, Any],
        expected_version: int,
        actor: str,
        reason: str,
        *,
        replace: bool = False,
        rollback_of: int | None = None,
        resume_benched: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        if self.mode != "paper":
            raise ConfigurationError("Settings changes are paper-only; live mode is refused.")
        reason = redact(reason.strip())
        if actor == "system" or not actor.strip() or not 3 <= len(reason) <= 500:
            raise ValueError("A human operator and a reason of 3-500 characters are required.")
        if not isinstance(patch, dict):
            raise ConfigurationError("Settings must be an object.")
        try:
            with self.db.session() as s:
                previous = self._latest(s)
                version = previous.id if previous else 0
                if version != expected_version:
                    raise LockNotAcquiredError("Settings changed. Reload and review the new diff.")
                overlay = (
                    deepcopy(patch)
                    if replace
                    else _merge(previous.overlay if previous else {}, patch)
                )
                effective = self._validate(overlay)
                performance = PaperStrategyPerformance(self.db, effective, self.clock, self.mode)
                for name in resume_benched:
                    if name not in effective.config.strategies or not (
                        effective.config.strategies[name].enabled
                    ):
                        raise ValueError(
                            "Enable the configured strategy before resuming its sample."
                        )
                    performance.resume(name, actor, reason, session=s)
                row = PaperSettingsVersion(
                    id=version + 1,
                    base_sha256=self.base.sha256,
                    config_sha256=effective.sha256,
                    overlay=overlay,
                    actor=actor,
                    reason=reason,
                    rollback_of=rollback_of,
                    created_at=self.clock.now(),
                )
                s.add(row)
                s.flush()
                AuditRepository(s).record(
                    actor,
                    "settings.rolled_back" if rollback_of is not None else "settings.saved",
                    self.clock.now(),
                    "paper_settings",
                    str(row.id),
                    {"reason": reason, "previous_version": version, **version_dict(row)},
                )
                return version_dict(row)
        except IntegrityError:
            raise LockNotAcquiredError(
                "Settings changed. Reload and review the new diff."
            ) from None

    def rollback(
        self, target: int, expected_version: int, actor: str, reason: str
    ) -> dict[str, Any]:
        with self.db.session() as s:
            row = s.get(PaperSettingsVersion, target) if target else None
            if target < 0 or (target and row is None):
                raise ValueError("Unknown settings version.")
            overlay = deepcopy(row.overlay) if row else {}
        return self.save(overlay, expected_version, actor, reason, replace=True, rollback_of=target)

    def preview_rollback(self, target: int, expected_version: int) -> dict[str, Any]:
        state = self.inspect()
        if state["version"] != expected_version:
            raise LockNotAcquiredError("Settings changed. Reload and review the new diff.")
        with self.db.session() as s:
            row = s.get(PaperSettingsVersion, target) if target else None
            if target < 0 or (target and row is None):
                raise ValueError("Unknown settings version.")
            draft = self._validate(row.overlay if row else {})
        config = draft.config.model_dump(mode="json")
        return {
            "version": expected_version,
            "config_sha256": draft.sha256,
            "changes": _diff(state["config"], config),
            "config": config,
        }

    def profiles(self) -> list[dict[str, Any]]:
        defaults = self.base.config.risk.model_dump()
        ceilings = self.risk_ceilings()
        targets = {
            "conservative": (
                "Smaller trades and fewer positions; pauses entries sooner after losses.",
                {
                    "max_risk_per_trade_pct": 0.0025,
                    "max_open_positions": 3,
                    "max_daily_loss_pct": 0.01,
                    "max_drawdown_pct": 0.05,
                },
            ),
            "balanced": ("The version-controlled installation defaults.", defaults),
            "active": (
                "More room than Conservative, never above the installation's risk ceilings.",
                {
                    "max_risk_per_trade_pct": 0.005,
                    "max_open_positions": 8,
                    "max_gross_exposure_pct": 0.60,
                },
            ),
        }
        profiles = []
        for name, (description, values) in targets.items():
            limits = {
                key: min(values.get(key, defaults[key]), ceilings[key]) for key in MAX_RISK_LIMITS
            }
            limits["min_avg_dollar_volume"] = defaults["min_avg_dollar_volume"]
            # Preserve the cross-limit relationships when an installation is tighter.
            limits["max_daily_loss_pct"] = min(
                limits["max_daily_loss_pct"], limits["max_drawdown_pct"]
            )
            limits["max_risk_per_trade_pct"] = min(
                limits["max_risk_per_trade_pct"],
                limits["max_daily_loss_pct"],
                limits["max_portfolio_risk_pct"],
            )
            limits["max_position_pct"] = min(
                limits["max_position_pct"], limits["max_gross_exposure_pct"]
            )
            self._validate({"risk": limits})
            profiles.append(
                {
                    "name": name,
                    "description": description,
                    "risk": limits,
                    "capped_fields": [
                        key for key in limits if key in values and limits[key] != values[key]
                    ],
                }
            )
        return profiles
