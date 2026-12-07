"""Multi-horizon opportunity forecasts (2/5/10 sessions by default).

For each horizon the suite has up to four model families, each trained,
validated, approved and promoted separately through the model registry:

* ``direction-{h}d``      probability that the return is positive;
* ``forward_return-{h}d`` expected log return;
* ``volatility-{h}d``     expected daily volatility (log, converted here);
* ``adverse_move-{h}d``   probability of a move of 1.5 ATR or more against the entry.

``combine`` turns their outputs into one ``HorizonForecast``. It is pure: no
database, no model loading. Two rules matter:

1. **A probability is reported only if it is calibrated.** An uncalibrated
   classifier score is kept as ``*_score`` and the forecast is flagged; it is
   never presented as a probability of success.
2. **Nothing missing is invented.** A horizon without a production model for a
   target reports ``None`` for that quantity and lists it in ``missing``.
   Derived quantities (risk-adjusted return, edge) are computed only when all
   their inputs exist.

Calibrated probabilities describe how often similar past predictions came true
out of sample; they are estimates that drift and are not guarantees.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

SUITE_TARGETS = ("direction", "forward_return", "volatility", "adverse_move")


def family(target: str, horizon: int) -> str:
    return f"{target}-{horizon}d"


@dataclass(frozen=True)
class HorizonForecast:
    horizon: int
    probability_up: float | None = None  # calibrated only
    probability_up_score: float | None = None  # uncalibrated score, never a probability
    expected_return: float | None = None  # simple return over the horizon
    expected_return_interval_80: tuple[float, float] | None = None
    expected_volatility: float | None = None  # standard deviation over the horizon
    probability_adverse: float | None = None  # calibrated only
    probability_adverse_score: float | None = None
    risk_adjusted_return: float | None = None  # expected_return / expected_volatility
    model_ids: dict[str, int] = field(default_factory=dict)
    missing: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.missing and self.probability_up is not None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["missing"] = list(self.missing)
        d["warnings"] = list(self.warnings)
        d["complete"] = self.complete
        if self.expected_return_interval_80 is not None:
            d["expected_return_interval_80"] = list(self.expected_return_interval_80)
        return d


def _finite(x: Any) -> bool:
    return isinstance(x, int | float) and not isinstance(x, bool) and math.isfinite(x)


def combine(horizon: int, predictions: Mapping[str, Mapping[str, Any] | None]) -> HorizonForecast:
    """Combine ``AIService.predict`` results (keyed by target) for one horizon."""
    missing: list[str] = []
    warnings: list[str] = []
    model_ids: dict[str, int] = {}
    out: dict[str, Any] = {}

    for target in SUITE_TARGETS:
        pred = predictions.get(target)
        if pred is None:
            missing.append(target)
            continue
        model = pred.get("model") or {}
        if "id" in model:
            model_ids[target] = int(model["id"])
        for w in pred.get("warnings") or ():
            warnings.append(f"{target}: {w}")
        if pred.get("stale"):
            missing.append(target)
            continue
        if target in ("direction", "adverse_move"):
            prob, score = pred.get("probability"), pred.get("score")
            key = "probability_up" if target == "direction" else "probability_adverse"
            if _finite(prob):
                out[key] = float(prob)
            elif _finite(score):
                out[key + "_score"] = float(score)
                warnings.append(f"{target}: uncalibrated score only; not a probability")
            else:
                missing.append(target)
        elif target == "forward_return":
            value = pred.get("value")
            if not _finite(value):
                missing.append(target)
                continue
            out["expected_return"] = math.expm1(float(value))
            interval = pred.get("interval_80")
            if interval and all(_finite(v) for v in interval):
                out["expected_return_interval_80"] = (
                    math.expm1(float(interval[0])),
                    math.expm1(float(interval[1])),
                )
        else:  # volatility: daily standard deviation of log returns
            value = pred.get("value")
            if not _finite(value) or value <= 0:
                missing.append(target)
                continue
            out["expected_volatility"] = float(value) * math.sqrt(horizon)

    er, vol = out.get("expected_return"), out.get("expected_volatility")
    if er is not None and vol is not None and vol > 0:
        out["risk_adjusted_return"] = er / vol
    return HorizonForecast(
        horizon=horizon,
        model_ids=model_ids,
        missing=tuple(missing),
        warnings=tuple(dict.fromkeys(warnings)),
        **out,
    )


def best_horizon(
    forecasts: Sequence[HorizonForecast], *, max_adverse: float = 0.5
) -> HorizonForecast | None:
    """The horizon with the highest risk-adjusted return among usable forecasts.

    Usable: calibrated probability of a positive return above 0.5, a positive
    expected return, and (when known) a calibrated adverse-move probability no
    higher than ``max_adverse``. None when no horizon qualifies."""
    usable = [
        f
        for f in forecasts
        if f.probability_up is not None
        and f.probability_up > 0.5
        and f.expected_return is not None
        and f.expected_return > 0
        and f.risk_adjusted_return is not None
        and (f.probability_adverse is None or f.probability_adverse <= max_adverse)
    ]
    if not usable:
        return None
    return max(usable, key=lambda f: (f.risk_adjusted_return, -f.horizon))
