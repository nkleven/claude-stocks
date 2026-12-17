"""Resolve saved paper connection values without modifying deployment or live settings."""

from __future__ import annotations

from pydantic import SecretStr, ValidationError

from backend.core.config import ALPACA_PAPER_TRADING_URL, Settings
from backend.core.credentials import CredentialSnapshot
from backend.core.enums import BrokerName, TradingMode
from backend.core.errors import ConfigurationError, RiskControlStateError


def saved_paper_settings(defaults: Settings, snapshot: CredentialSnapshot) -> Settings:
    if defaults.trading_mode is not TradingMode.PAPER:
        raise RiskControlStateError("Saved setup connections apply only in paper mode.")
    values = defaults.model_dump()
    versions = dict(snapshot.versions)
    saved = {entry.name: entry.values for entry in snapshot.saved}
    if len(saved) != len(snapshot.saved) or any(
        entry.version != versions.get(entry.name) for entry in snapshot.saved
    ):
        raise ConfigurationError("Saved connection revisions do not match. Refresh Setup.")
    if "paper-broker" in versions:
        broker = saved.get("paper-broker")
        values.update(
            broker=BrokerName.NONE,
            alpaca_paper_api_key_id=None,
            alpaca_paper_api_secret_key=None,
        )
        if broker is not None:
            if broker.get("broker") == "alpaca" and set(broker) == {
                "broker",
                "key_id",
                "secret_key",
                "account_id",
            }:
                values.update(
                    broker=BrokerName.ALPACA,
                    alpaca_paper_api_key_id=SecretStr(broker["key_id"]),
                    alpaca_paper_api_secret_key=SecretStr(broker["secret_key"]),
                    alpaca_paper_trading_url=ALPACA_PAPER_TRADING_URL,
                )
                if defaults.alpaca_api_key_id is None and defaults.alpaca_api_secret_key is None:
                    values.update(
                        alpaca_api_key_id=SecretStr(broker["key_id"]),
                        alpaca_api_secret_key=SecretStr(broker["secret_key"]),
                    )
            elif broker == {"broker": "simulated"}:
                if defaults.simulated_broker_state_path is None:
                    raise ConfigurationError(
                        "The simulator needs shared persistent account storage before setup."
                    )
                values["broker"] = BrokerName.SIMULATED
            else:
                raise ConfigurationError("Saved paper connection is invalid. Reconnect in Setup.")
    for name, field in (
        ("polygon", "polygon_api_key"),
        ("finnhub", "finnhub_api_key"),
        ("alpha_vantage", "alpha_vantage_api_key"),
    ):
        credential_name = f"provider.{name}"
        if credential_name in versions:
            entry = saved.get(credential_name)
            if entry is not None and set(entry) not in (
                {"api_key"},
                {"api_key", "verified_capability", "verification_context"},
            ):
                raise ConfigurationError(f"Saved {name} connection is invalid. Reconnect in Setup.")
            values[field] = SecretStr(entry["api_key"]) if entry else None
    if "provider.alpaca" in versions:
        entry = saved.get("provider.alpaca")
        if entry is not None and set(entry) not in (
            {"key_id", "secret_key"},
            {"key_id", "secret_key", "verified_capability", "verification_context"},
        ):
            raise ConfigurationError("Saved Alpaca data connection is invalid. Reconnect in Setup.")
        values["alpaca_api_key_id"] = SecretStr(entry["key_id"]) if entry else None
        values["alpaca_api_secret_key"] = SecretStr(entry["secret_key"]) if entry else None
    if "llm.anthropic" in versions:
        entry = saved.get("llm.anthropic")
        if entry is not None and set(entry) != {"api_key"}:
            raise ConfigurationError(
                "Saved Claude API key is invalid. Save it again in Connections."
            )
        if entry is not None:
            values["anthropic_api_key"] = SecretStr(entry["api_key"])
    if "notifications.email" in versions:
        entry = saved.get("notifications.email")
        required = {"host", "port", "security", "from", "to"}
        if entry is not None and not (
            required <= set(entry) <= required | {"username", "password"}
        ):
            raise ConfigurationError("Saved e-mail connection is invalid. Reconnect in Setup.")
        values.update(
            smtp_host=entry["host"] if entry else None,
            smtp_port=entry["port"] if entry else defaults.smtp_port,
            smtp_security=entry["security"] if entry else defaults.smtp_security,
            smtp_from=entry["from"] if entry else None,
            notify_email_to=entry["to"] if entry else [],
            smtp_username=SecretStr(entry["username"]) if entry and "username" in entry else None,
            smtp_password=SecretStr(entry["password"]) if entry and "password" in entry else None,
        )
    try:
        return Settings.model_validate(values)
    except ValidationError:
        raise ConfigurationError(
            "Saved connection settings are invalid. Review the connections in Setup."
        ) from None
