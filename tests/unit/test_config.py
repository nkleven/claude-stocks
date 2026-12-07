from pathlib import Path

import pytest
import yaml

from backend.core.config import (
    DEFAULT_TRADING_CONFIG,
    LIVE_TRADING_CONFIRMATION_PHRASE,
    load_settings,
    load_trading_config,
    normalize_symbol,
)
from backend.core.enums import Capability, TradingMode
from backend.core.errors import ConfigurationError, LiveTradingNotAuthorizedError


def settings(**kw):
    return load_settings(_env_file=None, **kw)


def test_defaults_are_paper_and_live_disabled():
    s = settings()
    assert s.trading_mode is TradingMode.PAPER
    assert s.live_trading_enabled is False


def test_live_mode_refused_without_flag():
    with pytest.raises(LiveTradingNotAuthorizedError, match="LIVE_TRADING_ENABLED"):
        settings(trading_mode="live")


def test_live_mode_refused_without_exact_phrase():
    with pytest.raises(LiveTradingNotAuthorizedError, match="confirmation phrase"):
        settings(trading_mode="live", live_trading_enabled=True, live_trading_confirmation="yes")
    with pytest.raises(LiveTradingNotAuthorizedError):
        settings(
            trading_mode="live",
            live_trading_enabled=True,
            live_trading_confirmation=LIVE_TRADING_CONFIRMATION_PHRASE.lower(),
        )


def test_live_mode_allowed_with_every_settings_gate():
    s = settings(
        trading_mode="live",
        live_trading_enabled=True,
        live_trading_confirmation=LIVE_TRADING_CONFIRMATION_PHRASE,
        broker="alpaca",
        alpaca_live_api_key_id="LIVEKEY1",
        alpaca_live_api_secret_key="LIVESECRET1",
    )
    assert s.trading_mode is TradingMode.LIVE


def test_live_env_vars(monkeypatch):
    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "false")
    with pytest.raises(LiveTradingNotAuthorizedError):
        load_settings(_env_file=None)


PROD = {
    "environment": "production",
    "credential_encryption_keys": "0g0L-UzBpifWy0-UGyb1VOy7H18Nf4wcSufzTzGWOD4=",
    "require_admin_mfa": True,
}


def test_production_requires_jwt_secret():
    with pytest.raises(ConfigurationError, match="JWT_SECRET"):
        settings(**PROD, model_signing_key="m" * 32)
    s = settings(**PROD, jwt_secret="x" * 40, model_signing_key="m" * 32)
    assert s.effective_jwt_secret() == "x" * 40


def test_production_requires_a_model_signing_key():
    with pytest.raises(ConfigurationError, match="MODEL_SIGNING_KEY"):
        settings(**PROD, jwt_secret="x" * 40)
    with pytest.raises(ConfigurationError, match="MODEL_SIGNING_KEY") as exc:
        settings(**PROD, jwt_secret="x" * 40, model_signing_key="shortkey123")
    assert "shortkey123" not in str(exc.value)
    s = settings(**PROD, jwt_secret="x" * 40, model_signing_key="m" * 32)
    assert s.effective_model_signing_key() == (b"m" * 32, True)
    assert "m" * 32 in s.secret_values() and "m" * 32 not in repr(s)


def test_development_uses_an_ephemeral_model_signing_key():
    key, persistent = settings().effective_model_signing_key()
    assert persistent is False and len(key) == 32
    assert settings(model_signing_key="").effective_model_signing_key() == (key, False)


@pytest.mark.parametrize(
    "value",
    ["Example Corp ops@example.com", "  Jane Doe jane.doe@example.org  "],
)
def test_sec_edgar_user_agent_accepted(value):
    assert settings(sec_edgar_user_agent=value).sec_edgar_user_agent == value.strip()


@pytest.mark.parametrize(
    "value", ["Example Corp", "ops@example", "Name \u00e9 ops@example.com", "x@y.z\nInjected: 1"]
)
def test_sec_edgar_user_agent_needs_a_contact_address(value):
    with pytest.raises(ConfigurationError, match="SEC_EDGAR_USER_AGENT"):
        settings(sec_edgar_user_agent=value)
    assert settings(sec_edgar_user_agent="").sec_edgar_user_agent is None


def test_validation_errors_never_contain_secret_values():
    secret = "SUPERSECRETKEY123456"
    with pytest.raises(ConfigurationError) as exc:
        settings(environment="production", jwt_secret="short", polygon_api_key=secret)
    assert secret not in str(exc.value)
    assert "short" not in str(exc.value)


def test_blank_env_values_are_unset():
    s = settings(polygon_api_key="", jwt_secret="  ", csv_data_dir="")
    assert s.polygon_api_key is None and s.jwt_secret is None and s.csv_data_dir is None
    assert s.configured_providers() == []


def test_configured_providers_and_secret_values():
    s = settings(
        alpaca_api_key_id="AKID1234",
        alpaca_api_secret_key="SECRET5678",
        finnhub_api_key="FINN9999",
        database_url="postgresql+psycopg://u:dbpass123@h:5432/d",
    )
    assert s.configured_providers() == ["alpaca", "finnhub"]
    values = s.secret_values()
    assert {"AKID1234", "SECRET5678", "FINN9999", "dbpass123"} <= set(values)
    assert "SECRET5678" not in repr(s)


def test_repository_trading_config_is_valid():
    loaded = load_trading_config(DEFAULT_TRADING_CONFIG)
    cfg = loaded.config
    assert cfg.risk.max_risk_per_trade_pct == 0.005
    assert cfg.risk.require_stop_loss is True
    assert cfg.data.routing[Capability.BARS] == "alpaca"
    assert "SPY" in cfg.universe.all_symbols()
    assert "XLK" in cfg.universe.all_symbols()
    assert len(loaded.sha256) == 64


def _write(tmp_path: Path, data: dict) -> Path:
    p = tmp_path / "trading.yaml"
    p.write_text(yaml.safe_dump(data))
    return p


def _base() -> dict:
    return yaml.safe_load(DEFAULT_TRADING_CONFIG.read_text())


def test_unknown_keys_rejected(tmp_path):
    data = _base()
    data["risk"]["max_risk_per_trade"] = 0.01  # typo of max_risk_per_trade_pct
    with pytest.raises(ConfigurationError, match="max_risk_per_trade"):
        load_trading_config(_write(tmp_path, data))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("max_risk_per_trade_pct", 0.05),  # above 2% ceiling
        ("max_risk_per_trade_pct", 0),
        ("max_gross_exposure_pct", 1.5),  # leverage not allowed
        ("max_daily_loss_pct", 0.5),
        ("max_open_positions", 0),
        ("max_participation_of_adv", 0.5),  # above the 25% ceiling
        ("liquidity_lookback_days", 2),
        ("buying_power_buffer_pct", -0.01),
        ("approval_ttl_seconds", 3600),  # approvals must expire quickly
    ],
)
def test_risk_ceilings_enforced(tmp_path, key, value):
    data = _base()
    data["risk"][key] = value
    with pytest.raises(ConfigurationError):
        load_trading_config(_write(tmp_path, data))


def test_repository_backtest_section_matches_documented_defaults():
    from backend.core.config import BacktestConfig

    assert load_trading_config(DEFAULT_TRADING_CONFIG).config.backtest == BacktestConfig()


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("costs", "half_spread_bps"), -1),  # costs cannot be negative
        (("costs", "slippage_bps"), 500),
        (("daily_loss_halt_reset",), "tomorrow"),
        (("walk_forward", "train_sessions"), 10),
        (("walk_forward", "max_param_combinations"), 1000),
        (("walk_forward", "rejection", "max_sharpe_degradation"), 2),
        (("walk_forward", "selection_metric"), "best"),
        (("costs", "commision_per_share"), 0.01),  # typo: unknown key
    ],
)
def test_backtest_settings_validated(tmp_path, path, value):
    data = _base()
    node = data["backtest"]
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    with pytest.raises(ConfigurationError):
        load_trading_config(_write(tmp_path, data))


def test_repository_ai_section_matches_documented_defaults():
    from backend.core.config import AIConfig

    cfg = load_trading_config(DEFAULT_TRADING_CONFIG).config.ai
    assert cfg == AIConfig()
    assert cfg.validation.allow_synthetic_data is False


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("walk_forward", "n_splits"), 1),
        (("walk_forward", "embargo_sessions"), -1),
        (("calibration", "method"), "magic"),
        (("calibration", "holdout_fraction"), 0.9),
        (("validation", "min_fold_win_rate"), 0.4),  # must beat the baseline in most folds
        (("validation", "max_plausible_auc"), 0.5),
        (("validation", "min_skill"), -0.1),  # a model worse than the baseline never passes
        (("sec_edgar", "requests_per_second"), 20),  # SEC fair-access limit is 10/s
        (("default_horizons", "profit"), 5),
        (("feature_set",), "everything"),
        (("validation", "alow_synthetic_data"), True),  # typo: unknown key
    ],
)
def test_ai_settings_validated(tmp_path, path, value):
    data = _base()
    node = data.setdefault("ai", {})
    for key in path[:-1]:
        node = node.setdefault(key, {})
    node[path[-1]] = value
    with pytest.raises(ConfigurationError):
        load_trading_config(_write(tmp_path, data))


def test_risk_cross_field_consistency(tmp_path):
    data = _base()
    data["risk"]["max_position_pct"] = 0.5
    data["risk"]["max_gross_exposure_pct"] = 0.3
    with pytest.raises(ConfigurationError, match="max_position_pct"):
        load_trading_config(_write(tmp_path, data))


def test_paper_trading_minimums_cannot_be_trivialised(tmp_path):
    data = _base()
    data["paper_trading"]["min_closed_trades"] = 1
    with pytest.raises(ConfigurationError):
        load_trading_config(_write(tmp_path, data))


def test_schedule_window_validated(tmp_path):
    data = _base()
    data["schedule"]["trading_window_end"] = "17:00"
    with pytest.raises(ConfigurationError):
        load_trading_config(_write(tmp_path, data))


def test_duplicate_and_invalid_symbols(tmp_path):
    data = _base()
    data["universe"]["symbols"] = ["AAPL", "aapl"]
    with pytest.raises(ConfigurationError, match="duplicate"):
        load_trading_config(_write(tmp_path, data))
    data["universe"]["symbols"] = ["AAPL; DROP TABLE"]
    with pytest.raises(ConfigurationError):
        load_trading_config(_write(tmp_path, data))


def test_missing_config_file(tmp_path):
    with pytest.raises(ConfigurationError, match="not found"):
        load_trading_config(tmp_path / "missing.yaml")


@pytest.mark.parametrize("sym", ["AAPL", "brk.b", "BF-B", " msft "])
def test_normalize_symbol_valid(sym):
    assert normalize_symbol(sym) == sym.strip().upper()


@pytest.mark.parametrize("sym", ["", "1ABC", "AAPL/USD", "TOOLONGSYMBOL", "A B"])
def test_normalize_symbol_invalid(sym):
    with pytest.raises(ValueError):
        normalize_symbol(sym)


def test_production_requires_an_encryption_key_and_admin_mfa():
    base = {"environment": "production", "jwt_secret": "x" * 40, "model_signing_key": "m" * 32}
    with pytest.raises(ConfigurationError, match="CREDENTIAL_ENCRYPTION_KEYS"):
        settings(**base, require_admin_mfa=True)
    with pytest.raises(ConfigurationError, match="REQUIRE_ADMIN_MFA"):
        settings(**base, credential_encryption_keys=PROD["credential_encryption_keys"])
    s = settings(**PROD, jwt_secret="x" * 40, model_signing_key="m" * 32)
    assert PROD["credential_encryption_keys"] in s.secret_values()


def test_staging_is_hardened_like_production_and_paper_only():
    keys = {"jwt_secret": "x" * 40, "model_signing_key": "m" * 32}
    staging = {**PROD, "environment": "staging"}
    with pytest.raises(ConfigurationError, match=r"JWT_SECRET.*staging"):
        settings(**staging, model_signing_key="m" * 32)
    with pytest.raises(ConfigurationError, match="REQUIRE_ADMIN_MFA"):
        settings(**{**staging, "require_admin_mfa": False}, **keys)
    with pytest.raises(ConfigurationError, match="paper-only"):
        settings(
            **staging,
            **keys,
            trading_mode="live",
            live_trading_enabled=True,
            live_trading_confirmation=LIVE_TRADING_CONFIRMATION_PHRASE,
            broker="alpaca",
            alpaca_live_api_key_id="LIVEKEY1",
            alpaca_live_api_secret_key="LIVESECRET1",
        )
    s = settings(**staging, **keys)
    assert s.environment.value == "staging"
    assert s.trading_mode.value == "paper"
