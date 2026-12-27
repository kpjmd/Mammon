"""Liquidity gates for lending venues (pure decisions, no I/O).

APY says what a venue pays; it says nothing about whether the money can leave.
A drained market is the worst case: utilization pins at 100%+, which pushes the
quoted supply APY to its maximum exactly when nothing can be withdrawn (Moonwell
USDC, 2026-08-27). So liquidity is a gate applied before ranking, never a term
to be traded off against yield.

Two measures, because each misses something alone: utilization read a normal 84%
just before the Moonwell drain, while an absolute cash floor says nothing about
a large market whose buffer is about to run out.

Adapters publish both under the same pool-metadata keys:
- ``withdrawable_usd``: underlying that could leave the venue right now, in USD.
- ``utilization``: fraction of deposits that could not (may exceed 1).

Anything missing or unparsable is unknown, and unknown is never eligible for a
deposit (fail closed). It is also never a reason to exit: hold and alert.
"""

from collections.abc import Mapping
from dataclasses import dataclass, fields
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Dict, List, Optional

WITHDRAWABLE_KEY = "withdrawable_usd"
UTILIZATION_KEY = "utilization"
CONFIG_PREFIX = "liquidity_"


def _non_negative_decimal(value: Any) -> Optional[Decimal]:
    """Parse a finite, non-negative number; None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float, str)):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number >= 0 else None


@dataclass(frozen=True)
class VenueLiquidity:
    """A venue's exit liquidity as read this scan; None = unreadable."""

    withdrawable_usd: Optional[Decimal] = None
    utilization: Optional[Decimal] = None

    @classmethod
    def from_metadata(cls, metadata: Any) -> "VenueLiquidity":
        if not isinstance(metadata, Mapping):
            return cls()
        return cls(
            withdrawable_usd=_non_negative_decimal(metadata.get(WITHDRAWABLE_KEY)),
            utilization=_non_negative_decimal(metadata.get(UTILIZATION_KEY)),
        )

    @property
    def is_known(self) -> bool:
        return self.withdrawable_usd is not None and self.utilization is not None


class LiquidityVerdict(Enum):
    """What a held venue's liquidity calls for."""

    OK = "ok"
    WARN = "warn"  # no new deposits
    EXIT = "exit"  # withdraw while it is still possible
    UNKNOWN = "unknown"  # unreadable: hold and alert


class Withdrawability(Enum):
    """Whether a held position could leave in full right now."""

    FULL = "full"
    SHORT = "short"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class EntryCheck:
    """Whether a venue may receive a deposit, and why not."""

    eligible: bool
    reason: str = ""


@dataclass(frozen=True)
class HeldAssessment:
    """Verdict on a held venue. Feed the streak into the next check."""

    verdict: LiquidityVerdict
    reason: str
    high_utilization_streak: int


def classify_withdrawability(liquidity: VenueLiquidity, position_usd: Decimal) -> Withdrawability:
    """Compare a held position with what the venue could pay out now."""
    if liquidity.withdrawable_usd is not None and liquidity.withdrawable_usd < position_usd:
        return Withdrawability.SHORT
    return Withdrawability.FULL if liquidity.is_known else Withdrawability.UNKNOWN


@dataclass(frozen=True)
class LiquidityPolicy:
    """Entry and exit thresholds. Config keys are the field names, prefixed
    with ``liquidity_`` (e.g. ``liquidity_enter_max_utilization``)."""

    enter_max_utilization: Decimal = Decimal("0.92")  # exclusive; also the warn line
    enter_min_withdrawable_usd: Decimal = Decimal("5000000")
    enter_position_multiple: Decimal = Decimal("1000")
    exit_min_withdrawable_usd: Decimal = Decimal("1000000")
    exit_position_multiple: Decimal = Decimal("100")
    exit_utilization: Decimal = Decimal("0.95")
    exit_consecutive_checks: int = 2

    def __post_init__(self) -> None:
        for field in fields(self):
            if _non_negative_decimal(getattr(self, field.name)) is None:
                raise ValueError(f"Liquidity policy: invalid {field.name}")
        if not 0 < self.enter_max_utilization <= self.exit_utilization <= 1:
            raise ValueError(
                "Liquidity policy: need 0 < enter_max_utilization <= exit_utilization <= 1"
            )
        if self.exit_consecutive_checks < 1:
            raise ValueError("Liquidity policy: exit_consecutive_checks must be >= 1")
        # A venue good enough to enter must not already qualify for an exit.
        if (
            self.enter_min_withdrawable_usd < self.exit_min_withdrawable_usd
            or self.enter_position_multiple < self.exit_position_multiple
        ):
            raise ValueError("Liquidity policy: entry floors must be >= exit floors")

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "LiquidityPolicy":
        """Build from a config dict; absent keys keep their defaults."""
        overrides: Dict[str, Any] = {}
        for field in fields(cls):
            value = config.get(CONFIG_PREFIX + field.name)
            if value is None:
                continue
            is_count = field.name == "exit_consecutive_checks"
            overrides[field.name] = int(value) if is_count else Decimal(str(value))
        return cls(**overrides)

    def check_entry(self, liquidity: VenueLiquidity, position_usd: Decimal) -> EntryCheck:
        """May the venue receive a deposit that leaves `position_usd` in it?"""
        if liquidity.withdrawable_usd is None or liquidity.utilization is None:
            return EntryCheck(False, "liquidity data missing or unreadable")
        reasons: List[str] = []
        if liquidity.utilization >= self.enter_max_utilization:
            reasons.append(
                f"utilization {liquidity.utilization:.2%} >= {self.enter_max_utilization:.2%}"
            )
        floor = max(self.enter_min_withdrawable_usd, self.enter_position_multiple * position_usd)
        if liquidity.withdrawable_usd < floor:
            reasons.append(f"withdrawable ${liquidity.withdrawable_usd:,.0f} < ${floor:,.0f}")
        return EntryCheck(not reasons, "; ".join(reasons))

    def assess_held(
        self,
        liquidity: VenueLiquidity,
        position_usd: Decimal,
        high_utilization_streak: int = 0,
    ) -> HeldAssessment:
        """Judge a venue we hold.

        Args:
            liquidity: This check's reading.
            position_usd: Our position in the venue.
            high_utilization_streak: The streak returned by the previous check.
                An unreadable check leaves it unchanged: it is not a recovery.
        """
        if liquidity.withdrawable_usd is None or liquidity.utilization is None:
            return HeldAssessment(
                LiquidityVerdict.UNKNOWN,
                "liquidity data missing or unreadable",
                high_utilization_streak,
            )
        streak = high_utilization_streak + 1 if liquidity.utilization >= self.exit_utilization else 0
        floor = max(self.exit_min_withdrawable_usd, self.exit_position_multiple * position_usd)
        if liquidity.withdrawable_usd < floor:
            return HeldAssessment(
                LiquidityVerdict.EXIT,
                f"withdrawable ${liquidity.withdrawable_usd:,.0f} < ${floor:,.0f}",
                streak,
            )
        if streak >= self.exit_consecutive_checks:
            return HeldAssessment(
                LiquidityVerdict.EXIT,
                f"utilization {liquidity.utilization:.2%} >= {self.exit_utilization:.2%} "
                f"on {streak} consecutive checks",
                streak,
            )
        if liquidity.utilization >= self.enter_max_utilization:
            return HeldAssessment(
                LiquidityVerdict.WARN,
                f"utilization {liquidity.utilization:.2%} >= {self.enter_max_utilization:.2%}",
                streak,
            )
        return HeldAssessment(LiquidityVerdict.OK, "", streak)
