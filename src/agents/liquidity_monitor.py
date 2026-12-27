"""Fast check of the lending venues we hold, between optimization cycles.

A cycle runs every two hours; Moonwell went from healthy to empty in one
(2026-08-27). This reads only the venues that hold our funds, every few
minutes, and applies the exit rules of LiquidityPolicy.

This module reads, judges and remembers; ScheduledOptimizer acts on the result.
Each venue's position is read from chain on every check, so funds moved outside
the loop are covered and a repeated check can never withdraw twice.
"""

import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from src.protocols.base import HeldVenueState
from src.strategies.liquidity_policy import (
    HeldAssessment,
    LiquidityPolicy,
    LiquidityVerdict,
    VenueLiquidity,
)
from src.utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_STATE_FILE = "data/liquidity_monitor.json"
DAY_SECONDS = 86400.0
# Unreadable checks in a row before alerting: one RPC blip is not news.
UNREADABLE_CHECKS_BEFORE_ALERT = 3


@dataclass(frozen=True)
class MonitorConfig:
    """Tunables. Keys in the shared config dict are named in `from_config`."""

    auto_exit: bool = False
    interval_seconds: float = 300.0
    min_exit_usd: Decimal = Decimal("5")
    max_exit_tx_per_day: int = 6
    state_file: Optional[str] = None

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "MonitorConfig":
        return cls(
            # Identity check: a stray truthy value must not enable sending.
            auto_exit=config.get("liquidity_auto_exit") is True,
            interval_seconds=float(config.get("liquidity_monitor_interval_seconds", 300)),
            min_exit_usd=Decimal(str(config.get("liquidity_exit_min_usd", 5))),
            max_exit_tx_per_day=int(config.get("liquidity_exit_max_tx_per_day", 6)),
            state_file=config.get("liquidity_monitor_state_file"),
        )


class MonitorState:
    """Recent exit transactions and alerts, persisted across restarts.

    An unreadable file starts clean: that allows at most one more day's quota of
    withdrawals to our own wallet, while refusing to exit could cost the position.
    """

    def __init__(self, path: Optional[str], clock: Callable[[], float]) -> None:
        self._path = Path(path or DEFAULT_STATE_FILE)
        self._clock = clock
        self._exit_times: List[float] = []
        self._alerted: Dict[str, float] = {}
        try:
            if self._path.exists():
                raw = json.loads(self._path.read_text())
                self._exit_times = [float(t) for t in raw["exit_times"]]
                self._alerted = {str(k): float(v) for k, v in raw["alerted"].items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            logger.error(f"Unreadable liquidity monitor state, starting clean: {e}")
            self._exit_times, self._alerted = [], {}

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"exit_times": self._exit_times, "alerted": self._alerted}))
            tmp.replace(self._path)
        except OSError as e:  # the in-memory copy still limits this process
            logger.error(f"Failed to persist liquidity monitor state: {e}")

    def exits_last_day(self) -> int:
        cutoff = self._clock() - DAY_SECONDS
        self._exit_times = [t for t in self._exit_times if t > cutoff]
        return len(self._exit_times)

    def record_exit(self) -> None:
        self._exit_times.append(self._clock())
        self._save()

    def is_news(self, key: str, repeat_seconds: float = DAY_SECONDS) -> bool:
        """True (and remembered) if `key` was not alerted within the window."""
        now = self._clock()
        last = self._alerted.get(key)
        if last is not None and 0 <= now - last < repeat_seconds:
            return False
        self._alerted[key] = now
        self._save()
        return True


@dataclass(frozen=True)
class HeldCheck:
    """One held venue as seen by one check."""

    protocol: str
    state: HeldVenueState
    position_usd: Decimal
    liquidity: VenueLiquidity
    assessment: HeldAssessment

    @property
    def withdrawable_usd(self) -> Decimal:
        """How much of our position could leave right now."""
        return min(self.liquidity.withdrawable_usd or Decimal(0), self.position_usd)


class LiquidityMonitor:
    """Reads held venues and judges them; keeps the streaks between checks."""

    def __init__(
        self,
        config: MonitorConfig,
        policy: LiquidityPolicy,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.policy = policy
        self.state = MonitorState(config.state_file, wall_clock)
        self._clock = clock
        self._last_check: Optional[float] = None
        self._streaks: Dict[str, int] = {}
        self._unreadable: Dict[str, int] = {}

    def begin_if_due(self) -> bool:
        """Start a check if an interval has passed since the last one started.

        Checks closer together than that would make "two checks in a row" mean
        two reads of the same moment.
        """
        now = self._clock()
        if self._last_check is not None and now - self._last_check < self.config.interval_seconds:
            return False
        self._last_check = now
        return True

    async def check(
        self, protocols: Iterable[Any], token: str, wallet: str, price: Decimal
    ) -> List[HeldCheck]:
        """Judge every venue that holds at least `min_exit_usd` of our funds."""
        found: List[HeldCheck] = []
        for protocol in protocols:
            reader = getattr(protocol, "read_held_state", None)
            if not callable(reader):
                continue
            check = await self._check_one(protocol.name, reader, token, wallet, price)
            if check is not None:
                found.append(check)
        return found

    async def _check_one(
        self, name: str, reader: Callable[..., Any], token: str, wallet: str, price: Decimal
    ) -> Optional[HeldCheck]:
        try:
            state: HeldVenueState = await reader(token, wallet)
        except Exception as e:  # noqa: BLE001 - one venue must not hide the others
            self._unreadable[name] = self._unreadable.get(name, 0) + 1
            logger.warning(
                f"Liquidity monitor: {name} unreadable "
                f"({self._unreadable[name]} in a row): {type(e).__name__}: {e}"
            )
            return None
        position_usd = state.position * price
        if position_usd < self.config.min_exit_usd:
            self._streaks.pop(name, None)
            self._unreadable.pop(name, None)
            return None
        liquidity = VenueLiquidity(
            withdrawable_usd=None if state.withdrawable is None else state.withdrawable * price,
            utilization=state.utilization,
        )
        assessment = self.policy.assess_held(liquidity, position_usd, self._streaks.get(name, 0))
        self._streaks[name] = assessment.high_utilization_streak
        if assessment.verdict is LiquidityVerdict.UNKNOWN:
            self._unreadable[name] = self._unreadable.get(name, 0) + 1
        else:
            self._unreadable.pop(name, None)
        return HeldCheck(name, state, position_usd, liquidity, assessment)

    def persistently_unreadable(self) -> List[str]:
        """Venues whose last few checks all failed, position or liquidity."""
        return [n for n, c in self._unreadable.items() if c >= UNREADABLE_CHECKS_BEFORE_ALERT]

    def exit_quota_left(self) -> bool:
        return self.state.exits_last_day() < self.config.max_exit_tx_per_day
