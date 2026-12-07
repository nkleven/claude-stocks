"""The initial strategy set. Each strategy is a deterministic rule set whose
parameters come only from config/trading.yaml (hashed into every signal)."""

from backend.strategies.library.breakout import BreakoutStrategy
from backend.strategies.library.ma_crossover import MovingAverageCrossoverStrategy
from backend.strategies.library.mean_reversion import MeanReversionStrategy
from backend.strategies.library.momentum import MomentumStrategy
from backend.strategies.library.pullback import PullbackStrategy
from backend.strategies.library.relative_strength import RelativeStrengthStrategy
from backend.strategies.library.trend_following import TrendFollowingStrategy
from backend.strategies.library.volume import VolumeStrategy

__all__ = [
    "BreakoutStrategy",
    "MeanReversionStrategy",
    "MomentumStrategy",
    "MovingAverageCrossoverStrategy",
    "PullbackStrategy",
    "RelativeStrengthStrategy",
    "TrendFollowingStrategy",
    "VolumeStrategy",
]
