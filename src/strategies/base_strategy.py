"""Abstract base class for yield optimization strategies.

This module defines the interface that all yield strategies must implement.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Collection, Dict, List, Mapping, Optional
from decimal import Decimal


class RebalanceRecommendation:
    """Represents a rebalancing recommendation.

    Attributes:
        from_protocol: Source protocol (None for new allocation)
        to_protocol: Target protocol
        token: Token to rebalance
        amount: Amount to move
        expected_apy: Expected APY in target
        reason: Human-readable explanation
        confidence: Confidence score (0-100)
    """

    def __init__(
        self,
        from_protocol: str | None,
        to_protocol: str,
        token: str,
        amount: Decimal,
        expected_apy: Decimal,
        reason: str,
        confidence: int,
        current_apy: Decimal | None = None,
    ) -> None:
        """Initialize a rebalance recommendation.

        Args:
            from_protocol: Source protocol or None
            to_protocol: Target protocol
            token: Token symbol
            amount: Amount to rebalance
            expected_apy: Expected APY
            reason: Explanation
            confidence: Confidence (0-100)
            current_apy: Current APY (optional, for tracking)
        """
        self.from_protocol = from_protocol
        self.to_protocol = to_protocol
        self.token = token
        self.amount = amount
        self.expected_apy = expected_apy
        self.reason = reason
        self.confidence = confidence
        self.current_apy = current_apy


@dataclass(frozen=True)
class RejectedAlternative:
    """A better-yielding alternative the strategy saw but declined to recommend.

    Surfaced so the caller can persist it as a rejected decision: without it, a
    hold driven by the strategy's own thresholds leaves no trace in the ledger.
    """

    from_protocol: str
    to_protocol: str
    current_apy: Optional[Decimal]  # None: current venue had no yield data
    target_apy: Decimal
    reason: str

    @property
    def apy_improvement(self) -> Optional[Decimal]:
        if self.current_apy is None:
            return None
        return self.target_apy - self.current_apy


class BaseStrategy(ABC):
    """Abstract base class for yield optimization strategies.

    All strategies must inherit from this class and implement
    the abstract methods for consistent behavior.

    Attributes:
        name: Strategy name
        config: Strategy configuration
    """

    def __init__(self, name: str, config: Dict[str, Any]) -> None:
        """Initialize the strategy.

        Args:
            name: Strategy name
            config: Strategy configuration
        """
        self.name = name
        self.config = config
        # Filled by analyze_opportunities(); consumed (and cleared) by the caller.
        self.last_rejections: List[RejectedAlternative] = []

    @abstractmethod
    async def analyze_opportunities(
        self,
        current_positions: Dict[str, Decimal],
        available_yields: Dict[str, Decimal],
        blocked_targets: Collection[str] = (),
        scores: Optional[Mapping[str, Decimal]] = None,
    ) -> List[RebalanceRecommendation]:
        """Analyze yield opportunities and generate recommendations.

        Args:
            current_positions: Current positions (protocol->amount)
            available_yields: What each protocol is expected to earn
                (protocol->apy). Gas is weighed against this.
            blocked_targets: Held protocols listed only for their current APY;
                never recommend moving funds into them (liquidity gate)
            scores: How the protocols rank (src/strategies/net_yield.py).
                None ranks by available_yields.

        Returns:
            List of rebalance recommendations
        """
        pass

    @abstractmethod
    def calculate_optimal_allocation(
        self,
        total_capital: Decimal,
        opportunities: Dict[str, Decimal],
    ) -> Dict[str, Decimal]:
        """Calculate optimal capital allocation across opportunities.

        Args:
            total_capital: Total capital to allocate
            opportunities: Available opportunities (protocol->apy)

        Returns:
            Dict mapping protocol to allocation amount
        """
        pass

    @abstractmethod
    def should_rebalance(
        self,
        current_apy: Decimal,
        target_apy: Decimal,
        gas_cost: Decimal,
        amount: Decimal,
    ) -> bool:
        """Determine if rebalancing is worthwhile.

        Args:
            current_apy: Current position APY
            target_apy: Target position APY
            gas_cost: Estimated gas cost in USD
            amount: Amount to rebalance

        Returns:
            True if rebalancing is recommended
        """
        pass
