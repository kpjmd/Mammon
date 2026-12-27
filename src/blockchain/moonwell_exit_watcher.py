"""Watch an illiquid Moonwell market and redeem our position as cash appears.

A market at 100% utilization cannot pay withdrawals, but repayments and new
deposits put cash back for seconds at a time. This polls the market's cash and
redeems min(position, cash) whenever at least `min_redeem` is there.

It can only move funds from our own position to our own wallet. Every redeem is
simulated first, the total gas spend is capped by a budget persisted across
restarts, and it stops once the position is gone.
"""

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional

from sqlalchemy.orm import Session

from src.blockchain.protocol_action_executor import ProtocolActionExecutor
from src.data.database import BaseRepository, Database
from src.data.models import Decision, Transaction
from src.utils.alerts import AlertManager
from src.utils.logger import get_logger

logger = get_logger(__name__)

PROTOCOL = "Moonwell"
DUST = Decimal("0.01")
OPERATION = "moonwell_exit"


class WatcherStateError(Exception):
    """The persisted state is unreadable, so the gas budget is unknown."""


class WatcherOutcome(Enum):
    """Why the watcher stopped."""

    POSITION_CLOSED = "position closed"
    GAS_BUDGET_SPENT = "gas budget spent"


@dataclass(frozen=True)
class WatcherConfig:
    """Tunables for the exit watcher."""

    token: str = "USDC"
    min_redeem: Decimal = Decimal("1")
    poll_seconds: float = 2.0
    position_refresh_seconds: float = 600.0
    max_total_gas_eth: Decimal = Decimal("0.0006")
    max_backoff_seconds: float = 60.0
    alert_after_errors: int = 20
    state_file: str = "data/moonwell_exit_watcher.json"


class WatcherState:
    """Gas spent and amount redeemed so far, persisted across restarts.

    An unreadable file raises instead of resetting, since a silent reset would
    also reset the gas budget.
    """

    def __init__(self, path: str) -> None:
        self._path = Path(path)
        self.gas_spent_wei = 0
        self.redeemed = Decimal(0)
        if self._path.exists():
            try:
                raw = json.loads(self._path.read_text())
                self.gas_spent_wei = int(raw["gas_spent_wei"])
                self.redeemed = Decimal(raw["redeemed"])
            except (ValueError, KeyError, TypeError, ArithmeticError) as e:
                raise WatcherStateError(f"Unreadable watcher state {self._path}: {e}") from e

    def add(self, gas_wei: int, redeemed: Decimal) -> None:
        """Record one transaction's cost and proceeds."""
        self.gas_spent_wei += gas_wei
        self.redeemed += redeemed
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"gas_spent_wei": self.gas_spent_wei, "redeemed": str(self.redeemed)})
        )
        tmp.replace(self._path)

    @property
    def gas_spent_eth(self) -> Decimal:
        return Decimal(self.gas_spent_wei) / Decimal(10**18)


class MoonwellExitWatcher:
    """Polls market cash and redeems our position piece by piece."""

    def __init__(
        self,
        executor: ProtocolActionExecutor,
        read_cash: Callable[[], Decimal],
        read_position: Callable[[], Decimal],
        config: WatcherConfig,
        alerts: AlertManager,
        database: Optional[Database] = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._executor = executor
        self._read_cash = read_cash
        self._read_position = read_position
        self._config = config
        self._alerts = alerts
        self._database = database
        self._sleep = sleep
        self._clock = clock
        self.state = WatcherState(config.state_file)
        self._position = Decimal(0)
        self._position_read_at: Optional[float] = None
        self._last_dry_run_cash: Optional[Decimal] = None
        self._errors = 0

    async def run(self) -> WatcherOutcome:
        """Poll until the position is closed or the gas budget is spent."""
        while True:
            try:
                outcome = await self.step()
                self._errors = 0
            except Exception as e:  # noqa: BLE001 - RPC/send failures: back off, retry
                await self._handle_error(e)
                continue
            if outcome is not None:
                await self._alerts.critical(
                    f"Moonwell exit watcher stopped: {outcome.value}", self._summary()
                )
                return outcome
            await self._sleep(self._config.poll_seconds)

    async def step(self) -> Optional[WatcherOutcome]:
        """One poll. Returns an outcome when the watcher should stop."""
        self._refresh_position()
        if self._position < DUST:
            return WatcherOutcome.POSITION_CLOSED
        if self.state.gas_spent_eth >= self._config.max_total_gas_eth:
            return WatcherOutcome.GAS_BUDGET_SPENT

        cash = self._read_cash()
        if cash < min(self._config.min_redeem, self._position):
            self._last_dry_run_cash = None
            return None
        if cash == self._last_dry_run_cash:
            return None  # dry run already reported this window

        seen_at = self._clock()
        logger.info(f"Moonwell cash available: {cash} {self._config.token}")
        result = await self._executor.redeem_available_moonwell(
            self._config.token, self._config.min_redeem
        )
        elapsed = self._clock() - seen_at
        if result.get("dry_run"):
            self._last_dry_run_cash = cash
            logger.info(f"[DRY RUN] Would redeem {result['amount_out']} after {elapsed:.1f}s")
        elif result.get("tx_hash"):
            await self._record(result, elapsed)
        else:
            logger.info(f"Missed after {elapsed:.1f}s: {result.get('error')}")
        return None

    def _refresh_position(self) -> None:
        now = self._clock()
        if (
            self._position_read_at is None
            or now - self._position_read_at >= self._config.position_refresh_seconds
        ):
            self._position = self._read_position()
            self._position_read_at = now

    async def _record(self, result: Dict[str, Any], elapsed: float) -> None:
        """Account for a transaction that reached the chain, redeemed or not."""
        amount: Decimal = result["amount_out"]
        self.state.add(int(result.get("gas_cost_wei", 0)), amount)
        # Trust the event-derived remainder: a read right after the redeem can
        # come from an RPC replica that has not seen it yet.
        self._position = result["remaining"]
        self._position_read_at = self._clock()
        await self._persist(result)
        token = self._config.token
        if result["success"]:
            await self._alerts.critical(
                f"Moonwell exit: redeemed {amount:.2f} {token}",
                f"tx {result['tx_hash']} after {elapsed:.1f}s. {self._summary()}",
            )
        else:
            logger.warning(f"Redeem lost the race: {result.get('error')}")

    def _summary(self) -> str:
        return (
            f"{self._position:.2f} {self._config.token} left in Moonwell, "
            f"{self.state.redeemed:.2f} redeemed in total, "
            f"{self.state.gas_spent_eth:.6f} ETH gas used."
        )

    async def _persist(self, result: Dict[str, Any]) -> None:
        """Write transaction and decision rows; never blocks the exit."""
        if self._database is None:
            return
        session: Session
        try:
            async with self._database.get_session() as session:
                BaseRepository(session, Transaction).create(
                    tx_hash=result["tx_hash"],
                    from_protocol=PROTOCOL,
                    to_protocol=None,
                    operation=OPERATION,
                    token=self._config.token,
                    amount=result["amount_out"],
                    gas_used=result.get("gas_used"),
                    status="completed" if result["success"] else "failed",
                    error_message=result.get("error"),
                    completed_at=datetime.now(timezone.utc),
                )
                BaseRepository(session, Decision).create(
                    decision_type=OPERATION,
                    rationale=f"Illiquid market, redeemed available cash. {self._summary()}",
                    from_protocol=PROTOCOL,
                    to_protocol=None,
                    approved=1,
                )
        except Exception as e:  # noqa: BLE001 - bookkeeping must not stop the exit
            logger.error(f"Failed to record Moonwell exit: {e}", exc_info=True)

    async def _handle_error(self, error: Exception) -> None:
        self._errors += 1
        delay = min(
            self._config.poll_seconds * 2 ** min(self._errors, 10),
            self._config.max_backoff_seconds,
        )
        logger.warning(f"Watcher error #{self._errors}, retrying in {delay:.0f}s: {error}")
        if self._errors == self._config.alert_after_errors:
            await self._alerts.error(
                "Moonwell exit watcher is failing",
                f"{self._errors} errors in a row. Latest: {type(error).__name__}",
            )
        await self._sleep(delay)
