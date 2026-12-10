import pytest
from sqlalchemy import select

from backend.core.errors import ConfigurationError, LockNotAcquiredError, RiskControlStateError
from backend.database.models import PaperSettingsVersion, PaperStrategyControl
from backend.database.repositories.system import AuditRepository
from backend.settings import MAX_RISK_LIMITS, PaperSettings


@pytest.fixture
def settings_service(db, loaded, clock):
    return PaperSettings(db, loaded, clock, "paper")


def test_settings_are_versioned_audited_and_rollback_appends(settings_service, db):
    service = settings_service
    before = service.inspect()
    patch = {"risk": {"max_risk_per_trade_pct": 0.0025}}
    preview = service.preview(patch, 0)
    assert preview["changes"] == [
        {"path": "risk.max_risk_per_trade_pct", "before": 0.005, "after": 0.0025}
    ]
    assert service.history() == []
    saved = service.save(patch, 0, "admin", "Reduce paper trade risk")
    assert saved["version"] == 1
    assert saved["config_sha256"] == preview["config_sha256"]
    assert service.effective().config.risk.max_risk_per_trade_pct == 0.0025
    service.save({"autopilot": {"universe_mode": "static"}}, 1, "admin", "Use a static list")
    rollback = service.rollback(1, 2, "admin", "Restore the prior reviewed settings")
    assert rollback["version"] == 3 and rollback["rollback_of"] == 1
    assert service.inspect()["overlay"] == patch
    service.rollback(0, 3, "admin", "Return to repository defaults")
    assert service.effective().config == service.base.config
    assert before["config"] == service.inspect()["config"]
    with db.session() as s:
        assert len(list(s.scalars(select(PaperSettingsVersion)))) == 4
        actions = {event.action for event in AuditRepository(s).list()}
        assert {"settings.saved", "settings.rolled_back"} <= actions


@pytest.mark.parametrize("field", sorted(MAX_RISK_LIMITS))
def test_ui_cannot_raise_any_risk_limit_above_the_installation_ceiling(settings_service, field):
    service = settings_service
    ceiling = service.risk_ceilings()[field]
    proposed = ceiling + 1 if isinstance(ceiling, int) else ceiling * 1.1
    with pytest.raises(ConfigurationError):
        service.save({"risk": {field: proposed}}, 0, "admin", "Attempted limit increase")
    assert service.history() == []


@pytest.mark.parametrize(
    "patch",
    [
        {"risk": {"require_stop_loss": False}},
        {"risk": {"allow_short": True}},
        {"risk": {"max_open_positions": True}},
        {"risk": {"min_avg_dollar_volume": 0}},
        {"risk": {"min_avg_dollar_volume": float("inf")}},
        {"risk": {"max_risk_per_trade_pct": {"unexpected": 0.001}}},
        {"risk": {"max_risk_per_trade_pct": "0.001"}},
        {"risk": "unexpected"},
        {"schedule": {"trading_window_start": "09:30"}},
        {"strategies": {"unknown_strategy": {"enabled": True}}},
        {"strategies": {"trend_following": {"params": {}}}},
        {"trading_mode": "live"},
        {"smtp_password": "not-an-editable-setting"},
        {"execution": {"pdt_guard": False}},
        {"autopilot": {"max_scanner_symbols": 100}},
        {"autopilot": {"strategy_min_closed_trades": 19}},
        {"ai": {"paper_promotion_margin": 0.01}},
        {"ai": {"paper_promotion_margin": float("nan")}},
        {"ai": {"auto_promote_in_paper": True}},
        {"ai": {"weekly_maintenance_enabled": True, "validation": {"allow_synthetic_data": True}}},
    ],
)
def test_unsupported_unsafe_or_malformed_settings_are_rejected(settings_service, patch):
    with pytest.raises(ConfigurationError):
        settings_service.preview(patch, 0)
    with pytest.raises(ConfigurationError):
        settings_service.save(patch, 0, "admin", "A reviewed settings change")
    assert settings_service.history() == []


def test_stale_review_cannot_overwrite_a_newer_version(settings_service):
    service = settings_service
    service.save({"risk": {"max_open_positions": 3}}, 0, "admin", "Use fewer positions")
    with pytest.raises(LockNotAcquiredError):
        service.save({"risk": {"max_open_positions": 4}}, 0, "admin", "Stale reviewed values")
    with pytest.raises(LockNotAcquiredError):
        service.preview({}, 0)
    assert service.effective().config.risk.max_open_positions == 3


def test_profiles_have_the_requested_numbers_without_raising_balanced_defaults(settings_service):
    profiles = {profile["name"]: profile for profile in settings_service.profiles()}
    conservative = profiles["conservative"]["risk"]
    assert conservative["max_risk_per_trade_pct"] == 0.0025
    assert conservative["max_open_positions"] == 3
    assert conservative["max_daily_loss_pct"] == 0.01
    assert conservative["max_drawdown_pct"] == 0.05
    active = profiles["active"]["risk"]
    assert active["max_risk_per_trade_pct"] == 0.005
    assert active["max_open_positions"] == 8
    assert active["max_gross_exposure_pct"] == 0.60
    assert profiles["balanced"]["risk"]["max_open_positions"] == 5
    assert settings_service.effective().config.risk.max_open_positions == 5
    assert profiles["active"]["capped_fields"] == []


def test_custom_installation_caps_profiles_and_reports_exact_capped_fields(db, loaded, clock):
    config = loaded.config.model_dump()
    config["risk"].update(
        max_risk_per_trade_pct=0.001,
        max_open_positions=2,
        max_daily_loss_pct=0.005,
        max_drawdown_pct=0.03,
    )
    config["paper_settings_ceilings"]["max_open_positions"] = 2
    from backend.core.config import TradingConfig

    base = loaded.model_copy(update={"config": TradingConfig.model_validate(config)})
    service = PaperSettings(db, base, clock, "paper")
    for profile in service.profiles():
        assert profile["risk"]["max_open_positions"] == 2
        assert profile["risk"]["max_risk_per_trade_pct"] == 0.001
    active = next(p for p in service.profiles() if p["name"] == "active")
    assert {"max_open_positions", "max_risk_per_trade_pct"} <= set(active["capped_fields"])


def test_strategy_resume_and_version_save_are_atomic(settings_service, db, clock):
    with db.session() as s:
        s.add(
            PaperStrategyControl(
                strategy="trend_following",
                disabled=True,
                reason="Negative paper expectancy",
                updated_by="system",
                updated_at=clock.now(),
                metrics={},
            )
        )
    service = settings_service
    service.save(
        {"strategies": {"trend_following": {"enabled": True}}},
        0,
        "admin",
        "Reviewed evidence; start a fresh sample",
        resume_benched=("trend_following",),
    )
    with db.session() as s:
        assert not s.get(PaperStrategyControl, "trend_following").disabled
        assert s.get(PaperStrategyControl, "trend_following").review_since == clock.now()
    with pytest.raises(RiskControlStateError):
        service.save(
            {"risk": {"max_open_positions": 3}},
            1,
            "admin",
            "Invalid resume must roll back",
            resume_benched=("trend_following",),
        )
    assert service.inspect()["version"] == 1
    assert service.effective().config.risk.max_open_positions == 5


def test_settings_writes_refuse_live_and_reads_do_not_apply_paper_overlay(settings_service):
    service = settings_service
    service.save({"risk": {"max_open_positions": 3}}, 0, "admin", "Paper settings only")
    live = PaperSettings(service.db, service.base, service.clock, "live")
    assert not live.inspect()["writable"]
    assert live.effective() is service.base
    with pytest.raises(ConfigurationError, match="paper-only"):
        live.save({}, 1, "admin", "Must not change live settings")
    with pytest.raises(ConfigurationError, match="paper-only"):
        live.rollback(0, 1, "admin", "Must not roll live settings")
    assert len(service.history()) == 1


def _with_autopilot(loaded, **values):
    config = loaded.config.model_copy(
        update={"autopilot": loaded.config.autopilot.model_copy(update=values)}
    )
    return loaded.model_copy(update={"config": config})


@pytest.mark.parametrize(
    ("base", "patch", "message"),
    [
        (
            {"auto_clear_daily_loss_halt": False},
            {"auto_clear_daily_loss_halt": True},
            "daily-loss halt clearing",
        ),
        (
            {"auto_disable_strategy": True},
            {"auto_disable_strategy": False},
            "strategy benching",
        ),
    ],
)
def test_safety_switches_cannot_be_loosened_past_the_installation_config(
    db, loaded, clock, base, patch, message
):
    service = PaperSettings(db, _with_autopilot(loaded, **base), clock, "paper")
    with pytest.raises(ConfigurationError, match=message):
        service.save({"autopilot": patch}, 0, "admin", "Attempted safety loosening")
    assert service.history() == []


def test_safety_switches_can_still_be_tightened(settings_service):
    service = settings_service
    assert service.base.config.autopilot.auto_clear_daily_loss_halt is True
    assert service.base.config.autopilot.auto_disable_strategy is False
    service.save(
        {"autopilot": {"auto_clear_daily_loss_halt": False, "auto_disable_strategy": True}},
        0,
        "admin",
        "Require review of daily-loss halts and bench weak strategies",
    )
    auto = service.effective().config.autopilot
    assert auto.auto_clear_daily_loss_halt is False and auto.auto_disable_strategy is True


def test_inspect_reports_an_overlay_that_no_longer_validates(db, loaded, clock):
    service = PaperSettings(db, loaded, clock, "paper")
    service.save({"risk": {"max_risk_per_trade_pct": 0.004}}, 0, "admin", "Less risk per trade")
    tightened = loaded.config.model_copy(
        update={"risk": loaded.config.risk.model_copy(update={"max_risk_per_trade_pct": 0.003})}
    )
    stricter = PaperSettings(db, loaded.model_copy(update={"config": tightened}), clock, "paper")
    state = stricter.inspect()
    assert "installation ceiling" in state["overlay_error"]
    assert state["config"]["risk"]["max_risk_per_trade_pct"] == 0.003  # the base applies
    rollback = stricter.rollback(0, 1, "admin", "Return to the installation defaults")
    assert rollback["version"] == 2 and stricter.inspect()["overlay_error"] is None
