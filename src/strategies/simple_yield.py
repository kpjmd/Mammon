"""Single-venue strategy: hold the best-ranked venue, move when it pays.

Strategy Logic:
1. Find the best-scoring venue (see net_yield.py; plain APY if unscored)
2. Require its score to beat the current venue's by min_apy_improvement
3. Require the move to pay for its gas out of the APY we expect to earn
   (uses ProfitabilityCalculator)
"""

from typing import Any, Collection, Dict, List, Mapping, Optional
from decimal import Decimal
from src.strategies.base_strategy import (
    BaseStrategy,
    RebalanceRecommendation,
    RejectedAlternative,
)
from src.strategies.profitability_calculator import ProfitabilityCalculator
from src.utils.logger import get_logger

logger = get_logger(__name__)


class SimpleYieldStrategy(BaseStrategy):
    """Simple strategy that keeps everything in the best-ranked venue.

    Moves capital to the best-ranked venue after validating
    profitability via ProfitabilityCalculator.

    Attributes:
        profitability_calc: ProfitabilityCalculator instance
        min_apy_improvement: Minimum APY improvement threshold (default: 0.5%)
        min_rebalance_amount: Minimum position size to rebalance (default: $100)
    """

    def __init__(
        self,
        config: Dict[str, Any],
        profitability_calc: Optional[ProfitabilityCalculator] = None,
    ) -> None:
        """Initialize simple yield strategy.

        Args:
            config: Strategy configuration
            profitability_calc: Optional ProfitabilityCalculator instance
        """
        super().__init__("SimpleYield", config)

        # Initialize profitability calculator
        self.profitability_calc = profitability_calc or ProfitabilityCalculator()

        # Strategy thresholds
        self.min_apy_improvement = config.get(
            "min_apy_improvement", Decimal("0.5")
        )  # 0.5% minimum
        self.min_rebalance_amount = config.get(
            "min_rebalance_amount", Decimal("100")
        )  # $100 minimum

        # Single-token scope: current_positions/available_yields passed in
        # are expected to already be filtered to this token (see
        # OptimizerAgent.target_token / ScheduledOptimizer.target_token).
        self.target_token = config.get("target_token", "USDC")

        # Protocol whitelist (only fully implemented protocols)
        # Executable venues: "Aave V3", "Moonwell", "Morpho" (allowlisted vault).
        # Override via SUPPORTED_PROTOCOLS (wired by the runner's config).
        self.supported_protocols = config.get(
            "supported_protocols",
            ["Aave V3", "Moonwell"]  # Venues validated live end to end
        )

        logger.info(
            f"SimpleYieldStrategy initialized: "
            f"min_apy_improvement={self.min_apy_improvement}%, "
            f"min_rebalance_amount=${self.min_rebalance_amount}, "
            f"supported_protocols={self.supported_protocols}"
        )

    async def analyze_opportunities(
        self,
        current_positions: Dict[str, Decimal],
        available_yields: Dict[str, Decimal],
        blocked_targets: Collection[str] = (),
        scores: Optional[Mapping[str, Decimal]] = None,
    ) -> List[RebalanceRecommendation]:
        """Find the best alternative for each current position.

        A move must win twice: on score, which ranks venues, and on expected
        APY, which has to earn back the gas. The utilization penalty inside the
        score is a preference rather than income, so on its own it never
        justifies paying for a move.

        Args:
            current_positions: Current positions (protocol->amount in USD)
            available_yields: Expected yields (protocol->apy as percentage)
            blocked_targets: Held protocols that must not receive funds
            scores: Ranking scores (protocol->percentage); None ranks by yield

        Returns:
            List of profitable rebalance recommendations
        """
        logger.info("🔍 DEBUG: SimpleYieldStrategy.analyze_opportunities() called")
        logger.info(f"🔍 DEBUG: current_positions = {current_positions}")
        logger.info(f"🔍 DEBUG: available_yields keys = {list(available_yields.keys())}")
        logger.info(f"🔍 DEBUG: available_yields = {available_yields}")

        recommendations = []
        self.last_rejections = []
        ranking = available_yields if scores is None else scores
        targets = {
            protocol: ranking[protocol]
            for protocol in available_yields
            if protocol in self.supported_protocols and protocol not in blocked_targets
        }

        logger.info(
            f"Analyzing {len(current_positions)} positions against "
            f"{len(available_yields)} available yields"
        )

        # For each current position, find best alternative
        for current_protocol, position_amount in current_positions.items():
            logger.info(f"🔍 DEBUG: Analyzing position: {current_protocol} = ${position_amount}")
            # Skip positions below minimum
            if position_amount < self.min_rebalance_amount:
                logger.info(
                    f"Skipping {current_protocol}: position ${position_amount:.2f} "
                    f"below minimum ${self.min_rebalance_amount}"
                )
                continue

            if current_protocol not in available_yields:
                # No yield data for the venue we hold (its scan failed or it
                # was excluded, e.g. a tripped Morpho vault guard). Reading
                # that as 0% would recommend an exit on every scan blip, so
                # hold and leave a trace instead.
                self._hold_without_yield(current_protocol, targets, available_yields)
                continue

            current_apy = available_yields[current_protocol]
            logger.info(f"🔍 DEBUG: Current protocol '{current_protocol}' APY lookup: {current_apy}%")

            # Find best alternative (highest score that's not current protocol)
            best_protocol = None
            current_score = best_score = ranking[current_protocol]
            for protocol, score in targets.items():
                if protocol != current_protocol and score > best_score:
                    best_protocol, best_score = protocol, score

            # No better option found
            if best_protocol is None:
                logger.info(
                    f"🔍 DEBUG: No better option found - {current_protocol} already optimal at {current_apy}% APY"
                )
                continue

            best_apy = available_yields[best_protocol]
            apy_improvement = best_apy - current_apy
            logger.info(
                f"🔍 DEBUG: Best alternative: {best_protocol} @ {best_apy}% (score {best_score})"
            )

            # Check improvement threshold
            score_improvement = best_score - current_score
            if score_improvement < self.min_apy_improvement:
                reason = (
                    f"Strategy: APY improvement {score_improvement:.4f}% below "
                    f"threshold {self.min_apy_improvement}%"
                )
                logger.info(f"Skipping {current_protocol} → {best_protocol}: {reason}")
                self.last_rejections.append(
                    RejectedAlternative(
                        current_protocol, best_protocol, current_apy, best_apy, reason
                    )
                )
                continue

            # Validate profitability
            profitability = await self.profitability_calc.calculate_profitability(
                current_apy=current_apy,
                target_apy=best_apy,
                position_size_usd=position_amount,
                requires_swap=False,  # Assume same token for simplicity
            )

            if profitability.is_profitable:
                # Create recommendation
                recommendation = RebalanceRecommendation(
                    from_protocol=current_protocol,
                    to_protocol=best_protocol,
                    token=self.target_token,
                    amount=position_amount,
                    expected_apy=best_apy,
                    current_apy=current_apy,
                    reason=(
                        f"APY improvement: {current_apy}% → {best_apy}% "
                        f"(+{apy_improvement}%). "
                        f"Net gain: ${profitability.net_gain_first_year:.2f}/year, "
                        f"break-even: {profitability.break_even_days} days"
                    ),
                    confidence=self._calculate_confidence(profitability),
                )
                recommendations.append(recommendation)

                logger.info(
                    f"✅ RECOMMEND: {current_protocol} → {best_protocol} "
                    f"(${position_amount:,.0f} @ {best_apy}% APY)"
                )
            else:
                reasons = "; ".join(profitability.rejection_reasons) or "unprofitable"
                logger.info(
                    f"❌ UNPROFITABLE: {current_protocol} → {best_protocol} - {reasons}"
                )
                self.last_rejections.append(
                    RejectedAlternative(
                        current_protocol,
                        best_protocol,
                        current_apy,
                        best_apy,
                        f"Strategy: unprofitable — {reasons}",
                    )
                )

        logger.info(f"Generated {len(recommendations)} recommendations")
        return recommendations

    def _hold_without_yield(
        self,
        current_protocol: str,
        targets: Dict[str, Decimal],
        available_yields: Mapping[str, Decimal],
    ) -> None:
        """Hold a position whose venue reported no yield this cycle."""
        alternatives = [p for p in targets if p != current_protocol]
        reason = (
            f"Strategy: holding {current_protocol} — no yield data this cycle "
            f"(scan failed, venue excluded or no 72h history); not treating it as 0% APY"
        )
        logger.info(reason)
        if not alternatives:
            return
        best = max(alternatives, key=lambda p: targets[p])
        self.last_rejections.append(
            RejectedAlternative(current_protocol, best, None, available_yields[best], reason)
        )

    def calculate_optimal_allocation(
        self,
        total_capital: Decimal,
        opportunities: Dict[str, Decimal],
    ) -> Dict[str, Decimal]:
        """Allocate all capital to the best-ranked venue (simple greedy approach).

        SimpleYieldStrategy puts everything in the single best opportunity.

        Args:
            total_capital: Total capital to allocate (USD)
            opportunities: Ranking of the venues (protocol->score or apy)

        Returns:
            Dict mapping protocol to allocation amount
        """
        if not opportunities:
            logger.warning("No opportunities available for allocation")
            return {}

        # Find highest APY
        best_protocol = max(opportunities, key=opportunities.get)
        best_score = opportunities[best_protocol]

        allocation = {best_protocol: total_capital}

        logger.info(
            f"Optimal allocation: 100% to {best_protocol} "
            f"(${total_capital:,.0f}, score {best_score})"
        )

        return allocation

    def should_rebalance(
        self,
        current_apy: Decimal,
        target_apy: Decimal,
        gas_cost: Decimal,
        amount: Decimal,
    ) -> bool:
        """Check if APY improvement justifies costs (uses ProfitabilityCalculator).

        This is a simpler sync wrapper around profitability validation.

        Args:
            current_apy: Current position APY
            target_apy: Target position APY
            gas_cost: Estimated gas cost in USD
            amount: Amount to rebalance

        Returns:
            True if rebalancing is profitable
        """
        # Check basic thresholds first (quick filters)
        apy_improvement = target_apy - current_apy

        if apy_improvement < self.min_apy_improvement:
            logger.debug(
                f"APY improvement {apy_improvement}% below threshold "
                f"{self.min_apy_improvement}%"
            )
            return False

        if amount < self.min_rebalance_amount:
            logger.debug(
                f"Amount ${amount:.2f} below minimum ${self.min_rebalance_amount}"
            )
            return False

        # Simple profitability check: annual gain > gas cost
        annual_gain = amount * (apy_improvement / Decimal(100))

        if annual_gain < gas_cost:
            logger.debug(
                f"Annual gain ${annual_gain:.2f} < gas cost ${gas_cost:.2f}"
            )
            return False

        logger.info(
            f"✅ Rebalance profitable: {current_apy}% → {target_apy}% "
            f"(${amount:,.0f}, gain: ${annual_gain:.2f}/yr, cost: ${gas_cost:.2f})"
        )
        return True

    def _calculate_confidence(self, profitability) -> int:
        """Calculate confidence score based on profitability metrics.

        Higher confidence for:
        - Higher net gain
        - Faster break-even
        - Higher ROI

        Args:
            profitability: MoveProfitability result

        Returns:
            Confidence score 0-100
        """
        # Base confidence: 60
        confidence = 60

        # Bonus for high net gain (+0-20 points)
        if profitability.net_gain_first_year > 100:
            confidence += min(20, int(profitability.net_gain_first_year / 10))

        # Bonus for fast break-even (+0-10 points)
        if profitability.break_even_days <= 7:
            confidence += 10
        elif profitability.break_even_days <= 14:
            confidence += 5

        # Bonus for high ROI (+0-10 points)
        if profitability.roi_on_costs > 1000:  # 10x ROI
            confidence += 10
        elif profitability.roi_on_costs > 500:  # 5x ROI
            confidence += 5

        return min(100, confidence)
