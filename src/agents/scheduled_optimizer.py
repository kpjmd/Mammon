"""Scheduled autonomous optimizer for continuous rebalancing.

This module provides scheduled execution of the optimizer workflow:
1. Scans protocols for current APYs
2. Generates rebalance recommendations
3. Executes profitable rebalances automatically
4. Tracks performance and gas costs

Designed for autonomous operation with configurable scheduling,
safety limits, and error recovery.
"""

from typing import Dict, List, Optional, Any, Tuple
from datetime import datetime, UTC, timedelta
from decimal import Decimal
import asyncio

from src.agents.liquidity_monitor import HeldCheck, LiquidityMonitor, MonitorConfig
from src.agents.yield_scanner import YieldScannerAgent, YieldOpportunity
from src.agents.optimizer import OptimizerAgent
from src.agents.risk_assessor import RiskAssessorAgent
from src.strategies.base_strategy import RebalanceRecommendation
from src.strategies.liquidity_policy import (
    LiquidityPolicy,
    LiquidityVerdict,
    VenueLiquidity,
    Withdrawability,
    classify_withdrawability,
)
from src.strategies.profitability_calculator import ProfitabilityCalculator
from src.blockchain.rebalance_executor import RebalanceExecutor, RebalanceExecution
from src.blockchain.wallet import WalletManager
from src.data.database import Database, BaseRepository
from src.data.models import Decision, RebalanceIntent, Transaction
from src.protocols.morpho_vault_guard import TRIP_SHARE_PRICE
from src.security.audit import AuditLogger, AuditEventType, AuditSeverity
from src.security.limits import SpendingLimits
from src.utils.logger import get_logger
from src.utils.cycle_breaker import CycleCircuitBreaker
from src.utils.heartbeat import write_heartbeat
from src.utils.alerts import get_alert_manager
from src.utils.liquidity_alerts import HeldLiquidityAlertStore

logger = get_logger(__name__)

# How often a still-unresolved exit problem is worth another alert.
EXIT_ALERT_REPEAT_SECONDS = 6 * 3600.0


class SchedulerStatus:
    """Status information for the scheduler."""

    def __init__(self):
        self.running: bool = False
        self.start_time: Optional[datetime] = None
        self.last_scan_time: Optional[datetime] = None
        self.next_scan_time: Optional[datetime] = None
        self.total_scans: int = 0
        self.total_rebalances: int = 0
        self.total_opportunities_found: int = 0
        self.total_opportunities_executed: int = 0
        self.total_opportunities_skipped: int = 0
        self.total_gas_spent_usd: Decimal = Decimal("0")
        self.errors: List[Dict[str, Any]] = []
        self.halted: bool = False  # circuit breaker tripped

    def to_dict(self) -> Dict[str, Any]:
        """Convert status to dictionary for serialization."""
        return {
            "running": self.running,
            "halted": self.halted,
            "start_time": self.start_time.isoformat() if self.start_time else None,
            "last_scan_time": (
                self.last_scan_time.isoformat() if self.last_scan_time else None
            ),
            "next_scan_time": (
                self.next_scan_time.isoformat() if self.next_scan_time else None
            ),
            "total_scans": self.total_scans,
            "total_rebalances": self.total_rebalances,
            "total_opportunities_found": self.total_opportunities_found,
            "total_opportunities_executed": self.total_opportunities_executed,
            "total_opportunities_skipped": self.total_opportunities_skipped,
            "total_gas_spent_usd": float(self.total_gas_spent_usd),
            "recent_errors": self.errors[-10:],  # Last 10 errors
        }


class ScheduledOptimizer:
    """Autonomous optimizer that runs on a schedule.

    Continuously scans for yield opportunities and executes profitable
    rebalances according to configured strategy and safety parameters.

    Attributes:
        config: Configuration dictionary
        yield_scanner: YieldScannerAgent instance
        optimizer: OptimizerAgent instance
        risk_assessor: RiskAssessor instance
        rebalance_executor: RebalanceExecutor instance
        wallet_manager: WalletManager instance
        profitability_calc: ProfitabilityCalculator instance
        audit_logger: AuditLogger instance
        database: Database instance
        status: Current scheduler status
    """

    def __init__(
        self,
        config: Dict[str, Any],
        yield_scanner: YieldScannerAgent,
        optimizer: OptimizerAgent,
        risk_assessor: RiskAssessorAgent,
        rebalance_executor: RebalanceExecutor,
        wallet_manager: WalletManager,
        profitability_calc: ProfitabilityCalculator,
        audit_logger: Optional[AuditLogger] = None,
        database: Optional[Database] = None,
        position_tracker: Optional[Any] = None,
    ):
        """Initialize the scheduled optimizer.

        Args:
            config: Configuration with scheduling parameters
            yield_scanner: YieldScannerAgent for protocol scanning
            optimizer: OptimizerAgent for generating recommendations
            risk_assessor: RiskAssessorAgent for safety checks
            rebalance_executor: RebalanceExecutor for transaction execution
            wallet_manager: WalletManager for balance tracking
            profitability_calc: ProfitabilityCalculator for ROI analysis
            audit_logger: Optional audit logger
            database: Optional database for state persistence
            position_tracker: Optional position tracker for detecting existing positions
        """
        self.config = config
        self.yield_scanner = yield_scanner
        self.optimizer = optimizer
        self.risk_assessor = risk_assessor
        self.rebalance_executor = rebalance_executor
        self.wallet_manager = wallet_manager
        self.profitability_calc = profitability_calc
        self.audit_logger = audit_logger or AuditLogger()
        self.database = database
        self.position_tracker = position_tracker

        # Scheduler configuration
        self.scan_interval_hours = config.get("scan_interval_hours", 4)
        self.max_rebalances_per_day = config.get("max_rebalances_per_day", 5)
        self.max_gas_per_day_usd = config.get("max_gas_per_day_usd", Decimal("50"))
        self.min_profit_usd = config.get("min_profit_usd", Decimal("10"))
        self.dry_run_mode = config.get("dry_run_mode", False)
        self.target_token = config.get("target_token", "USDC")
        # Reconcile the positions table from on-chain balances at the start of
        # every cycle so the rebalance read path reflects funds moved outside
        # the loop (e.g. a manual protocol exit). Post-execution reconciles run
        # regardless; this flag only governs the extra cycle-start sweep.
        self.reconcile_on_read = config.get("reconcile_on_read", True)
        # Optional hard ceiling (USD) on a single idle-capital deployment, so a
        # live run can be bounded without lowering MAX_TRANSACTION_VALUE_USD.
        # None = deploy the full idle balance (default, backward-compatible).
        # Applies to the USDC/stablecoin idle path where the token amount ≈ USD.
        _max_deploy = config.get("max_deploy_usd")
        self.max_deploy_usd: Optional[Decimal] = (
            Decimal(str(_max_deploy)) if _max_deploy is not None else None
        )
        # The limit RebalanceExecutor validates against (same config, same
        # parsing): anything larger is refused there, so idle deploys stay
        # within it instead of failing every cycle.
        self.max_transaction_usd: Decimal = SpendingLimits(config).max_transaction_usd

        # Resilience (WS3): latching circuit breaker + liveness heartbeat
        self.breaker = CycleCircuitBreaker(
            max_consecutive=config.get("circuit_breaker_consecutive_failures", 3),
            max_per_24h=config.get("circuit_breaker_max_failures_per_day", 10),
            state_file=config.get(
                "circuit_breaker_state_file", "data/circuit_breaker_state.json"
            ),
        )
        self.heartbeat_file = config.get("heartbeat_file", "data/heartbeat.json")
        self.max_wallet_balance_usd = Decimal(
            str(config.get("max_wallet_balance_usd", "2000"))
        )
        self.recovery_max_gas_usd = Decimal(
            str(config.get("recovery_max_gas_usd", "1"))
        )
        self._last_balance_alert: Optional[datetime] = None
        self._alerts = get_alert_manager()
        self._held_liquidity_alerts = HeldLiquidityAlertStore(
            config.get("liquidity_alert_state_file")
        )
        self._liquidity_monitor = LiquidityMonitor(
            MonitorConfig.from_config(config), LiquidityPolicy.from_config(config)
        )
        # Set when this cycle's Morpho emergency exit actually sent funds to
        # the wallet; reset at the start of every cycle.
        self._emergency_exit_sent = False

        # State
        self.status = SchedulerStatus()
        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        """Start the autonomous scheduler.

        Begins continuous monitoring and rebalancing according to
        configured schedule. Non-blocking - runs in background task.
        """
        if self.status.running:
            logger.warning("Scheduler already running")
            return

        logger.info(
            f"Starting ScheduledOptimizer (interval: {self.scan_interval_hours}h, "
            f"max rebalances/day: {self.max_rebalances_per_day})"
        )

        self.status.running = True
        self.status.start_time = datetime.now(UTC)
        self._stop_event.clear()

        # Start background task
        self._task = asyncio.create_task(self._run_loop())

        await self.audit_logger.log_event(
            event_type=AuditEventType.CONFIG_CHANGED,
            severity=AuditSeverity.INFO,
            message="ScheduledOptimizer started",
            metadata={
                "scan_interval_hours": self.scan_interval_hours,
                "max_rebalances_per_day": self.max_rebalances_per_day,
                "max_gas_per_day_usd": float(self.max_gas_per_day_usd),
                "dry_run_mode": self.dry_run_mode,
            },
        )

        logger.info("✅ ScheduledOptimizer started successfully")

    async def stop(self) -> None:
        """Stop the autonomous scheduler.

        Gracefully shuts down the scheduler, allowing current scan
        to complete before stopping.
        """
        if not self.status.running:
            logger.warning("Scheduler not running")
            return

        logger.info("Stopping ScheduledOptimizer...")

        self._stop_event.set()
        self.status.running = False

        # Wait for task to complete
        if self._task:
            await self._task
            self._task = None

        await self.audit_logger.log_event(
            event_type=AuditEventType.CONFIG_CHANGED,
            severity=AuditSeverity.INFO,
            message="ScheduledOptimizer stopped",
            metadata=self.status.to_dict(),
        )

        logger.info("✅ ScheduledOptimizer stopped")

    def get_status(self) -> Dict[str, Any]:
        """Get current scheduler status.

        Returns:
            Dictionary with status information
        """
        return self.status.to_dict()

    async def run_once(self) -> List[RebalanceExecution]:
        """Run a single optimization cycle manually.

        Useful for testing or manual execution.

        Returns:
            List of RebalanceExecution results
        """
        return await self._execute_optimization_cycle()

    async def _run_loop(self) -> None:
        """Main scheduler loop (runs in background task)."""
        try:
            while not self._stop_event.is_set():
                try:
                    # Calculate next scan time
                    self.status.next_scan_time = datetime.now(UTC) + timedelta(
                        hours=self.scan_interval_hours
                    )

                    # Execute optimization cycle
                    await self._execute_optimization_cycle()

                    # Update scan time (total_scans is counted per cycle)
                    self.status.last_scan_time = datetime.now(UTC)

                    # Wait for next interval (or stop signal)
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=self.scan_interval_hours * 3600,
                    )

                except asyncio.TimeoutError:
                    # Normal timeout - continue to next cycle
                    continue

                except Exception as e:
                    # Log error but continue running
                    logger.error(f"Error in scheduler loop: {e}", exc_info=True)
                    self.status.errors.append(
                        {
                            "timestamp": datetime.now(UTC).isoformat(),
                            "error": str(e),
                            "type": type(e).__name__,
                        }
                    )

                    await self.audit_logger.log_event(
                        event_type=AuditEventType.RISK_ALERT,
                        severity=AuditSeverity.ERROR,
                        message=f"Scheduler error: {e}",
                        metadata={"error": str(e), "type": type(e).__name__},
                    )

                    # Wait before retrying (5 minutes)
                    await asyncio.sleep(300)

        except asyncio.CancelledError:
            logger.info("Scheduler loop cancelled")
            raise

    async def _execute_optimization_cycle(self) -> List[RebalanceExecution]:
        """Execute one complete optimization cycle.

        Returns:
            List of RebalanceExecution results
        """

        executions: List[RebalanceExecution] = []
        # Counted here, not in _run_loop: the autonomous runner drives cycles via
        # run_once(), so a loop-only counter left the heartbeat's total_scans at 0.
        self.status.total_scans += 1
        self._emergency_exit_sent = False

        # Circuit breaker: once tripped, skip ALL action until an operator
        # resets it (scripts/resume_optimizer.py). The process stays alive so
        # the heartbeat keeps flowing and the loop can be resumed in place.
        if self.breaker.is_tripped():
            self.status.halted = True
            reason = self.breaker.trip_reason or "unknown"
            logger.critical(f"🛑 Circuit breaker TRIPPED — skipping cycle: {reason}")
            if self.breaker.needs_alert():
                await self._safe_alert(
                    "critical", "Circuit breaker tripped", reason
                )
            self._write_cycle_heartbeat(last_cycle_ok=False)
            return executions

        try:
            # Cycle-start housekeeping: surface stranded funds and balance-cap
            # breaches before doing any new work (best-effort, never fatal).
            await self._alert_stranded_intents()
            await self._check_balance_cap()

            # One protocol sweep per cycle, shared by reconcile and the
            # optimizer (each used to scan on its own, doubling every
            # protocol API/RPC call and error line).
            opportunities = await self._scan_for_cycle()
            await self._alert_vault_guards()
            # Bad-debt exit runs before reconcile/strategy and outside the
            # rebalance gates: it is a withdrawal to our own wallet.
            await self._emergency_exit_tripped_vaults()

            # 0. Reconcile the positions table with on-chain truth before the
            # read below, so decisions see funds moved outside the loop (e.g. a
            # manual protocol exit) and positions deployed in a prior cycle.
            # Skipped when the scan failed outright: no pool could be read, so
            # there is nothing to reconcile (and nothing may be closed).
            if self.reconcile_on_read and opportunities is not None:
                await self.reconcile_positions(opportunities=opportunities)

            # 1. Get current positions
            current_positions = await self._get_current_positions()
            await self._alert_held_liquidity(current_positions, opportunities)

            # 2. Get rebalance recommendations. On a failed shared scan
            # (None) the optimizer falls back to its own scan + error audit.
            recommendations = await self.optimizer.find_rebalance_opportunities(
                current_positions, opportunities=opportunities
            )
            await self._record_strategy_rejections()

            if not recommendations and self._emergency_exit_sent:
                # The runbook promises nothing is redeposited in the cycle that
                # just exited a bad-debt vault; the freed USDC deploys next cycle.
                logger.info(
                    "Skipping idle deploy this cycle: Morpho emergency exit "
                    "just ran; freed USDC deploys next cycle"
                )
                return self._cycle_succeeded(executions)

            if not recommendations:
                executions.extend(await self._deploy_idle_if_any(current_positions))
                return self._cycle_succeeded(executions)

            logger.info(f"Found {len(recommendations)} potential opportunities")
            self.status.total_opportunities_found += len(recommendations)

            # 3. Filter and execute profitable recommendations
            for i, rec in enumerate(recommendations, 1):

                # Check daily limits
                if not self._check_daily_limits():
                    logger.warning("Daily limits reached, skipping remaining opportunities")
                    self.status.total_opportunities_skipped += len(recommendations) - len(executions)
                    break

                apy_improvement = (
                    (rec.expected_apy - rec.current_apy)
                    if rec.current_apy is not None
                    else None
                )

                # A venue that cannot pay the withdrawal cannot fund the move.
                source_cash = self._venue_liquidity(
                    rec.from_protocol or "", opportunities
                ).withdrawable_usd
                if rec.from_protocol and source_cash is not None and source_cash < rec.amount:
                    reason = (
                        f"{rec.from_protocol} can only pay out ${source_cash:,.2f} "
                        f"of ${rec.amount:,.2f}"
                    )
                    logger.info(f"Skipping recommendation: {reason}")
                    self.status.total_opportunities_skipped += 1
                    await self._record_decision(
                        decision_type="rebalance",
                        rationale=reason,
                        from_protocol=rec.from_protocol,
                        to_protocol=rec.to_protocol,
                        approved=-1,
                        expected_apy_improvement=apy_improvement,
                    )
                    continue

                # Check profitability
                logger.info(f"🔍 SCAN STEP 5.{i}a: Checking profitability...")
                is_profitable, rejection_reasons = await self._is_profitable(rec)
                if not is_profitable:
                    logger.info(f"Skipping unprofitable recommendation: {rec.reason}")
                    self.status.total_opportunities_skipped += 1
                    await self._record_decision(
                        decision_type="rebalance",
                        rationale="; ".join(rejection_reasons) or "Unprofitable",
                        from_protocol=rec.from_protocol,
                        to_protocol=rec.to_protocol,
                        approved=-1,
                        expected_apy_improvement=apy_improvement,
                    )
                    continue

                # Check risk (CRITICAL always blocks, HIGH blocks unless
                # explicitly allowed via config)
                logger.info(f"🔍 SCAN STEP 5.{i}a2: Checking risk...")
                target_liquidity = self._venue_liquidity(rec.to_protocol, opportunities)
                risk_assessment = await self.risk_assessor.assess_rebalance_risk(
                    from_protocol=rec.from_protocol,
                    to_protocol=rec.to_protocol,
                    amount=rec.amount,
                    requires_swap=False,
                    target_utilization=target_liquidity.utilization,
                    target_withdrawable_usd=target_liquidity.withdrawable_usd,
                )
                if not self.risk_assessor.should_proceed(
                    risk_assessment,
                    allow_high_risk=self.config.get("allow_high_risk", False),
                ):
                    logger.warning(
                        f"Skipping recommendation blocked by risk assessment "
                        f"({risk_assessment.risk_level.value}): "
                        f"{rec.from_protocol} → {rec.to_protocol}"
                    )
                    self.status.total_opportunities_skipped += 1
                    await self._record_decision(
                        decision_type="rebalance",
                        rationale=f"Blocked by risk assessment: {risk_assessment.recommendation}",
                        from_protocol=rec.from_protocol,
                        to_protocol=rec.to_protocol,
                        approved=-1,
                        expected_apy_improvement=apy_improvement,
                        risk_score=risk_assessment.risk_score,
                    )
                    continue

                # Execute rebalance
                logger.info(f"🔍 SCAN STEP 5.{i}b: Executing rebalance: {rec.from_protocol} → {rec.to_protocol}")

                await self._record_decision(
                    decision_type="rebalance",
                    rationale=rec.reason,
                    from_protocol=rec.from_protocol,
                    to_protocol=rec.to_protocol,
                    approved=1,
                    expected_apy_improvement=apy_improvement,
                    risk_score=risk_assessment.risk_score,
                )

                try:
                    execution = await self.rebalance_executor.execute_rebalance(rec)
                    executions.append(execution)

                    if execution.success:
                        self.status.total_rebalances += 1
                        self.status.total_opportunities_executed += 1
                        self.status.total_gas_spent_usd += execution.total_gas_cost_usd

                        # Log success
                        await self.audit_logger.log_event(
                            event_type=AuditEventType.REBALANCE_EXECUTED,
                            severity=AuditSeverity.INFO,
                            message=f"Rebalance executed: {rec.from_protocol} → {rec.to_protocol}",
                            metadata={
                                "from_protocol": rec.from_protocol,
                                "to_protocol": rec.to_protocol,
                                "token": rec.token,
                                "amount": float(rec.amount),
                                "gas_cost_usd": float(execution.total_gas_cost_usd),
                            },
                        )

                        logger.info(f"✅ Rebalance successful! Gas cost: ${execution.total_gas_cost_usd}")

                        # Record the new position and close the drained source
                        # by reconciling both protocols against on-chain truth.
                        # Retry the just-funded target against RPC lag; the
                        # source is expected to have gone to 0, so never retry it.
                        await self.reconcile_positions(
                            [rec.from_protocol, rec.to_protocol],
                            expect_nonzero=[rec.to_protocol],
                            retries=3,
                        )
                    else:
                        self.status.total_opportunities_skipped += 1
                        logger.warning(f"❌ Rebalance failed: {execution.error}")

                except Exception as e:
                    logger.error(f"Error executing rebalance: {e}", exc_info=True)
                    self.status.total_opportunities_skipped += 1

            # A recommendation that never gets past the gates (say, out of a
            # frozen venue) must not keep idle USDC out of work cycle after cycle.
            if not executions and not self._emergency_exit_sent:
                executions.extend(await self._deploy_idle_if_any(current_positions))

            logger.info("=" * 80)
            logger.info(f"Cycle complete: {len(executions)} rebalances executed")
            logger.info("=" * 80)

            return self._cycle_succeeded(executions)

        except Exception as e:
            logger.error(f"Error in optimization cycle: {e}", exc_info=True)
            # Record the failure; trip and alert if this crosses the threshold.
            tripped = self.breaker.record_failure(str(e))
            if tripped:
                self.status.halted = True
                await self.audit_logger.log_event(
                    event_type=AuditEventType.CIRCUIT_BREAKER_TRIPPED,
                    severity=AuditSeverity.CRITICAL,
                    message=f"Circuit breaker tripped after cycle failure: {e}",
                    metadata={"error": str(e), "reason": self.breaker.trip_reason},
                )
                if self.breaker.needs_alert():
                    await self._safe_alert(
                        "critical",
                        "Circuit breaker tripped",
                        self.breaker.trip_reason or str(e),
                    )
            else:
                await self._safe_alert("error", "Optimization cycle failed", str(e))
            self._write_cycle_heartbeat(last_cycle_ok=False)
            raise

    async def _deploy_idle_if_any(
        self, current_positions: Dict[str, Decimal]
    ) -> List[RebalanceExecution]:
        """Deploy idle wallet capital, if there is any."""
        idle_capital = await self._get_idle_capital()
        if idle_capital:
            logger.info("💰 No rebalance this cycle, but found idle capital")
            self.status.total_opportunities_found += len(idle_capital)
            return await self._deploy_idle_capital(
                idle_capital, held_usd=sum(current_positions.values(), Decimal("0"))
            )
        if current_positions:
            logger.info(
                f"No rebalance recommended for {len(current_positions)} "
                f"position(s) and no idle capital - holding"
            )
        else:
            logger.info("No positions and no idle capital - nothing to do")
        return []

    async def _get_current_positions(self) -> Dict[str, Decimal]:
        """Get current protocol positions.

        Returns:
            Dictionary mapping protocol name to USD value
        """
        logger.info("🔍 DEBUG: _get_current_positions() called")
        logger.info(f"🔍 DEBUG: position_tracker present: {self.position_tracker is not None}")

        positions = {}

        if self.position_tracker:
            try:
                # Get active positions for the CURRENT wallet only.
                # SECURITY: without the wallet filter this loads every active
                # row regardless of address, so stale positions belonging to a
                # different/old wallet would drive rebalance decisions (and real
                # withdraw attempts) against funds this wallet does not hold.
                # See src/data/position_tracker.py get_current_positions.
                current_wallet = self.wallet_manager.address
                if not current_wallet:
                    # Fail closed: without a known wallet we must NOT fall back
                    # to loading every position (that is the bug this guards
                    # against). Treat as no positions.
                    logger.warning(
                        "No active wallet address; skipping position load to avoid "
                        "acting on positions from another wallet."
                    )
                    return {}
                logger.info(
                    f"🔍 DEBUG: Calling get_current_positions(wallet_address={current_wallet})"
                )
                active_positions = await self.position_tracker.get_current_positions(
                    wallet_address=current_wallet
                )
                logger.info(f"🔍 DEBUG: Got {len(active_positions)} active positions from database")

                # Log details of each position
                for i, pos in enumerate(active_positions):
                    logger.info(f"🔍 DEBUG: Position {i+1}: protocol={pos.protocol}, value_usd={pos.value_usd}, token={pos.token}")

                # Aggregate by protocol, restricted to target_token — a
                # non-target-token position can't be compared against
                # available_yields (which is also filtered to target_token)
                # or rebalanced by strategies that only emit target_token
                # recommendations.
                skipped = 0
                for pos in active_positions:
                    if pos.token.upper() != self.target_token.upper():
                        skipped += 1
                        continue

                    protocol = pos.protocol
                    value_usd = pos.value_usd

                    if protocol in positions:
                        positions[protocol] += value_usd
                    else:
                        positions[protocol] = value_usd

                if skipped:
                    logger.info(
                        f"Skipped {skipped} position(s) not in target token "
                        f"'{self.target_token}'"
                    )

                logger.info(f"✅ Detected {len(active_positions)} positions, aggregated to: {positions}")
                return positions

            except Exception as e:
                logger.error(f"❌ Error getting positions from tracker: {e}", exc_info=True)
                # Fall through to return empty positions

        # No position tracker or error - return empty positions
        logger.warning("⚠️  No position tracker available or error occurred")
        return {}

    async def _scan_for_cycle(self) -> Optional[List[YieldOpportunity]]:
        """Run the cycle's single protocol scan; None if it raised.

        Per-protocol failures are already absorbed by scan_all_protocols
        (those pools are simply absent), so this only guards against the
        whole sweep raising. Never fatal: callers treat None as "no shared
        scan available".
        """
        try:
            return await self.yield_scanner.scan_all_protocols()
        except Exception as e:
            logger.error(f"Cycle protocol scan failed: {e}", exc_info=True)
            return None

    async def reconcile_positions(
        self,
        protocols: Optional[List[str]] = None,
        opportunities: Optional[List[YieldOpportunity]] = None,
        expect_nonzero: Optional[List[str]] = None,
        retries: int = 0,
        retry_delay_s: float = 3.0,
    ) -> None:
        """Sync the positions table with on-chain balances for the current wallet.

        Reads each in-scope pool's on-chain balance and upserts a Position row
        for anything the wallet actually holds, then closes any previously
        tracked position the wallet no longer holds on-chain (e.g. the source
        side of a completed rebalance).

        This is the ONLY writer of the positions table on the live path, so the
        rebalance read path (`_get_current_positions`) reflects real deployed
        capital instead of a permanently empty table.

        Best-effort: any failure is logged and swallowed — a bookkeeping error
        must never fail an optimization cycle. Skipped entirely in dry-run (the
        loop must not mutate persistent state during a simulation).

        Note on RPC lag: the live executor waits on receipts + a verification
        step before reporting success, so txs are mined by the time we read
        here; but a load-balanced read-replica can still return a stale 0 for a
        just-deposited pool. In the continuous loop the next cycle's reconcile
        self-heals it, but a one-shot run has no next cycle — so callers that
        just deposited pass `expect_nonzero`/`retries` to re-read the target a
        few times before giving up. A source that still reads >0 stays active
        one extra cycle rather than being wrongly closed.

        Args:
            protocols: If given, only reconcile these protocol names (scopes the
                sweep to the protocols an execution just touched). None = all.
            opportunities: Pre-fetched scan results to reuse instead of
                re-scanning (e.g. the single opportunity just deployed to).
            expect_nonzero: Protocol names where a 0 balance read is treated as
                RPC lag (we just deposited there) and retried up to `retries`
                times. Never retry a source we expect to have gone to 0.
            retries: Extra read attempts for `expect_nonzero` pools that read 0.
            retry_delay_s: Delay between those retries.
        """
        # Dry-run and missing-tracker are hard no-ops (single chokepoint).
        if self.dry_run_mode or not self.position_tracker:
            return

        try:
            wallet = self.wallet_manager.address
            if not wallet:
                # Fail closed: without a known wallet we cannot scope reads or
                # writes to the right address. Mirrors _get_current_positions.
                logger.warning(
                    "reconcile_positions: no active wallet address; skipping."
                )
                return

            oracle = self.yield_scanner.price_oracle

            scope: Optional[set] = (
                {p for p in protocols if p} if protocols is not None else None
            )

            # Snapshot what we currently believe is active, so we can close
            # anything that has since disappeared on-chain.
            tracked = await self.position_tracker.get_current_positions(
                wallet_address=wallet
            )
            tracked_by_key: Dict[Tuple[str, str, str], Any] = {}
            for snap in tracked:
                if scope is not None and snap.protocol not in scope:
                    continue
                tracked_by_key[(snap.protocol, snap.pool_id, snap.token)] = snap

            # Enumerate in-scope pools (reuse a passed-in scan when available).
            opps = opportunities
            if opps is None:
                opps = await self.yield_scanner.scan_all_protocols()
            if scope is not None:
                opps = [o for o in opps if o.protocol in scope]

            proto_by_name = {p.name: p for p in self.yield_scanner.protocols}
            expect = {p for p in (expect_nonzero or [])}

            # `seen`: pools read with a positive balance (recorded/upserted).
            # `checked`: pools whose balance we actually READ this sweep (any
            # value). We only close tracked positions we confirmed are empty —
            # a pool absent from `checked` (transient scan/RPC failure for its
            # protocol) is left active rather than falsely closed.
            seen: set = set()
            checked: set = set()
            unsupported: set = set()
            for opp in opps:
                proto_obj = proto_by_name.get(opp.protocol)
                if proto_obj is None:
                    continue
                token = opp.tokens[0] if opp.tokens else self.target_token

                # A just-deposited target may read a stale 0 on a lagging RPC
                # replica; re-read it a few times before treating it as empty.
                # Non-expected pools (sources, cycle-start sweeps) read once.
                want_nonzero = opp.protocol in expect
                attempts = (retries + 1) if want_nonzero else 1
                balance = None
                for attempt in range(attempts):
                    try:
                        balance = await proto_obj.get_user_balance(
                            opp.pool_id, wallet
                        )
                    except NotImplementedError:
                        # Capability gap (e.g. Morpho), not a transient failure:
                        # no retry, summarized once per sweep below.
                        unsupported.add(opp.protocol)
                        balance = None
                        break
                    except Exception as e:
                        logger.warning(
                            f"reconcile_positions: failed to read balance "
                            f"{opp.protocol}/{opp.pool_id} "
                            f"(attempt {attempt + 1}/{attempts}): {e}"
                        )
                        balance = None
                    if balance and balance > 0:
                        break
                    if want_nonzero and attempt + 1 < attempts:
                        logger.info(
                            f"reconcile_positions: {opp.protocol}/{opp.pool_id} "
                            f"read {balance}; expected a balance (likely RPC "
                            f"lag), retrying in {retry_delay_s}s"
                        )
                        await asyncio.sleep(retry_delay_s)

                if balance is None:
                    # Never got a successful read — leave any tracked row alone.
                    continue
                key = (opp.protocol, opp.pool_id, token)
                checked.add(key)
                if not (balance > 0):
                    if want_nonzero:
                        logger.warning(
                            f"reconcile_positions: {opp.protocol}/{opp.pool_id} "
                            f"still 0 after {attempts} attempt(s); not recorded "
                            f"this cycle (next reconcile will retry)."
                        )
                    continue
                try:
                    price = await oracle.get_price(token)
                    value_usd = balance * price
                    await self.position_tracker.record_position(
                        wallet_address=wallet,
                        protocol=opp.protocol,
                        pool_id=opp.pool_id,
                        token=token,
                        amount=balance,
                        value_usd=value_usd,
                        current_apy=opp.apy,
                    )
                    seen.add(key)
                except Exception as e:
                    logger.warning(
                        f"reconcile_positions: failed to record "
                        f"{opp.protocol}/{opp.pool_id}: {e}"
                    )
                    continue

            if unsupported:
                logger.info(
                    f"reconcile_positions: balance reads not implemented for "
                    f"{sorted(unsupported)}; their pools were not checked"
                )

            # Close positions we CONFIRMED the wallet no longer holds on-chain
            # (read this sweep, balance 0). Close at the LAST TRACKED value (not
            # $0): funds that were rebalanced out were moved, not lost — a $0
            # close would book a bogus -100% ROI.
            for key, snap in tracked_by_key.items():
                if key in seen or key not in checked:
                    continue
                position_id = (
                    snap.metadata.get("position_id") if snap.metadata else None
                )
                if position_id is None:
                    continue
                try:
                    await self.position_tracker.close_position(
                        position_id=position_id,
                        actual_value_usd=snap.value_usd or Decimal("0"),
                    )
                except Exception as e:
                    logger.warning(
                        f"reconcile_positions: failed to close position "
                        f"{position_id} ({snap.protocol}/{snap.pool_id}): {e}"
                    )

        except Exception as e:
            logger.error(f"reconcile_positions failed: {e}", exc_info=True)

    async def _get_idle_capital(
        self, min_amount: Decimal = Decimal("10")
    ) -> Dict[str, Decimal]:
        """Detect idle stablecoins in wallet that aren't deployed to protocols.

        Args:
            min_amount: Minimum amount to consider as deployable (default $10)

        Returns:
            Dict mapping token symbol to idle amount (e.g., {"USDC": Decimal("100")})
        """
        idle_capital: Dict[str, Decimal] = {}

        try:
            # Check USDC balance (primary stablecoin on Base)
            usdc_balance = await self.wallet_manager.get_balance("usdc")

            if usdc_balance >= min_amount:
                idle_capital["USDC"] = usdc_balance
                logger.info(f"💰 Detected idle capital: {usdc_balance} USDC")
            else:
                logger.debug(f"USDC balance {usdc_balance} below minimum {min_amount}")

        except Exception as e:
            logger.error(f"Error detecting idle capital: {e}")

        return idle_capital

    async def _is_profitable(
        self, recommendation: RebalanceRecommendation
    ) -> Tuple[bool, List[str]]:
        """Check if recommendation meets profitability criteria.

        Args:
            recommendation: RebalanceRecommendation to evaluate

        Returns:
            Tuple of (is_profitable, reasons) - reasons explain the gate
            outcome (rejection reasons if unprofitable, empty if profitable)
        """
        try:
            # Calculate profitability metrics
            current_apy = recommendation.current_apy
            if current_apy is None:
                reason = (
                    f"Recommendation for {recommendation.from_protocol} → "
                    f"{recommendation.to_protocol} has no current_apy set; "
                    "treating as unprofitable rather than guessing."
                )
                logger.warning(reason)
                return False, [reason]

            # RebalanceRecommendation only carries a single `token` field, so
            # a recommendation can never represent a cross-token move. Swaps
            # are unsupported end-to-end (see RebalanceExecutor._requires_swap).
            requires_swap = False

            analysis = await self.profitability_calc.calculate_profitability(
                current_apy=current_apy,
                target_apy=recommendation.expected_apy,
                position_size_usd=recommendation.amount,
                requires_swap=requires_swap,
                swap_amount_usd=recommendation.amount,
            )

            # Check if meets profitability gates
            if not analysis.is_profitable:
                logger.info(
                    f"Unprofitable: {', '.join(analysis.rejection_reasons)}"
                )
                return False, analysis.rejection_reasons

            logger.info(
                f"✅ Profitable: ${analysis.annual_gain_usd}/year, "
                f"break-even in {analysis.break_even_days} days"
            )
            return True, []

        except Exception as e:
            logger.error(f"Error checking profitability: {e}", exc_info=True)
            return False, [f"Error checking profitability: {e}"]

    async def _is_deployment_profitable(
        self, recommendation: RebalanceRecommendation
    ) -> bool:
        """Check if deploying idle capital is profitable after gas costs.

        For new deployments, we compare expected yield vs gas cost.
        Since there's no current APY (idle capital earns 0%), any positive
        yield after gas is profitable.

        Args:
            recommendation: RebalanceRecommendation for deployment

        Returns:
            True if profitable, False otherwise
        """
        try:
            # For idle capital, current APY is 0
            analysis = await self.profitability_calc.calculate_profitability(
                current_apy=Decimal("0"),  # Idle capital earns nothing
                target_apy=recommendation.expected_apy,
                position_size_usd=recommendation.amount,
                requires_swap=False,  # Same token
                swap_amount_usd=Decimal("0"),
            )

            if not analysis.is_profitable:
                logger.info(
                    f"Deployment unprofitable: {', '.join(analysis.rejection_reasons)}"
                )
                return False

            logger.info(
                f"✅ Deployment profitable: ${analysis.annual_gain_usd}/year, "
                f"break-even in {analysis.break_even_days} days"
            )
            return True

        except Exception as e:
            logger.error(f"Error checking deployment profitability: {e}", exc_info=True)
            return False

    async def _record_decision(
        self,
        decision_type: str,
        rationale: str,
        from_protocol: Optional[str],
        to_protocol: Optional[str],
        approved: int,
        expected_apy_improvement: Optional[Decimal] = None,
        risk_score: Optional[Decimal] = None,
    ) -> None:
        """Persist an optimization decision for auditability.

        This is what makes `scripts/daily_check.py`'s gate-rejection stats
        real instead of always reporting zero. No-op if no database is
        configured (e.g. in unit tests).

        Args:
            decision_type: Category of decision (e.g. "rebalance", "idle_deployment")
            rationale: Human-readable explanation of the outcome
            from_protocol: Source protocol, if any
            to_protocol: Target protocol
            approved: 1=approved, -1=rejected, 0=pending (see Decision model)
            expected_apy_improvement: APY delta driving the decision, if known
            risk_score: Risk score from RiskAssessorAgent, if computed
        """
        if self.database is None:
            return

        try:
            async with self.database.get_session() as session:
                BaseRepository(session, Decision).create(
                    decision_type=decision_type,
                    rationale=rationale,
                    from_protocol=from_protocol,
                    to_protocol=to_protocol,
                    expected_apy_improvement=expected_apy_improvement,
                    risk_score=int(risk_score) if risk_score is not None else None,
                    approved=approved,
                )
        except Exception as e:
            logger.error(f"Failed to record decision: {e}", exc_info=True)

    async def _record_strategy_rejections(self) -> None:
        """Persist the alternatives the strategy declined, then clear them.

        Strategy-level skips (APY threshold, its own profitability check) happen
        before this class's gates, so without this a hold leaves no row in the
        decisions table. Consumed so a cycle where the strategy is never called
        (no positions) cannot re-record the previous cycle's list.
        """
        strategy = getattr(self.optimizer, "strategy", None)
        rejections = getattr(strategy, "last_rejections", None)
        if not isinstance(rejections, list) or not rejections:
            return
        pending = list(rejections)
        rejections.clear()
        for rejection in pending:
            await self._record_decision(
                decision_type="rebalance",
                rationale=rejection.reason,
                from_protocol=rejection.from_protocol,
                to_protocol=rejection.to_protocol,
                approved=-1,
                expected_apy_improvement=rejection.apy_improvement,
            )

    def _cap_deploy_amount(self, token: str, amount: Decimal) -> Decimal:
        """Bound one idle deployment by max_deploy_usd and the per-tx limit.

        `amount` is the idle token balance; on the USDC/stablecoin idle path
        that is ~1:1 with USD, so the USD ceilings apply directly. Only the
        capped slice is deployed; the remainder stays idle for a later cycle.
        """
        cap, source = self.max_transaction_usd, "per-transaction limit"
        if self.max_deploy_usd is not None and self.max_deploy_usd < cap:
            cap, source = self.max_deploy_usd, "max_deploy_usd"
        if amount <= cap:
            return amount
        logger.info(f"Capping idle {token} deployment: {amount} → {cap} ({source})")
        return cap

    async def _deploy_idle_capital(
        self, idle_capital: Dict[str, Decimal], held_usd: Decimal = Decimal("0")
    ) -> List[RebalanceExecution]:
        """Deploy idle capital to the best yield opportunity.

        Args:
            idle_capital: Dict of token -> idle amount
            held_usd: Value already deployed. Added to the deposit when sizing
                the liquidity gate, since the target may be a held venue.

        Returns:
            List of RebalanceExecution results
        """
        executions: List[RebalanceExecution] = []

        # Only deploy to protocols the strategy actually supports execution
        # for — the scanner also returns protocols like Morpho that are
        # scanned for yield comparison but whose deposit/withdraw isn't
        # implemented yet, and would fail at execution time.
        protocol_allowlist = getattr(self.optimizer.strategy, "supported_protocols", None)

        # Tokens with stranded funds get a recovery path that bypasses the
        # minimum-profit gate (idle funds earn 0%, so any positive APY is an
        # improvement; the withdraw gas is already spent). Still capped by
        # recovery_max_gas_usd and the usual daily/risk/wallet limits.
        recovery_tokens = await self._stranded_recovery_tokens()

        for token, amount in idle_capital.items():
            is_recovery = token.upper() in recovery_tokens

            amount = self._cap_deploy_amount(token, amount)
            if amount <= 0:
                logger.warning(f"Idle {token} not deployed: deployment cap is zero")
                continue

            try:
                # Find best yield for this token
                best_opportunity = await self.yield_scanner.find_best_yield(
                    token,
                    protocol_allowlist=protocol_allowlist,
                    position_usd=amount + held_usd,
                )

                if not best_opportunity:
                    logger.warning(f"No yield opportunity found for {token}")
                    continue

                logger.info(
                    f"📊 Best opportunity for {amount} {token}: "
                    f"{best_opportunity.protocol} @ {best_opportunity.apy}% APY"
                )
                # Judge the deposit on what the venue has really been paying. No
                # history means no basis for a deposit: 0% fails every gate.
                net_yield = best_opportunity.net_yield
                expected_apy = net_yield.expected_apy if net_yield else Decimal("0")

                # Check daily limits
                if not self._check_daily_limits():
                    logger.warning(
                        "Daily limits reached, skipping idle capital deployment"
                    )
                    break

                # Create deployment recommendation (from_protocol=None indicates new deposit)
                recommendation = RebalanceRecommendation(
                    from_protocol=None,  # No source - this is new capital
                    to_protocol=best_opportunity.protocol,
                    token=token,
                    amount=amount,
                    expected_apy=expected_apy,
                    reason=f"Deploy idle {token} to highest-yielding protocol",
                    confidence=80,  # High confidence for simple deployment
                )

                # Check profitability. Recovery deployments bypass the min-profit
                # gate but must still clear the recovery gas ceiling.
                if is_recovery:
                    deployable = await self._is_recovery_deployable(recommendation)
                    skip_reason = "Recovery deployment exceeds gas ceiling"
                else:
                    deployable = await self._is_deployment_profitable(recommendation)
                    skip_reason = "Unprofitable after gas costs"

                if not deployable:
                    logger.info(f"Skipping deployment - {skip_reason.lower()}")
                    self.status.total_opportunities_skipped += 1
                    await self._record_decision(
                        decision_type="idle_deployment",
                        rationale=skip_reason,
                        from_protocol=None,
                        to_protocol=best_opportunity.protocol,
                        approved=-1,
                        expected_apy_improvement=expected_apy,
                    )
                    continue

                # Check risk (CRITICAL always blocks, HIGH blocks unless
                # explicitly allowed via config)
                target_liquidity = VenueLiquidity.from_metadata(best_opportunity.metadata)
                risk_assessment = await self.risk_assessor.assess_rebalance_risk(
                    from_protocol=None,
                    to_protocol=best_opportunity.protocol,
                    amount=amount,
                    requires_swap=False,
                    target_utilization=target_liquidity.utilization,
                    target_withdrawable_usd=target_liquidity.withdrawable_usd,
                )
                if not self.risk_assessor.should_proceed(
                    risk_assessment,
                    allow_high_risk=self.config.get("allow_high_risk", False),
                ):
                    logger.warning(
                        f"Skipping deployment blocked by risk assessment "
                        f"({risk_assessment.risk_level.value}): "
                        f"{token} → {best_opportunity.protocol}"
                    )
                    self.status.total_opportunities_skipped += 1
                    await self._record_decision(
                        decision_type="idle_deployment",
                        rationale=f"Blocked by risk assessment: {risk_assessment.recommendation}",
                        from_protocol=None,
                        to_protocol=best_opportunity.protocol,
                        approved=-1,
                        expected_apy_improvement=expected_apy,
                        risk_score=risk_assessment.risk_score,
                    )
                    continue

                await self._record_decision(
                    decision_type="idle_deployment",
                    rationale=recommendation.reason,
                    from_protocol=None,
                    to_protocol=best_opportunity.protocol,
                    approved=1,
                    expected_apy_improvement=expected_apy,
                    risk_score=risk_assessment.risk_score,
                )

                # Execute deployment
                logger.info(f"🚀 Deploying {amount} {token} → {best_opportunity.protocol}")

                execution = await self.rebalance_executor.execute_rebalance(
                    recommendation
                )
                executions.append(execution)

                if execution.success:
                    self.status.total_rebalances += 1
                    self.status.total_opportunities_executed += 1
                    self.status.total_gas_spent_usd += execution.total_gas_cost_usd

                    await self.audit_logger.log_event(
                        event_type=AuditEventType.REBALANCE_EXECUTED,
                        severity=AuditSeverity.INFO,
                        message=f"Idle capital deployed: {token} → {best_opportunity.protocol}",
                        metadata={
                            "action": "idle_capital_deployment",
                            "token": token,
                            "amount": float(amount),
                            "to_protocol": best_opportunity.protocol,
                            "expected_apy": float(expected_apy),
                            "gas_cost_usd": float(execution.total_gas_cost_usd),
                        },
                    )

                    logger.info(
                        f"✅ Deployment successful! Gas: ${execution.total_gas_cost_usd}"
                    )

                    if is_recovery:
                        await self._mark_recovered(token)

                    # Record the freshly deployed position from on-chain truth.
                    # from_protocol is None here, so there is no source to close;
                    # pass the known opportunity to avoid a redundant re-scan.
                    # Retry the just-funded target against RPC read-replica lag.
                    await self.reconcile_positions(
                        [best_opportunity.protocol],
                        opportunities=[best_opportunity],
                        expect_nonzero=[best_opportunity.protocol],
                        retries=3,
                    )
                else:
                    self.status.total_opportunities_skipped += 1
                    logger.warning(f"❌ Deployment failed: {execution.error}")

            except Exception as e:
                logger.error(f"Error deploying {token}: {e}", exc_info=True)
                self.status.total_opportunities_skipped += 1

        return executions

    def _check_daily_limits(self) -> bool:
        """Check if daily limits allow more rebalances.

        Returns:
            True if within limits, False otherwise
        """
        # Reset counters if new day
        now = datetime.now(UTC)
        if self.status.start_time:
            hours_since_start = (now - self.status.start_time).total_seconds() / 3600
            if hours_since_start >= 24:
                # Reset daily counters
                self.status.start_time = now
                self.status.total_rebalances = 0
                self.status.total_gas_spent_usd = Decimal("0")

        # Check rebalance count limit
        if self.status.total_rebalances >= self.max_rebalances_per_day:
            logger.warning(
                f"Daily rebalance limit reached: {self.status.total_rebalances}/{self.max_rebalances_per_day}"
            )
            return False

        # Check gas spending limit
        if self.status.total_gas_spent_usd >= self.max_gas_per_day_usd:
            logger.warning(
                f"Daily gas limit reached: ${self.status.total_gas_spent_usd}/${self.max_gas_per_day_usd}"
            )
            return False

        return True

    # -- WS3 resilience helpers --------------------------------------------
    def _cycle_succeeded(
        self, executions: List[RebalanceExecution]
    ) -> List[RebalanceExecution]:
        """Record a clean cycle (reset breaker, heartbeat) on any success path."""
        self.breaker.record_success()
        self._write_cycle_heartbeat(last_cycle_ok=True)
        return executions

    async def _alert_vault_guards(self) -> None:
        """Alert (critical, once per distinct reason) on Morpho vault guard trips.

        The protocol layer records guard failures but holds no alerter; any
        scanned protocol exposing pop_guard_alerts() reports what still needs
        one. The response (manual exit) is time-sensitive, so this goes to the
        webhook, not just the log. Best-effort: never fails the cycle.
        """
        for proto in getattr(self.yield_scanner, "protocols", None) or []:
            pop = getattr(proto, "pop_guard_alerts", None)
            if not callable(pop):
                continue
            try:
                reasons = pop()
            except Exception as e:  # noqa: BLE001 - alerting must not break a cycle
                logger.error(f"Vault guard alert check failed: {e}")
                continue
            if not isinstance(reasons, list):
                continue
            for reason in reasons:
                await self._safe_alert(
                    "critical",
                    "Morpho vault guard tripped",
                    f"{reason}\nNew deposits are blocked. If you hold a vault "
                    f"position, exit it: stop mammon.service, run "
                    f"scripts/morpho_vault_exit.py --live, start the service "
                    f"(docs/morpho_vault.md).",
                )

    def _venue_liquidity(
        self, protocol: str, opportunities: Optional[List[YieldOpportunity]]
    ) -> VenueLiquidity:
        """This scan's liquidity for a protocol's target-token pool.

        Unknown (never assumed healthy) when the scan failed or the venue is
        missing from it. Matches the pool the optimizer reads: highest APY.
        """
        token = self.target_token.upper()
        pools = [
            opp
            for opp in opportunities or []
            if opp.protocol == protocol and token in [t.upper() for t in opp.tokens]
        ]
        if not pools:
            return VenueLiquidity()
        return max(pools, key=lambda opp: opp.apy).liquidity

    async def _alert_held_liquidity(
        self,
        positions: Dict[str, Decimal],
        opportunities: Optional[List[YieldOpportunity]],
    ) -> None:
        """Alert (critical, once per state change) on positions we could not exit.

        Covers a venue with less withdrawable than we hold and one whose
        liquidity cannot be read. Alert only: nothing is withdrawn here.
        Best-effort: never fails the cycle.
        """
        try:
            self._held_liquidity_alerts.retain(positions)
            for protocol, position_usd in positions.items():
                liquidity = self._venue_liquidity(protocol, opportunities)
                state = classify_withdrawability(liquidity, position_usd)
                if self._held_liquidity_alerts.observe(protocol, state):
                    await self._send_held_liquidity_alert(protocol, position_usd, liquidity, state)
        except Exception as e:  # noqa: BLE001 - alerting must not break a cycle
            logger.error(f"Held-position liquidity check failed: {e}", exc_info=True)

    async def _send_held_liquidity_alert(
        self,
        protocol: str,
        position_usd: Decimal,
        liquidity: VenueLiquidity,
        state: Withdrawability,
    ) -> None:
        # The protocol goes in the title: AlertManager dedupes on (level, title).
        if state is Withdrawability.UNKNOWN:
            title = f"{protocol} liquidity unknown"
            message = (
                f"Holding ${position_usd:.2f} in {protocol}, but its withdrawable "
                f"cash could not be read this cycle."
            )
        else:
            utilization = (
                f"{liquidity.utilization:.1%}" if liquidity.utilization is not None else "unknown"
            )
            title = f"{protocol} position not fully withdrawable"
            message = (
                f"Holding ${position_usd:.2f}, but only "
                f"${liquidity.withdrawable_usd or Decimal('0'):.2f} can be withdrawn "
                f"right now (utilization {utilization})."
            )
        message += " New deposits there are blocked; the position is still held."
        logger.critical(f"🚨 {title}: {message}")
        await self.audit_logger.log_event(
            event_type=AuditEventType.RISK_ALERT,
            severity=AuditSeverity.CRITICAL,
            message=f"{title}: {message}",
            metadata={
                "protocol": protocol,
                "position_usd": str(position_usd),
                "withdrawable_usd": str(liquidity.withdrawable_usd),
                "utilization": str(liquidity.utilization),
            },
        )
        await self._safe_alert("critical", title, message)

    # -- Liquidity monitor (runs between cycles) -----------------------------
    async def check_held_liquidity(self) -> bool:
        """Check held venues' exit liquidity; withdraw on an exit verdict.

        Called by the runner every few seconds and before each cycle; does
        nothing until an interval has passed. Never overlaps a cycle, because
        the runner awaits both in turn. An exit goes to our own wallet and is
        not a rebalance: the profit gates and the daily rebalance cap do not
        apply, but the monitor's own daily quota, the circuit breaker, dry run
        and the wallet's gas-price cap do. The next cycle redeploys the funds.

        Returns:
            True if a check ran, False if none was due.
        """
        if not self._liquidity_monitor.begin_if_due():
            return False
        wallet = self.wallet_manager.address
        if not wallet:
            raise ValueError("no active wallet address")
        token = self.target_token
        checks = await self._liquidity_monitor.check(
            getattr(self.yield_scanner, "protocols", None) or [],
            token,
            wallet,
            await self._monitor_price(token),
        )
        for check in checks:
            logger.info(
                f"💧 {check.protocol}: holding ${check.position_usd:.2f}, "
                f"{check.assessment.verdict.value} "
                f"(cash ${check.liquidity.withdrawable_usd or 0:,.0f}, "
                f"utilization {check.liquidity.utilization or 0:.1%})"
            )
            await self._act_on_held_check(check, token)
        await self._alert_unreadable_venues()
        return True

    async def _monitor_price(self, token: str) -> Decimal:
        try:
            return Decimal(str(await self.yield_scanner.price_oracle.get_price(token)))
        except Exception as e:
            if token.upper() != "USDC":
                raise
            # Compared with $M-scale floors, so USDC ~ $1 is close enough.
            logger.warning(f"Liquidity monitor: price read failed ({e}); using $1")
            return Decimal("1")

    async def _act_on_held_check(self, check: HeldCheck, token: str) -> None:
        verdict, reason = check.assessment.verdict, check.assessment.reason
        news = self._liquidity_monitor.state.is_news
        if verdict is LiquidityVerdict.WARN and news(f"{check.protocol}:warn"):
            await self._safe_alert(
                "warn",
                f"{check.protocol} liquidity is tightening",
                f"Holding ${check.position_usd:.2f}: {reason}. No new deposits there; "
                f"nothing is withdrawn at this level.",
            )
        if verdict is not LiquidityVerdict.EXIT:
            return
        minimum = min(self._liquidity_monitor.config.min_exit_usd, check.position_usd)
        if check.withdrawable_usd < minimum:
            # Nothing worth sending for. Shares its dedupe with the cycle's alert.
            if self._held_liquidity_alerts.observe(check.protocol, Withdrawability.SHORT):
                await self._send_held_liquidity_alert(
                    check.protocol, check.position_usd, check.liquidity, Withdrawability.SHORT
                )
            return
        if self.dry_run_mode:
            logger.warning(f"[DRY RUN] Would exit {check.protocol}: {reason}")
            return
        blocker = self._liquidity_exit_blocker()
        if blocker is None:
            await self._exit_illiquid_venue(check, token)
        elif news(f"{check.protocol}:blocked", EXIT_ALERT_REPEAT_SECONDS):
            logger.critical(f"🚨 {check.protocol} should be exited ({reason}), but {blocker}")
            await self._safe_alert(
                "critical",
                f"Withdraw from {check.protocol} now",
                f"{reason}. ${check.withdrawable_usd:.2f} of your ${check.position_usd:.2f} can "
                f"still leave, but nothing was sent: {blocker}.",
            )

    def _liquidity_exit_blocker(self) -> Optional[str]:
        """Why an automatic exit may not be sent, or None if it may."""
        monitor = self._liquidity_monitor
        if not monitor.config.auto_exit:
            return "automatic exits are off (LIQUIDITY_AUTO_EXIT)"
        if self.breaker.is_tripped():
            return "the circuit breaker is tripped"
        if not monitor.exit_quota_left():
            return (
                f"the limit of {monitor.config.max_exit_tx_per_day} automatic exits "
                f"in 24 hours is used up"
            )
        return None

    async def _exit_illiquid_venue(self, check: HeldCheck, token: str) -> None:
        """Withdraw what the venue can pay, then record, alert and reconcile."""
        monitor = self._liquidity_monitor
        logger.critical(
            f"🚨 Exiting {check.protocol} (${check.position_usd:.2f}): {check.assessment.reason}"
        )
        result: Dict[str, Any]
        try:
            result = await self.rebalance_executor.protocol_executor.exit_position(
                check.protocol, token, monitor.config.min_exit_usd
            )
        except Exception as e:  # noqa: BLE001 - alert; the next check retries
            logger.error(f"Exit from {check.protocol} failed: {e}", exc_info=True)
            result = {"success": False, "error": f"{type(e).__name__}: {e}"}
        if result.get("dry_run"):
            logger.warning(f"[DRY RUN] Would withdraw {result['amount_out']} {token}")
            return
        if result.get("tx_hash"):
            monitor.state.record_exit()
        await self._report_liquidity_exit(check, token, result)
        if result.get("tx_hash"):
            pool = YieldOpportunity(
                protocol=check.protocol,
                pool_id=check.state.pool_id,
                pool_name=check.protocol,
                apy=Decimal("0"),
                tvl=Decimal("0"),
                tokens=[token],
            )
            await self.reconcile_positions([check.protocol], opportunities=[pool])

    async def _report_liquidity_exit(
        self, check: HeldCheck, token: str, result: Dict[str, Any]
    ) -> None:
        """Decision + transaction rows, audit event and alert for one attempt."""
        tx_hash, out = result.get("tx_hash"), result.get("amount_out", Decimal("0"))
        if result.get("success"):
            title = f"Left {check.protocol}: {out:.2f} {token} is in your wallet"
            summary = f"withdrew {out} {token} (tx {tx_hash})"
            if result["remaining"] > 0:
                title = f"Withdrew {out:.2f} {token} from {check.protocol}, not all of it"
                summary += f"; {result['remaining']:.2f} {token} is still there"
        else:
            title = f"Automatic exit from {check.protocol} failed"
            summary = f"{result.get('error', 'unknown error')} (tx {tx_hash or 'none confirmed'})"
        summary = f"{check.assessment.reason}: {summary}"
        await self.audit_logger.log_event(
            event_type=AuditEventType.RISK_ALERT,
            severity=AuditSeverity.CRITICAL,
            message=f"Liquidity exit from {check.protocol}: {summary}",
            metadata={"protocol": check.protocol, "tx_hash": tx_hash, "amount_out": str(out)},
        )
        if tx_hash:
            await self._record_emergency_tx(
                token, out, result, from_protocol=check.protocol, operation="liquidity_exit"
            )
            await self._record_decision(
                decision_type="liquidity_exit",
                rationale=summary,
                from_protocol=check.protocol,
                to_protocol=None,
                approved=1,
            )
        if result.get("success"):
            message = f"{summary}. The next cycle puts it to work in a venue that passes the gates."
            await self._safe_alert("critical", title, message)
        elif self._liquidity_monitor.state.is_news(
            f"{check.protocol}:failed", EXIT_ALERT_REPEAT_SECONDS
        ):
            await self._safe_alert("critical", title, f"{summary}. The next check retries.")

    async def _alert_unreadable_venues(self) -> None:
        """Alert when a venue we hold has been unreadable for several checks."""
        unreadable = self._liquidity_monitor.persistently_unreadable()
        if not unreadable:
            return
        held = await self._get_current_positions()
        for name in unreadable:
            if name in held and self._liquidity_monitor.state.is_news(f"{name}:unreadable"):
                await self._safe_alert(
                    "critical",
                    f"Cannot check {name} liquidity",
                    f"Holding ${held[name]:.2f}, but the last checks all failed, so a "
                    f"withdrawal would not be triggered. Checks continue.",
                )

    async def _emergency_exit_tripped_vaults(self) -> None:
        """Auto-exit vaults latched by the share-price (bad-debt) tripwire.

        Only a SHARE_PRICE latch with an on-chain position triggers a
        withdrawal. An operator latch or governance drift (never latched)
        holds; an unreadable guard state alerts only, since the trip's cause
        is unknown. Not a rebalance: the per-day rebalance cap and the
        profitability/APY gates do not apply, but the wallet's gas-price cap
        and dry-run mode do. The freed USDC is idle capital for next cycle;
        the latched vault stays excluded because its scan raises. Every
        latched vault's tracked row is reconciled here because the regular
        reconcile only sees scanned pools. Best-effort: never fails a cycle.
        """
        wallet = self.wallet_manager.address
        if not wallet:
            return
        for proto in getattr(self.yield_scanner, "protocols", None) or []:
            finder = getattr(proto, "latched_vaults", None)
            if not callable(finder):
                continue
            try:
                latched = await finder(wallet)
            except Exception as e:  # noqa: BLE001 - never fail the cycle
                logger.error(f"Emergency exit: could not read latched vaults: {e}")
                continue
            if not isinstance(latched, list):
                continue
            for vault in latched:
                await self._handle_latched_vault(proto, vault)

    async def _handle_latched_vault(self, proto: Any, vault: Any) -> None:
        spec = vault.spec
        if vault.position > 0:
            await self._act_on_latched_position(proto, vault)
        await self.reconcile_positions(
            [proto.name], opportunities=[self._latched_vault_opportunity(proto, spec)]
        )

    async def _act_on_latched_position(self, proto: Any, vault: Any) -> None:
        spec = vault.spec
        if vault.kind is None:
            if proto.guard_store.should_alert_exit(spec.address, "unreadable"):
                await self._safe_alert(
                    "critical",
                    "Morpho vault auto-exit suppressed",
                    f"{vault.reason}\n{vault.position} {spec.token} still in {spec.label}. "
                    f"Trip cause unknown, so no automatic exit. Inspect the state "
                    f"file; exit manually with scripts/morpho_vault_exit.py --live.",
                )
        elif vault.kind == TRIP_SHARE_PRICE:
            await self._emergency_exit_vault(proto, vault)
        else:
            logger.info(f"{spec.label} latched ({vault.kind}); holding, no auto-exit")

    @staticmethod
    def _latched_vault_opportunity(proto: Any, spec: Any) -> YieldOpportunity:
        """A pool entry for reconcile: the latched vault is absent from scans."""
        return YieldOpportunity(
            protocol=proto.name,
            pool_id=spec.pool_id,
            pool_name=spec.label,
            apy=Decimal("0"),  # latched: earns nothing we would act on
            tvl=Decimal("0"),
            tokens=[spec.token],
        )

    async def _emergency_exit_vault(self, proto: Any, vault: Any) -> None:
        """Withdraw min(position, liquidity) from a bad-debt-latched vault."""
        spec = vault.spec
        executor = self.rebalance_executor.protocol_executor
        if self.dry_run_mode and getattr(executor, "dry_run_mode", False) is not True:
            logger.warning(f"[DRY RUN] Would auto-exit {vault.position} {spec.token} from {spec.label}")
            return
        logger.critical(
            f"🚨 Auto-exiting {vault.position} {spec.token} from {spec.label}: {vault.reason}"
        )
        try:
            result = await executor.execute_withdraw(
                "Morpho", spec.token, vault.position, emergency=True
            )
        except Exception as e:  # noqa: BLE001 - alert and retry next cycle
            logger.error(f"Emergency exit from {spec.label} failed: {e}", exc_info=True)
            result = {"success": False, "error": str(e)}
        if result.get("dry_run"):
            logger.warning(
                f"[DRY RUN] Would auto-exit {result.get('amount_out')} {spec.token} "
                f"from {spec.label} ({result.get('mode')})"
            )
            return
        await self._report_emergency_exit(proto, vault, result)

    async def _report_emergency_exit(self, proto: Any, vault: Any, result: Dict[str, Any]) -> None:
        """Decision + transaction rows, audit event and (deduped) alert."""
        spec = vault.spec
        tx_hash = result.get("tx_hash")
        out = result.get("amount_out", Decimal("0"))
        remaining = result.get("remaining", vault.position)
        if result.get("success"):
            outcome = f"exited:{tx_hash}" if not remaining else f"partial:{tx_hash}"
            summary = f"withdrew {out} {spec.token} (tx {tx_hash})"
            if remaining:
                summary += f"; {remaining} {spec.token} still stuck, retrying next cycle"
        elif tx_hash:
            outcome, summary = "reverted", f"withdraw tx {tx_hash} reverted; retrying next cycle"
        else:
            error = result.get("error", "unknown error")
            outcome, summary = f"failed:{error}", f"no withdrawal ({error}); retrying next cycle"

        await self.audit_logger.log_event(
            event_type=AuditEventType.RISK_ALERT,
            severity=AuditSeverity.CRITICAL,
            message=f"Morpho vault emergency exit: {summary}",
            metadata={"vault": spec.address, "reason": vault.reason, **{
                k: str(v) for k, v in result.items() if k in ("tx_hash", "amount_out", "remaining", "mode")
            }},
        )
        # Successful withdrawals carry their tx hash, so each is a new outcome;
        # a repeating no-liquidity / failure / revert alerts only once.
        new_outcome = proto.guard_store.should_alert_exit(spec.address, outcome)
        if tx_hash and result.get("success"):
            self._emergency_exit_sent = True  # funds reached the wallet
        if tx_hash:
            await self._record_emergency_tx(spec.token, out, result)
        if tx_hash or new_outcome:
            await self._record_decision(
                decision_type="emergency_exit",
                rationale=f"{vault.reason} | {summary}",
                from_protocol=proto.name,
                to_protocol=None,
                approved=1,
            )
        if new_outcome:
            await self._safe_alert("critical", "Morpho vault emergency exit", f"{spec.label}: {summary}")

    async def _record_emergency_tx(
        self,
        token: str,
        amount: Decimal,
        result: Dict[str, Any],
        from_protocol: str = "Morpho",
        operation: str = "emergency_exit",
    ) -> None:
        if self.database is None:
            return
        try:
            async with self.database.get_session() as session:
                BaseRepository(session, Transaction).create(
                    tx_hash=result["tx_hash"],
                    from_protocol=from_protocol,
                    to_protocol=None,
                    operation=operation,
                    token=token,
                    amount=amount,
                    gas_used=result.get("gas_used"),
                    status="completed" if result.get("success") else "failed",
                    error_message=result.get("error"),
                    completed_at=datetime.now(UTC),
                )
        except Exception as e:  # noqa: BLE001 - bookkeeping must not fail the exit
            logger.error(f"Failed to record emergency exit transaction: {e}", exc_info=True)

    async def _safe_alert(self, level: str, title: str, message: str) -> None:
        """Fire an alert without ever letting it break the caller."""
        try:
            await getattr(self._alerts, level)(title, message)
        except Exception as e:
            logger.error(f"Alert dispatch failed: {e}")

    def _write_cycle_heartbeat(self, last_cycle_ok: bool) -> None:
        """Write the liveness heartbeat for this cycle (best-effort)."""
        write_heartbeat(
            self.heartbeat_file,
            last_cycle_ok=last_cycle_ok,
            total_scans=self.status.total_scans,
            breaker_tripped=self.breaker.is_tripped(),
        )

    async def _check_balance_cap(self) -> None:
        """Warn (once per 24h) if portfolio value exceeds the hot-wallet cap.

        Detection only — this does not block deposits (that would fight the idle-
        capital deployer). The alert prompts moving excess to cold storage.
        """
        try:
            idle = await self._get_idle_capital()
            positions = await self._get_current_positions()
            portfolio_usd = sum(idle.values(), Decimal("0")) + sum(
                positions.values(), Decimal("0")
            )
            if portfolio_usd <= self.max_wallet_balance_usd:
                return

            now = datetime.now(UTC)
            if (
                self._last_balance_alert is not None
                and (now - self._last_balance_alert) < timedelta(hours=24)
            ):
                return
            self._last_balance_alert = now

            msg = (
                f"Portfolio ${portfolio_usd:.2f} exceeds hot-wallet cap "
                f"${self.max_wallet_balance_usd:.2f} — move excess to cold storage"
            )
            logger.warning(f"⚠️  {msg}")
            await self.audit_logger.log_event(
                event_type=AuditEventType.RISK_ALERT,
                severity=AuditSeverity.WARNING,
                message=msg,
                metadata={
                    "portfolio_usd": float(portfolio_usd),
                    "cap_usd": float(self.max_wallet_balance_usd),
                },
            )
            await self._safe_alert("warn", "Hot-wallet balance cap exceeded", msg)
        except Exception as e:
            logger.error(f"Balance-cap check failed: {e}")

    async def _get_stranded_intents(self) -> List[RebalanceIntent]:
        """Return intents left in 'stranded' state (withdraw-ok/deposit-failed)."""
        if self.database is None:
            return []
        try:
            async with self.database.get_session() as session:
                return (
                    session.query(RebalanceIntent)
                    .filter(RebalanceIntent.status == "stranded")
                    .all()
                )
        except Exception as e:
            logger.error(f"Failed to query stranded intents: {e}")
            return []

    async def _alert_stranded_intents(self) -> None:
        """Alert (once each) on any stranded funds detected at cycle start."""
        stranded = await self._get_stranded_intents()
        for intent in stranded:
            if intent.alerted_at is not None:
                continue
            msg = (
                f"Stranded funds: withdrew {intent.amount} {intent.token} from "
                f"{intent.from_protocol}, deposit to {intent.to_protocol} failed"
            )
            logger.critical(f"🚨 {msg}")
            await self.audit_logger.log_event(
                event_type=AuditEventType.FUNDS_STRANDED,
                severity=AuditSeverity.CRITICAL,
                message=msg,
                metadata={"intent_id": intent.id, "token": intent.token},
            )
            await self._safe_alert("critical", "Stranded funds detected", msg)
            # Stamp alerted_at so we don't re-alert every cycle.
            try:
                async with self.database.get_session() as session:
                    BaseRepository(session, RebalanceIntent).update(
                        intent.id, alerted_at=datetime.utcnow()
                    )
            except Exception as e:
                logger.error(f"Failed to stamp stranded-intent alert: {e}")

    async def _stranded_recovery_tokens(self) -> set:
        """Token symbols with stranded funds awaiting re-deployment."""
        return {i.token.upper() for i in await self._get_stranded_intents()}

    async def _is_recovery_deployable(
        self, recommendation: RebalanceRecommendation
    ) -> bool:
        """Recovery gate: deploy stranded funds if APY>0 and gas within ceiling.

        Bypasses the minimum-annual-gain gate (which would reject re-deploying a
        small stranded balance forever), but still enforces a gas ceiling so
        recovery never costs more than recovery_max_gas_usd.
        """
        try:
            if recommendation.expected_apy <= 0:
                return False
            analysis = await self.profitability_calc.calculate_profitability(
                current_apy=Decimal("0"),
                target_apy=recommendation.expected_apy,
                position_size_usd=recommendation.amount,
                requires_swap=False,
                swap_amount_usd=Decimal("0"),
            )
            if analysis.costs.total_cost > self.recovery_max_gas_usd:
                logger.warning(
                    f"Recovery gas ${analysis.costs.total_cost} exceeds ceiling "
                    f"${self.recovery_max_gas_usd}"
                )
                return False
            return True
        except Exception as e:
            logger.error(f"Recovery deployability check failed: {e}")
            return False

    async def _mark_recovered(self, token: str) -> None:
        """Mark stranded intents for a token as recovered after re-deployment."""
        if self.database is None:
            return
        try:
            async with self.database.get_session() as session:
                repo = BaseRepository(session, RebalanceIntent)
                stranded = (
                    session.query(RebalanceIntent)
                    .filter(
                        RebalanceIntent.status == "stranded",
                        RebalanceIntent.token == token,
                    )
                    .all()
                )
                for intent in stranded:
                    repo.update(intent.id, status="recovered")
            await self.audit_logger.log_event(
                event_type=AuditEventType.FUNDS_RECOVERED,
                severity=AuditSeverity.INFO,
                message=f"Stranded {token} funds re-deployed",
                metadata={"token": token, "count": len(stranded)},
            )
        except Exception as e:
            logger.error(f"Failed to mark {token} recovered: {e}")
