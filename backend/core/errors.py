"""Exception hierarchy. Messages must never contain secrets."""

from __future__ import annotations


class TradingSystemError(Exception):
    """Base class for all application errors."""


class ConfigurationError(TradingSystemError):
    """Configuration is missing or invalid. Startup must stop."""


class LiveTradingNotAuthorizedError(ConfigurationError):
    """Live trading was requested without satisfying every gate."""


class DataValidationError(TradingSystemError):
    """Data failed validation and must not be used."""


class StaleDataError(DataValidationError):
    """Data is older than the allowed age for its use."""


class ProviderError(TradingSystemError):
    """A market data provider call failed."""

    def __init__(self, provider: str, message: str, *, status_code: int | None = None):
        self.provider = provider
        self.status_code = status_code
        super().__init__(f"[{provider}] {message}")


class ProviderAuthError(ProviderError):
    """Credentials rejected (401/403). Not retried."""


class ProviderNotFoundError(ProviderError):
    """Requested resource does not exist (404)."""


class ProviderRequestError(ProviderError):
    """Request rejected as invalid (400/422) or not permitted by the plan."""


class ProviderRateLimitError(ProviderError):
    """Rate limit still exceeded after retries."""


class ProviderUnavailableError(ProviderError):
    """Network failure, 5xx after retries, or circuit breaker open."""


class CapabilityNotSupportedError(TradingSystemError):
    """No configured provider offers the requested capability."""


class LockNotAcquiredError(TradingSystemError):
    """A distributed lock is held by another worker."""


class AuthenticationError(TradingSystemError):
    """Invalid credentials or token."""


class LookAheadError(TradingSystemError):
    """Data not yet available at the decision time reached a strategy."""


class RiskViolationError(TradingSystemError):
    """An order without a valid risk approval was presented for submission."""


class DuplicateOrderError(RiskViolationError):
    """An approval or idempotency key was presented a second time."""


class RiskControlStateError(TradingSystemError):
    """A risk-control change does not apply to the current state (e.g. resetting a
    halt when trading is not halted)."""


class PaperAccountNotFlatError(RiskControlStateError):
    """A paper account to be connected holds positions or working orders.
    ``summary`` describes them so a human can approve closing them."""

    def __init__(self, message: str, summary: dict[str, object]):
        super().__init__(message)
        self.summary = summary


class ModelRegistryError(TradingSystemError):
    """A model-registry action is not allowed in the model's current state
    (e.g. promoting a model that failed validation or was not approved)."""


class ModelArtifactError(TradingSystemError):
    """A stored model artifact failed its signature or integrity check, or was
    written by an incompatible library version. It is never deserialized."""


class BrokerError(TradingSystemError):
    """A broker call failed."""

    def __init__(self, broker: str, message: str, *, status_code: int | None = None):
        self.broker = broker
        self.status_code = status_code
        super().__init__(f"[{broker}] {message}")


class BrokerAuthError(BrokerError):
    """Credentials rejected. Not retried."""


class BrokerRejectedError(BrokerError):
    """The broker refused the request (e.g. an order it will not accept). Nothing
    was placed; retrying the same request will not help."""


class BrokerUnavailableError(BrokerError):
    """Network failure, 5xx after retries, rate limit or circuit breaker open."""


class OrderStateUnknownError(BrokerUnavailableError):
    """An order was sent but whether the broker received it is not known (the
    connection failed after sending and the lookup by client order id failed too).
    Reconciliation settles it; the order must not be sent under a new id."""


class LiveTradingGateError(TradingSystemError):
    """A live-trading authorization cannot be granted (e.g. the paper track record
    is too short) or live orders were attempted without one."""
