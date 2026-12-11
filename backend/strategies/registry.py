"""Strategy registry: builds configured strategies and validates their parameters."""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import ValidationError

from backend.core.config import StrategyEntry, format_validation_errors
from backend.core.errors import ConfigurationError
from backend.strategies.base import Strategy
from backend.strategies.claude_trader.strategy import ClaudeTraderStrategy
from backend.strategies.library import (
    BreakoutStrategy,
    MeanReversionStrategy,
    MomentumStrategy,
    MovingAverageCrossoverStrategy,
    PullbackStrategy,
    RelativeStrengthStrategy,
    TrendFollowingStrategy,
    VolumeStrategy,
)

STRATEGY_CLASSES: dict[str, type[Strategy]] = {
    cls.name: cls
    for cls in (
        MomentumStrategy,
        TrendFollowingStrategy,
        MovingAverageCrossoverStrategy,
        BreakoutStrategy,
        MeanReversionStrategy,
        RelativeStrengthStrategy,
        VolumeStrategy,
        PullbackStrategy,
        ClaudeTraderStrategy,
    )
}


def build_strategies(
    entries: Mapping[str, StrategyEntry], *, include_disabled: bool = False
) -> list[Strategy]:
    """Instantiate configured strategies (enabled ones unless ``include_disabled``).

    Unknown names and invalid parameters raise ``ConfigurationError`` so a
    mistyped rule stops the process rather than being silently ignored.
    """
    unknown = sorted(set(entries) - set(STRATEGY_CLASSES))
    if unknown:
        raise ConfigurationError(
            f"unknown strategies in config: {', '.join(unknown)} "
            f"(known: {', '.join(sorted(STRATEGY_CLASSES))})"
        )
    built: list[Strategy] = []
    for name, entry in entries.items():
        if not entry.enabled and not include_disabled:
            continue
        try:
            built.append(STRATEGY_CLASSES[name](entry.params))
        except ValidationError as exc:
            raise ConfigurationError(
                f"invalid parameters for strategy {name}:\n{format_validation_errors(exc)}"
            ) from None
    return built
