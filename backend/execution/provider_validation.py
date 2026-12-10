"""Test provider credentials against the data capability used by setup."""

import hashlib
import json
from datetime import datetime, timedelta
from typing import Literal

from backend.core.config import Settings
from backend.core.errors import ProviderError
from backend.core.logging import register_secrets
from backend.data.providers.http import ProviderHTTPClient

ProviderName = Literal["alpaca", "finnhub", "polygon", "alpha_vantage"]
VERIFIED_CAPABILITIES = {
    "alpaca": "bars",
    "finnhub": "earnings",
    "polygon": "instruments",
    "alpha_vantage": "economic",
}


def provider_context(name: ProviderName, settings: Settings) -> str:
    base_url = {
        "alpaca": settings.alpaca_data_url,
        "finnhub": settings.finnhub_base_url,
        "polygon": settings.polygon_base_url,
        "alpha_vantage": settings.alpha_vantage_base_url,
    }[name]
    context = {"base_url": base_url}
    if name == "alpaca":
        context["feed"] = settings.alpaca_data_feed
    return hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()


def validate_provider(
    name: ProviderName, values: dict[str, str], settings: Settings, now: datetime
) -> str:
    register_secrets(list(values.values()))
    base_url = {
        "alpaca": settings.alpaca_data_url,
        "finnhub": settings.finnhub_base_url,
        "polygon": settings.polygon_base_url,
        "alpha_vantage": settings.alpha_vantage_base_url,
    }[name]
    headers = (
        {"APCA-API-KEY-ID": values["key_id"], "APCA-API-SECRET-KEY": values["secret_key"]}
        if name == "alpaca"
        else {"X-Finnhub-Token": values["api_key"]}
        if name == "finnhub"
        else {"Authorization": f"Bearer {values['api_key']}"}
        if name == "polygon"
        else {}
    )
    client = ProviderHTTPClient(
        name,
        base_url,
        headers=headers,
        timeout=min(settings.http_timeout_seconds, 10),
        max_retries=0,
    )
    try:
        if name == "alpaca":
            data = client.get_json(
                "/v2/stocks/AAPL/bars",
                {
                    "timeframe": "1Day",
                    "start": (now - timedelta(days=14)).isoformat(),
                    "end": (now - timedelta(days=1)).isoformat(),
                    "feed": settings.alpaca_data_feed,
                    "limit": 1,
                },
            )
            valid = (
                isinstance(data, dict)
                and data.get("symbol") == "AAPL"
                and "bars" in data
                and (data["bars"] is None or isinstance(data["bars"], list))
                and not data.get("error")
            )
        elif name == "finnhub":
            data = client.get_json(
                "/calendar/earnings",
                {
                    "symbol": "AAPL",
                    "from": (now - timedelta(days=7)).date().isoformat(),
                    "to": now.date().isoformat(),
                },
            )
            valid = (
                isinstance(data, dict)
                and isinstance(data.get("earningsCalendar"), list)
                and not data.get("error")
            )
        elif name == "polygon":
            data = client.get_json("/v3/reference/tickers/AAPL")
            valid = (
                isinstance(data, dict)
                and data.get("status") == "OK"
                and isinstance(data.get("results"), dict)
                and data["results"].get("ticker") == "AAPL"
            )
        else:
            data = client.get_json(
                "/query",
                {
                    "function": "REAL_GDP",
                    "interval": "quarterly",
                    "apikey": values["api_key"],
                },
            )
            valid = (
                isinstance(data, dict)
                and isinstance(data.get("data"), list)
                and bool(data["data"])
                and not any(k in data for k in ("Error Message", "Note", "Information"))
            )
        if not valid:
            raise ProviderError(
                name, "validation returned an unexpected response; keys were not saved"
            )
    except ProviderError as exc:
        detail = (
            f"HTTP {exc.status_code}" if exc.status_code else "unexpected response or network error"
        )
        raise type(exc)(
            name,
            f"data-access test failed ({detail}); keys were not saved",
            status_code=exc.status_code,
        ) from None
    finally:
        client.close()
    return VERIFIED_CAPABILITIES[name]
