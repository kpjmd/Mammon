"""Risk-adjusted net yield: how lending venues are ranked (pure, no I/O).

    expected APY = min(spot, 72h realized) + 50% of reward APY
    score        = expected APY - utilization penalty

The score picks between venues that already passed the liquidity gate
(liquidity_policy.py). It never replaces the gate: a high enough yield must not
buy its way past an illiquid market.

The two numbers are kept apart on purpose. The penalty is a preference, not
income, so gas is only ever weighed against the expected APY.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from src.strategies.liquidity_policy import VenueLiquidity

REALIZED_APY_KEY = "realized_apy"
REWARD_APY_KEY = "reward_apy"


def _finite(value: Any) -> Optional[Decimal]:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float, str)):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


@dataclass(frozen=True)
class NetYield:
    """A venue's yield as MAMMON judges it, in percent."""

    expected_apy: Decimal
    penalty: Decimal

    @property
    def score(self) -> Decimal:
        return self.expected_apy - self.penalty


@dataclass(frozen=True)
class NetYieldPolicy:
    """Weights of the score. The penalty is a straight line through two points."""

    reward_weight: Decimal = Decimal("0.5")
    penalty_from: Decimal = Decimal("0.85")
    penalty_full_at: Decimal = Decimal("0.92")
    penalty_points: Decimal = Decimal("3")

    def __post_init__(self) -> None:
        if not 0 <= self.penalty_from < self.penalty_full_at:
            raise ValueError("Net yield: need 0 <= penalty_from < penalty_full_at")
        if not 0 <= self.reward_weight <= 1 or self.penalty_points < 0:
            raise ValueError("Net yield: need 0 <= reward_weight <= 1 and penalty_points >= 0")

    def penalty(self, utilization: Decimal) -> Decimal:
        """Points off for a tight market; keeps growing past penalty_full_at."""
        excess = max(utilization - self.penalty_from, Decimal(0))
        return self.penalty_points * excess / (self.penalty_full_at - self.penalty_from)

    def assess(self, spot_apy: Decimal, metadata: Any) -> Optional[NetYield]:
        """Judge a scanned venue; None if its history or utilization is unknown."""
        if not isinstance(metadata, Mapping):
            return None
        spot = _finite(spot_apy)
        realized = _finite(metadata.get(REALIZED_APY_KEY))
        utilization = VenueLiquidity.from_metadata(metadata).utilization
        if spot is None or realized is None or utilization is None:
            return None
        reward = max(_finite(metadata.get(REWARD_APY_KEY)) or Decimal(0), Decimal(0))
        return NetYield(min(spot, realized) + self.reward_weight * reward, self.penalty(utilization))
