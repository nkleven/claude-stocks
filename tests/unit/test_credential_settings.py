import pytest
from pydantic import SecretStr

from backend.core.config import load_settings
from backend.core.credential_settings import saved_paper_settings
from backend.core.credentials import CredentialSnapshot, SavedCredential
from backend.core.enums import BrokerName, TradingMode
from backend.core.errors import ConfigurationError, RiskControlStateError


def snapshot(name, values, version=1):
    return CredentialSnapshot(
        ((name, version),),
        (SavedCredential(name, version, values),) if values is not None else (),
    )


def test_saved_broker_connects_paper_and_data_without_mutating_deployment_or_live_settings():
    defaults = load_settings(_env_file=None)
    resolved = saved_paper_settings(
        defaults,
        snapshot(
            "paper-broker",
            {
                "broker": "alpaca",
                "key_id": "dummy-paper-id",
                "secret_key": "dummy-paper-secret",
                "account_id": "dummy-verified-paper-account",
            },
        ),
    )
    assert resolved.broker is BrokerName.ALPACA and defaults.broker is BrokerName.NONE
    assert resolved.broker_credentials(live=False) == ("dummy-paper-id", "dummy-paper-secret")
    assert resolved.alpaca_api_key_id.get_secret_value() == "dummy-paper-id"
    assert resolved.broker_credentials(live=True) == defaults.broker_credentials(live=True)
    assert resolved.trading_mode is TradingMode.PAPER and not resolved.live_trading_enabled


def test_clearing_saved_broker_does_not_restore_deployment_paper_credentials():
    defaults = load_settings(_env_file=None).model_copy(
        update={
            "broker": BrokerName.ALPACA,
            "alpaca_paper_api_key_id": SecretStr("dummy-deployment-id"),
            "alpaca_paper_api_secret_key": SecretStr("dummy-deployment-secret"),
        }
    )
    resolved = saved_paper_settings(defaults, snapshot("paper-broker", None, 2))
    assert resolved.broker is BrokerName.NONE
    assert resolved.alpaca_paper_api_key_id is None and resolved.alpaca_paper_api_secret_key is None


def test_saved_email_and_provider_connections_validate_and_clear_without_secret_fallback():
    defaults = load_settings(_env_file=None)
    email = {
        "host": "smtp.example.com",
        "port": "587",
        "security": "starttls",
        "from": "robot@example.com",
        "to": "operator@example.com,team@example.com",
        "username": "dummy-smtp-user",
        "password": "dummy-smtp-secret",
    }
    resolved = saved_paper_settings(defaults, snapshot("notifications.email", email))
    assert resolved.email_configured() and resolved.smtp_port == 587
    assert resolved.notify_email_to == ["operator@example.com", "team@example.com"]
    assert resolved.smtp_password.get_secret_value() == "dummy-smtp-secret"
    assert "dummy-smtp-secret" not in repr(resolved)
    cleared = saved_paper_settings(resolved, snapshot("notifications.email", None, 2))
    assert not cleared.email_configured() and cleared.smtp_password is None
    provider = saved_paper_settings(
        defaults, snapshot("provider.polygon", {"api_key": "dummy-key"})
    )
    assert provider.polygon_api_key.get_secret_value() == "dummy-key"
    assert (
        saved_paper_settings(provider, snapshot("provider.polygon", None, 2)).polygon_api_key
        is None
    )


@pytest.mark.parametrize("values", [{"broker": "live"}, {"broker": "alpaca", "key_id": "dummy"}])
def test_saved_connection_cannot_choose_live_or_silently_ignore_partial_paper_keys(values):
    with pytest.raises(ConfigurationError, match="invalid"):
        saved_paper_settings(load_settings(_env_file=None), snapshot("paper-broker", values))


def test_saved_connections_refuse_live_mode_invalid_smtp_and_mismatched_versions():
    defaults = load_settings(_env_file=None)
    with pytest.raises(RiskControlStateError, match="paper"):
        saved_paper_settings(
            defaults.model_copy(update={"trading_mode": TradingMode.LIVE}),
            snapshot("paper-broker", {"broker": "simulated"}),
        )
    with pytest.raises(ConfigurationError, match="invalid"):
        saved_paper_settings(
            defaults,
            snapshot(
                "notifications.email",
                {
                    "host": "smtp.example.com",
                    "port": "invalid",
                    "security": "starttls",
                    "from": "robot@example.com",
                    "to": "operator@example.com",
                    "password": "dummy-never-print-this",
                },
            ),
        )
    with pytest.raises(ConfigurationError, match="revisions"):
        saved_paper_settings(
            defaults,
            CredentialSnapshot(
                (("provider.polygon", 2),),
                (SavedCredential("provider.polygon", 1, {"api_key": "dummy"}),),
            ),
        )
