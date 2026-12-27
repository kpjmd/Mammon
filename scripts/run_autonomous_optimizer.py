#!/usr/bin/env python3
"""Run 24-hour autonomous optimizer test.

This script runs the MAMMON optimizer in autonomous mode for 24 hours,
scanning for yield opportunities and executing profitable rebalances.

Sprint 3 Competitive Moat: Demonstrates full autonomous operation with:
- Position tracking with predicted vs actual ROI
- Performance metrics and 4-gate validation
- Safe limits on gas and rebalance frequency

Usage:
    poetry run python scripts/run_autonomous_optimizer.py
    poetry run python scripts/run_autonomous_optimizer.py --duration 1  # 1 hour test
    poetry run python scripts/run_autonomous_optimizer.py --dry-run  # No real transactions
"""

import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

import asyncio
import argparse
from dataclasses import fields
import signal
from datetime import datetime, UTC, timedelta
from decimal import Decimal
from typing import Dict, Any, Optional
import json

from src.agents.yield_scanner import YieldScannerAgent
from src.agents.optimizer import OptimizerAgent
from src.agents.risk_assessor import RiskAssessorAgent
from src.agents.scheduled_optimizer import ScheduledOptimizer
from src.blockchain.wallet import WalletManager
from src.blockchain.rebalance_executor import RebalanceExecutor, RebalanceExecution
from src.blockchain.protocol_action_executor import ProtocolActionExecutor
from src.blockchain.gas_estimator import GasEstimator
from src.data.oracles import create_price_oracle
from src.data.database import Database
from src.data.position_tracker import PositionTracker
from src.data.performance_tracker import PerformanceTracker
from src.strategies.liquidity_policy import CONFIG_PREFIX, LiquidityPolicy
from src.strategies.profitability_calculator import ProfitabilityCalculator
from src.strategies.simple_yield import SimpleYieldStrategy
from src.security.audit import AuditLogger
from src.utils.config import get_settings
from src.utils.logger import get_logger, setup_logging
from src.utils.heartbeat import write_heartbeat
from src.utils.alerts import get_alert_manager

logger = get_logger(__name__)

# Watchdog configuration
SCAN_CYCLE_TIMEOUT_SECONDS = 600  # 10 minutes max per scan cycle
SCAN_CYCLE_WARNING_SECONDS = 300  # Warn if scan takes >5 minutes
LIQUIDITY_CHECK_TIMEOUT_SECONDS = 240
LIQUIDITY_CHECK_FAILURES_BEFORE_ALERT = 3


class AutonomousRunner:
    """Manages the 24-hour autonomous optimizer run."""

    def __init__(
        self,
        duration_hours: float = 24.0,
        scan_interval_hours: float = 2.0,
        max_rebalances_per_day: int = 6,
        max_gas_per_day_usd: Decimal = Decimal("10"),
        dry_run: Optional[bool] = None,
        max_deploy_usd: Optional[Decimal] = None,
    ):
        """Initialize the autonomous runner.

        Args:
            duration_hours: Total run duration in hours
            scan_interval_hours: Hours between scans
            max_rebalances_per_day: Maximum rebalances allowed per day
            max_gas_per_day_usd: Maximum gas spend per day in USD
            dry_run: If True, simulate transactions only. If None, read from .env DRY_RUN_MODE
            max_deploy_usd: Optional per-deployment USD ceiling on idle-capital
                deployment. None deploys the full idle balance.
        """
        self.duration_hours = duration_hours
        self.scan_interval_hours = scan_interval_hours
        self.max_rebalances_per_day = max_rebalances_per_day
        self.max_gas_per_day_usd = max_gas_per_day_usd
        self.max_deploy_usd = max_deploy_usd

        # Load settings first to get .env DRY_RUN_MODE
        self.settings = get_settings()

        # If dry_run not explicitly set via CLI, read from .env
        if dry_run is None:
            self.dry_run = self.settings.dry_run_mode
            logger.info(f"📋 DRY_RUN mode from .env: {self.dry_run}")
        else:
            self.dry_run = dry_run
            if dry_run != self.settings.dry_run_mode:
                logger.warning(
                    f"⚠️  CLI dry_run={dry_run} OVERRIDES .env DRY_RUN_MODE={self.settings.dry_run_mode}"
                )
        self.scheduler: Optional[ScheduledOptimizer] = None
        self.running = False
        self.start_time: Optional[datetime] = None
        self.end_time: Optional[datetime] = None

        # Metrics
        self.total_scans = 0
        self.total_rebalances = 0
        self.total_gas_spent_usd = Decimal("0")
        self.opportunities_found = 0
        self.opportunities_executed = 0
        self.opportunities_skipped = 0
        self.errors: list = []
        self._liquidity_check_failures = 0

    def _build_config(self) -> Dict[str, Any]:
        """Build the config dict shared by every component.

        Extracted from ``initialize()`` so the wiring can be unit-tested without
        constructing the wallet/network stack. In particular the per-day
        rebalance/gas rails MUST appear here (see the note below), so a
        regression test asserts on this dict directly.
        """
        return {
            "network": self.settings.network,
            # Custody selection (WS7). Without these keys WalletManager falls
            # back to config.get("use_local_wallet", True) and the CDP MPC path
            # is unreachable no matter what the environment says.
            "use_local_wallet": self.settings.use_local_wallet,
            "wallet_seed": self.settings.wallet_seed,
            "cdp_api_key": self.settings.cdp_api_key,
            "cdp_api_secret": self.settings.cdp_api_secret,
            "cdp_wallet_secret": self.settings.cdp_wallet_secret,
            "cdp_account_name": self.settings.cdp_account_name,
            "cdp_expected_address": self.settings.cdp_expected_address,
            "read_only": False,
            "dry_run_mode": self.dry_run,
            "use_mock_data": False,
            "chainlink_enabled": True,
            "max_transaction_value_usd": self.settings.max_transaction_value_usd,
            "daily_spending_limit_usd": self.settings.daily_spending_limit_usd,
            # Per-day churn/gas rails. These MUST reach the scheduler:
            # ScheduledOptimizer._check_daily_limits() is the authoritative
            # per-day gate (rolling 24h reset, skips rather than terminating).
            # Without these keys it silently falls back to 5/day + $50/day gas,
            # making the operator's --max-rebalances / --max-gas dead.
            "max_rebalances_per_day": self.max_rebalances_per_day,
            "max_gas_per_day_usd": self.max_gas_per_day_usd,
            # Live wallet safety latch + balance cap (WS2 hardening)
            "wallet_auto_pause": self.settings.wallet_auto_pause,
            "max_wallet_balance_usd": self.settings.max_wallet_balance_usd,
            # Circuit breaker + stranded-funds recovery (WS3 hardening)
            "circuit_breaker_consecutive_failures": self.settings.circuit_breaker_consecutive_failures,
            "circuit_breaker_max_failures_per_day": self.settings.circuit_breaker_max_failures_per_day,
            "recovery_max_gas_usd": float(self.settings.recovery_max_gas_usd),
            # Fees the wallet really bids. max_priority_fee_gwei is a ceiling, so a
            # leftover high value in .env cannot raise what a transaction costs.
            "priority_fee_gwei": min(
                self.settings.priority_fee_gwei, self.settings.max_priority_fee_gwei
            ),
            "exit_priority_fee_gwei": min(
                self.settings.exit_priority_fee_gwei, self.settings.max_priority_fee_gwei
            ),
            "max_gas_price_gwei": self.settings.max_gas_price_gwei,
            "min_apy_improvement": float(self.settings.min_apy_improvement),
            "min_rebalance_amount": self.settings.min_rebalance_amount,
            "min_profit_usd": float(self.settings.min_profit_usd),
            "max_break_even_days": self.settings.max_break_even_days,
            "max_cost_pct": float(self.settings.max_cost_pct),
            # Protocol scanning settings (Phase 4 Sprint 3)
            "morpho_max_markets": self.settings.morpho_max_markets,
            "aerodrome_max_pools": self.settings.aerodrome_max_pools,
            "supported_tokens": self.settings.supported_tokens,
            # Tradeable venues (strategy + idle-deploy allowlist). Default is
            # Aave V3 + Moonwell; "Morpho" (allowlisted vault) is opt-in via
            # SUPPORTED_PROTOCOLS so merging never changes live behavior.
            "supported_protocols": self.settings.supported_protocols_list,
            # Morpho vault guard bounds (scan + pre-deposit re-check).
            "morpho_vault_min_timelock_seconds": self.settings.morpho_vault_min_timelock_seconds,
            "morpho_vault_max_fee": self.settings.morpho_vault_max_fee,
            # Liquidity gates (deposit eligibility before APY ranking).
            **{
                key: getattr(self.settings, key)
                for key in (CONFIG_PREFIX + f.name for f in fields(LiquidityPolicy))
            },
            # Fast monitor of held venues, between cycles.
            "liquidity_auto_exit": self.settings.liquidity_auto_exit,
            "liquidity_monitor_interval_seconds": self.settings.liquidity_monitor_interval_seconds,
            "liquidity_exit_min_usd": self.settings.liquidity_exit_min_usd,
            "liquidity_exit_max_tx_per_day": self.settings.liquidity_exit_max_tx_per_day,
            # BitQuery integration settings (Phase 4 Sprint 4)
            "aerodrome_use_bitquery": self.settings.aerodrome_use_bitquery,
            "bitquery_api_key": self.settings.bitquery_api_key,
            "aerodrome_min_tvl_usd": self.settings.aerodrome_min_tvl_usd,
            "aerodrome_min_volume_24h": self.settings.aerodrome_min_volume_24h,
            "aerodrome_token_whitelist": self.settings.aerodrome_token_whitelist,
            # Optional per-deployment USD ceiling for idle capital (bounds a
            # live test without touching MAX_TRANSACTION_VALUE_USD).
            "max_deploy_usd": self.max_deploy_usd,
        }

    async def initialize(self) -> None:
        """Initialize all components for autonomous operation."""
        logger.info("🚀 START: Autonomous optimizer initialization starting")
        print_header("MAMMON - Autonomous Optimizer Initialization")

        # Build config
        logger.info("⚙️  STEP 1: Building configuration")
        config = self._build_config()
        logger.info("✅ STEP 1: Configuration built successfully")

        print(f"Network: {config['network']}")
        if self.dry_run:
            print(f"🔒 DRY RUN MODE: Transactions will be simulated only")
        else:
            print("=" * 70)
            print("⚠️  LIVE MODE: REAL TRANSACTIONS WILL BE EXECUTED ON BLOCKCHAIN! ⚠️")
            print("=" * 70)
        print(f"Duration: {self.duration_hours} hours")
        print(f"Scan Interval: {self.scan_interval_hours} hours")
        print(f"Max Rebalances/Day: {self.max_rebalances_per_day}")
        print(f"Max Gas/Day: ${self.max_gas_per_day_usd}")
        if self.max_deploy_usd is not None:
            print(f"Max Deploy/Deployment: ${self.max_deploy_usd}")

        # Initialize components
        print("\nInitializing components...")

        # Price oracle
        logger.info("⚙️  STEP 2: Creating shared price oracle")
        if config["chainlink_enabled"]:
            oracle = create_price_oracle(
                "chainlink",
                network=config["network"],
                price_network=getattr(self.settings, "chainlink_price_network", "base-mainnet"),
                cache_ttl_seconds=getattr(self.settings, "chainlink_cache_ttl_seconds", 300),
                max_staleness_seconds=getattr(self.settings, "chainlink_max_staleness_seconds", 3600),
                fallback_to_mock=getattr(self.settings, "chainlink_fallback_to_mock", True),
            )
        else:
            oracle = create_price_oracle("mock")
        logger.info("✅ STEP 2: Price oracle created successfully")
        print("  ✅ Price oracle")

        # Wallet
        logger.info("⚙️  STEP 3: Initializing wallet manager")
        wallet = WalletManager(config=config, price_oracle=oracle)
        logger.info("⚙️  STEP 3a: Calling wallet.initialize()")
        await wallet.initialize()
        logger.info(f"✅ STEP 3: Wallet initialized successfully: {wallet.address}")
        print(f"  ✅ Wallet: {wallet.address}")

        # Database
        logger.info("⚙️  STEP 4: Initializing database")
        db_path = self.settings.database_url.replace("sqlite:///", "")
        database = Database(self.settings.database_url)
        database.create_all_tables()
        logger.info("✅ STEP 4: Database initialized successfully")
        print("  ✅ Database")

        # Trackers - use db_path string
        logger.info("⚙️  STEP 5: Creating position and performance trackers")
        position_tracker = PositionTracker(db_path)
        performance_tracker = PerformanceTracker(db_path)
        logger.info("✅ STEP 5: Trackers created successfully")
        print("  ✅ Position & Performance Trackers")

        # Agents - CRITICAL: Pass shared oracle to avoid duplicate creation
        logger.info("⚙️  STEP 6: Creating YieldScannerAgent with shared oracle")
        # Modify config to pass shared oracle to avoid creating duplicate oracle in YieldScannerAgent
        scanner_config = {**config, "price_oracle": oracle}
        yield_scanner = YieldScannerAgent(scanner_config)
        logger.info("✅ STEP 6: YieldScannerAgent created successfully")

        # Calculators - CRITICAL: Create profitability_calc BEFORE strategy
        logger.info("⚙️  STEP 7: Creating gas estimator and profitability calculator")
        gas_estimator = GasEstimator(
            config["network"], oracle, priority_fee_gwei=config["priority_fee_gwei"]
        )
        logger.info(f"⚙️  MIN_PROFIT_USD loaded from config: ${config['min_profit_usd']}")
        profitability_calc = ProfitabilityCalculator(
            min_annual_gain_usd=Decimal(str(config["min_profit_usd"])),
            max_break_even_days=config["max_break_even_days"],
            max_cost_pct=Decimal(str(config["max_cost_pct"])),
            gas_estimator=gas_estimator,
        )
        logger.info("✅ STEP 7: Gas estimator and profitability calculator created successfully")

        logger.info("⚙️  STEP 8: Creating strategy and optimizer agents")
        strategy = SimpleYieldStrategy(config, profitability_calc=profitability_calc)
        optimizer = OptimizerAgent(config, yield_scanner, strategy)
        risk_assessor = RiskAssessorAgent(config)
        logger.info("✅ STEP 8: Strategy and optimizer agents created successfully")
        print("  ✅ Gas Estimator, Profitability Calculator")
        print("  ✅ Yield Scanner, Optimizer, Risk Assessor")

        logger.info("⚙️  STEP 9: Creating protocol executor and rebalance executor")
        protocol_executor = ProtocolActionExecutor(wallet, config)
        rebalance_executor = RebalanceExecutor(
            wallet_manager=wallet,
            protocol_executor=protocol_executor,
            gas_estimator=gas_estimator,
            price_oracle=oracle,
            config=config,
            database=database,
        )
        audit_logger = AuditLogger()
        logger.info("✅ STEP 9: Executors created successfully")
        print("  ✅ Rebalance Executor")

        # Create scheduled optimizer
        logger.info("⚙️  STEP 10: Creating scheduled optimizer")
        self.scheduler = ScheduledOptimizer(
            config=config,
            yield_scanner=yield_scanner,
            optimizer=optimizer,
            risk_assessor=risk_assessor,
            rebalance_executor=rebalance_executor,
            wallet_manager=wallet,
            profitability_calc=profitability_calc,
            audit_logger=audit_logger,
            database=database,
            position_tracker=position_tracker,
        )
        logger.info("✅ STEP 10: Scheduled optimizer created successfully")
        print("  ✅ Scheduled Optimizer")

        # Store references for metrics
        self.position_tracker = position_tracker
        self.performance_tracker = performance_tracker
        self.database = database
        self.wallet = wallet
        self.oracle = oracle

        print("\n✅ Initialization complete!")

    async def _portfolio_snapshot(self) -> Dict[str, Any]:
        """Value the whole portfolio: idle wallet balances + deployed positions.

        Idle stablecoin balances used to be omitted, counting only ETH + DeFi
        positions. A run that began with all capital sitting idle therefore
        reported a portfolio far below reality, and P&L became nonsense the
        moment that capital deployed (an idle->deployed move looked like pure
        profit, e.g. +317%). Deploying capital is a transfer between buckets,
        not a gain, so both buckets must be counted.

        Positions are scoped to the CURRENT wallet so rows left behind by a
        previous wallet (e.g. after a custody migration) cannot inflate the
        totals.
        """
        eth_balance = await self.wallet.get_balance("ETH")
        if not isinstance(eth_balance, Decimal):
            eth_balance = Decimal(str(eth_balance))
        eth_value_usd = eth_balance * await self.oracle.get_price("ETH")

        # Idle (undeployed) stablecoin sitting in the wallet.
        usdc_balance = await self.wallet.get_balance("USDC")
        if not isinstance(usdc_balance, Decimal):
            usdc_balance = Decimal(str(usdc_balance))
        usdc_value_usd = usdc_balance * await self.oracle.get_price("USDC")

        positions = await self.position_tracker.get_current_positions(
            wallet_address=self.wallet.address
        )
        positions_value_usd = sum(
            (p.value_usd for p in positions), Decimal("0")
        )

        return {
            "eth_balance": eth_balance,
            "eth_value_usd": eth_value_usd,
            "usdc_balance": usdc_balance,
            "usdc_value_usd": usdc_value_usd,
            "positions": positions,
            "positions_value_usd": positions_value_usd,
            "total_usd": eth_value_usd + usdc_value_usd + positions_value_usd,
        }

    @staticmethod
    def _print_portfolio(label: str, snap: Dict[str, Any]) -> None:
        """Print a portfolio breakdown (idle + deployed)."""
        print(f"{label}: ${snap['total_usd']:.2f}")
        print(
            f"  ETH: {snap['eth_balance']:.6f} ETH (${snap['eth_value_usd']:.2f})"
        )
        print(
            f"  Idle USDC: {snap['usdc_balance']:.2f} (${snap['usdc_value_usd']:.2f})"
        )
        if snap["positions_value_usd"] > 0:
            print(f"  DeFi Positions: ${snap['positions_value_usd']:.2f}")
            for pos in snap["positions"]:
                print(f"    {pos.protocol} {pos.pool_id}: ${pos.value_usd:.2f}")

    async def run(self) -> Dict[str, Any]:
        """Run the autonomous optimizer for the configured duration.

        Returns:
            Summary of the run including all metrics
        """
        print_header("Starting Autonomous Operation")

        self.running = True
        self.start_time = datetime.now(UTC)
        self.end_time = self.start_time + timedelta(hours=self.duration_hours)

        print(f"Start Time: {self.start_time.isoformat()}")
        print(f"End Time: {self.end_time.isoformat()}")
        print(f"Total Scans Expected: {int(self.duration_hours / self.scan_interval_hours)}")

        # Initial portfolio: idle balances + deployed positions.
        try:
            snap = await self._portfolio_snapshot()
            initial_value_usd = snap["total_usd"]
            self._print_portfolio("Initial Portfolio", snap)
        except Exception as e:
            initial_value_usd = Decimal("0")
            print(f"Could not fetch balance: {e}")

        print("\n" + "-" * 60)
        print("Running... Press Ctrl+C to stop early")
        print("-" * 60 + "\n")

        try:
            while self.running and datetime.now(UTC) < self.end_time:
                await self._check_held_liquidity()
                await self._run_scan_cycle()

                # Check if we should continue
                if not self.running:
                    break

                # NOTE: the per-day rebalance/gas rails are NOT enforced here.
                # self.total_rebalances / self.total_gas_spent_usd are cumulative
                # lifetime-of-run totals (see _generate_summary); breaking on them
                # here terminated a multi-day run permanently once the lifetime
                # total crossed the cap. The authoritative per-day gate lives in
                # ScheduledOptimizer._check_daily_limits(), which resets on a
                # rolling 24h window and skips a rebalance rather than ending the
                # run. Keep the runner as a pure scan-and-sleep loop.

                # Sleep until next scan
                next_scan = datetime.now(UTC) + timedelta(hours=self.scan_interval_hours)

                # BUG FIX #2: Exit gracefully if next scan would exceed end time
                if next_scan >= self.end_time:
                    logger.info(f"Next scan at {next_scan} would exceed end time {self.end_time}, exiting")
                    print(f"\n✅ Next scan would exceed end time, completing run")
                    break

                # Sleep until next scan with debug logging for BUG #1 investigation
                sleep_seconds = self.scan_interval_hours * 3600
                sleep_iterations = int(sleep_seconds / 10)
                print(f"\nNext scan at {next_scan.strftime('%H:%M:%S UTC')}")
                print(f"Sleeping for {self.scan_interval_hours} hours ({sleep_iterations} × 10s iterations)...")

                # Track sleep timing to detect anomalies
                sleep_start = datetime.now(UTC)
                iterations_completed = 0

                # Sleep in short intervals to allow for interruption
                for i in range(sleep_iterations):
                    if not self.running:
                        break

                    # Time each iteration to detect blocking
                    iter_start = datetime.now(UTC)
                    await asyncio.sleep(10)
                    iter_duration = (datetime.now(UTC) - iter_start).total_seconds()
                    iterations_completed += 1

                    # Warn if single iteration took >30s (should be ~10s)
                    if iter_duration > 30:
                        logger.warning(f"⚠️  Sleep iteration {i} took {iter_duration:.1f}s (expected 10s)")

                    # Log every 60 iterations (10 min) as heartbeat
                    if iterations_completed % 60 == 0:
                        elapsed = (datetime.now(UTC) - sleep_start).total_seconds()
                        logger.info(f"💤 Sleep heartbeat: {iterations_completed}/{sleep_iterations} iterations, {elapsed:.0f}s elapsed")
                        print(f"  💤 Sleep heartbeat: {iterations_completed}/{sleep_iterations} iterations ({elapsed:.0f}s elapsed)")
                        # Refresh the liveness heartbeat during long sleeps so a
                        # 2h idle interval isn't misread as a dead loop.
                        write_heartbeat(
                            self.settings.heartbeat_file,
                            last_cycle_ok=True,
                            total_scans=self.total_scans,
                            breaker_tripped=self.scheduler.breaker.is_tripped(),
                            extra={"phase": "sleep"},
                        )

                    await self._check_held_liquidity()
                    if datetime.now(UTC) >= next_scan:
                        break  # the checks took time; keep to the scan schedule

                # Check for sleep anomalies
                sleep_end = datetime.now(UTC)
                actual_sleep = (sleep_end - sleep_start).total_seconds()
                expected_sleep = sleep_seconds

                if abs(actual_sleep - expected_sleep) > 60:  # More than 1 min variance
                    logger.warning(
                        f"⚠️  SLEEP ANOMALY: Expected {expected_sleep}s, actual {actual_sleep}s "
                        f"(diff: {actual_sleep - expected_sleep:.0f}s)"
                    )
                    print(f"  ⚠️  Sleep anomaly detected: expected {expected_sleep:.0f}s, actual {actual_sleep:.0f}s")

        except Exception as e:
            logger.error(f"Error during autonomous operation: {e}")
            self.errors.append({
                "timestamp": datetime.now(UTC).isoformat(),
                "error": str(e),
            })
            print(f"\n❌ Error: {e}")

        finally:
            self.running = False

        # Generate summary
        return await self._generate_summary(initial_value_usd)

    async def _check_held_liquidity(self) -> None:
        """Run the scheduler's liquidity check if one is due; never raises.

        Runs in this loop, not a task of its own, so an exit can never overlap
        a rebalance.
        """
        try:
            ran = await asyncio.wait_for(
                self.scheduler.check_held_liquidity(), timeout=LIQUIDITY_CHECK_TIMEOUT_SECONDS
            )
            if ran:
                self._liquidity_check_failures = 0
        except Exception as e:
            self._liquidity_check_failures += 1
            logger.error(f"Liquidity check failed: {type(e).__name__}: {e}")
            if self._liquidity_check_failures == LIQUIDITY_CHECK_FAILURES_BEFORE_ALERT:
                await get_alert_manager().critical(
                    "Liquidity monitor is failing",
                    f"{self._liquidity_check_failures} failed checks in a row. "
                    f"Latest: {type(e).__name__}",
                )

    async def _run_scan_cycle(self) -> None:
        """Run a single scan cycle with watchdog protection."""
        self.total_scans += 1
        scan_start_time = datetime.now(UTC)

        print(f"\n{'='*60}")
        print(f"SCAN #{self.total_scans} at {scan_start_time.strftime('%Y-%m-%d %H:%M:%S UTC')}")
        print(f"{'='*60}")

        # If the circuit breaker is latched, keep the process alive but do no
        # work — an operator must run scripts/resume_optimizer.py to continue.
        if self.scheduler.breaker.is_tripped():
            reason = self.scheduler.breaker.trip_reason or "unknown"
            logger.critical(f"🛑 Circuit breaker tripped — scan skipped: {reason}")
            print(f"\n  🛑 HALTED (circuit breaker): {reason}")
            print("     Run: python scripts/resume_optimizer.py --confirm")
            return

        try:
            # Run optimizer scan with timeout protection (watchdog)
            logger.info(f"Starting scan cycle #{self.total_scans} with {SCAN_CYCLE_TIMEOUT_SECONDS}s watchdog timeout")

            executions = await asyncio.wait_for(
                self.scheduler.run_once(),
                timeout=SCAN_CYCLE_TIMEOUT_SECONDS
            )

            # Check scan duration and warn if slow
            scan_duration = (datetime.now(UTC) - scan_start_time).total_seconds()
            if scan_duration > SCAN_CYCLE_WARNING_SECONDS:
                logger.warning(
                    f"⚠️  Scan cycle #{self.total_scans} took {scan_duration:.1f}s "
                    f"(>{SCAN_CYCLE_WARNING_SECONDS}s warning threshold)"
                )
                print(f"⚠️  Slow scan: {scan_duration:.1f}s")
            else:
                logger.info(f"✅ Scan cycle #{self.total_scans} completed in {scan_duration:.1f}s")

            # Count successful and failed
            successful = [e for e in executions if e.success]
            failed = [e for e in executions if not e.success]

            # Calculate gas spent
            gas_spent = sum(e.total_gas_cost_usd for e in executions)

            self.opportunities_found += len(executions)
            self.opportunities_executed += len(successful)
            self.opportunities_skipped += len(failed)
            self.total_gas_spent_usd += gas_spent
            self.total_rebalances += len(successful)

            print(f"\nResults:")
            print(f"  Rebalances Attempted: {len(executions)}")
            print(f"  Successful: {len(successful)}")
            print(f"  Failed: {len(failed)}")
            print(f"  Gas Spent: ${gas_spent:.4f}")

            # Show executed rebalances
            for execution in successful:
                rec = execution.recommendation
                print(f"\n  ✅ Rebalanced:")
                print(f"     From: {rec.from_protocol} ({rec.token})")
                print(f"     To: {rec.to_protocol} ({rec.token})")
                print(f"     Amount: ${float(rec.amount):.2f}")

                # Handle idle capital deployment (current_apy is None)
                if rec.current_apy is not None:
                    apy_gain = rec.expected_apy - rec.current_apy
                    print(f"     APY Gain: {apy_gain:.2f}%")
                else:
                    print(f"     APY: {rec.expected_apy:.2f}% (new deployment)")

                print(f"     Gas Cost: ${float(execution.total_gas_cost_usd):.4f}")

            # Show failed rebalances
            for execution in failed:
                rec = execution.recommendation
                print(f"\n  ❌ Failed:")
                print(f"     From: {rec.from_protocol} to {rec.to_protocol}")
                if execution.steps:
                    last_step = execution.steps[-1]
                    print(f"     Error: {last_step.error_message or 'Unknown'}")

            if not executions:
                print("\n  No rebalance opportunities found")

        except asyncio.TimeoutError:
            scan_duration = (datetime.now(UTC) - scan_start_time).total_seconds()
            error_msg = (
                f"⏱️  WATCHDOG TIMEOUT: Scan cycle #{self.total_scans} exceeded "
                f"{SCAN_CYCLE_TIMEOUT_SECONDS}s limit (ran for {scan_duration:.1f}s)"
            )
            logger.error(error_msg)
            self.errors.append({
                "timestamp": scan_start_time.isoformat(),
                "error": error_msg,
                "type": "watchdog_timeout",
            })
            print(f"\n  ❌ {error_msg}")
            print(f"     Continuing to next scan cycle...")
            try:
                await get_alert_manager().critical(
                    "Scan watchdog timeout", error_msg
                )
            except Exception as alert_err:
                logger.error(f"Alert dispatch failed: {alert_err}")

        except Exception as e:
            logger.error(f"Error in scan cycle: {e}")
            self.errors.append({
                "timestamp": scan_start_time.isoformat(),
                "error": str(e),
                "type": type(e).__name__,
            })
            print(f"\n  ❌ Error: {e}")

    async def _generate_summary(self, initial_balance: Decimal) -> Dict[str, Any]:
        """Generate a summary of the autonomous run.

        Args:
            initial_balance: Initial portfolio value in USD

        Returns:
            Summary dictionary
        """
        print_header("Autonomous Run Summary")

        end_time = datetime.now(UTC)
        duration = end_time - self.start_time

        # Final portfolio: idle balances + deployed positions (same basis as
        # the initial snapshot, so P&L compares like with like).
        final_snap = None
        try:
            final_snap = await self._portfolio_snapshot()
            final_balance = final_snap["total_usd"]
        except Exception as e:
            logger.warning(f"Could not fetch final balance: {e}")
            final_balance = initial_balance  # Fallback to initial

        # Calculate P&L
        pnl = final_balance - initial_balance
        pnl_percent = (pnl / initial_balance * 100) if initial_balance > 0 else Decimal("0")

        # Get performance metrics if available
        try:
            perf_metrics = await self.performance_tracker.get_session_summary(
                self.start_time, end_time
            )
        except Exception:
            perf_metrics = {}

        summary = {
            "start_time": self.start_time.isoformat(),
            "end_time": end_time.isoformat(),
            "duration_hours": duration.total_seconds() / 3600,
            "total_scans": self.total_scans,
            "total_rebalances": self.total_rebalances,
            "opportunities_found": self.opportunities_found,
            "opportunities_executed": self.opportunities_executed,
            "opportunities_skipped": self.opportunities_skipped,
            "total_gas_spent_usd": float(self.total_gas_spent_usd),
            "initial_balance_usd": float(initial_balance),
            "final_balance_usd": float(final_balance),
            "pnl_usd": float(pnl),
            "pnl_percent": float(pnl_percent),
            "errors": len(self.errors),
            "dry_run": self.dry_run,
            "performance_metrics": perf_metrics,
        }

        # Print summary
        print(f"Duration: {duration}")
        print(f"Total Scans: {self.total_scans}")
        print(f"Total Rebalances: {self.total_rebalances}")
        print(f"\nOpportunities:")
        print(f"  Found: {self.opportunities_found}")
        print(f"  Executed: {self.opportunities_executed}")
        print(f"  Skipped: {self.opportunities_skipped}")
        print(f"\nFinancials:")
        print(f"  Initial Portfolio: ${initial_balance:.2f}")
        print(f"  Final Portfolio: ${final_balance:.2f}")

        # Show the final breakdown (reuses the snapshot above - no re-fetch).
        if final_snap is not None:
            print(f"    ETH: ${final_snap['eth_value_usd']:.2f}")
            print(f"    Idle USDC: ${final_snap['usdc_value_usd']:.2f}")
            if final_snap["positions_value_usd"] > 0:
                print(f"    DeFi Positions: ${final_snap['positions_value_usd']:.2f}")
                for pos in final_snap["positions"]:
                    print(f"      {pos.protocol} {pos.pool_id}: ${pos.value_usd:.2f}")

        print(f"  P&L: ${pnl:.2f} ({pnl_percent:.2f}%)")
        print(f"  Gas Spent: ${self.total_gas_spent_usd:.4f}")
        print(f"\nErrors: {len(self.errors)}")

        if self.dry_run:
            print("\n⚠️  This was a DRY RUN - no real transactions were executed")

        # Save summary to file
        summary_file = project_root / "data" / f"autonomous_run_{self.start_time.strftime('%Y%m%d_%H%M%S')}.json"
        summary_file.parent.mkdir(parents=True, exist_ok=True)

        with open(summary_file, "w") as f:
            json.dump(summary, f, indent=2, default=str)

        print(f"\nSummary saved to: {summary_file}")

        return summary

    def stop(self) -> None:
        """Stop the autonomous runner."""
        print("\n\nStopping autonomous optimizer...")
        self.running = False


def print_header(title: str):
    """Print formatted section header."""
    print("\n" + "=" * 60)
    print(title.center(60))
    print("=" * 60)


async def main():
    """Main entry point."""
    # Attach a stdout handler to the "mammon" logger tree. Without this,
    # get_logger() returns a handler-less logger and Python's lastResort
    # handler applies: WARNING+ goes to stderr unformatted and every
    # logger.info/debug is silently DROPPED. Under systemd that meant the
    # entire INFO-level operational trail was missing from the journal while
    # bare print() output still appeared. Do this first so startup logs count.
    setup_logging(log_level=get_settings().log_level, json_format=False)

    parser = argparse.ArgumentParser(
        description="Run MAMMON autonomous optimizer"
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=24.0,
        help="Run duration in hours (default: 24)"
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Scan interval in hours (default: 2)"
    )
    parser.add_argument(
        "--max-rebalances",
        type=int,
        default=None,
        help="Maximum rebalances per day "
             "(default: MAX_REBALANCES_PER_DAY from .env)"
    )
    parser.add_argument(
        "--max-gas",
        type=float,
        default=None,
        help="Maximum gas spend per day in USD "
             "(default: MAX_GAS_PER_DAY_USD from .env)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=None,
        help="Enable dry-run mode (simulates transactions). If not specified, reads from .env DRY_RUN_MODE"
    )
    parser.add_argument(
        "--max-deploy-usd",
        type=float,
        default=None,
        help="Cap a single idle-capital deployment to this USD amount "
             "(default: deploy the full idle balance). Bounds a live test "
             "without lowering MAX_TRANSACTION_VALUE_USD."
    )

    args = parser.parse_args()

    # Handle --dry-run flag: only pass True if explicitly set, otherwise None (read from .env)
    dry_run_arg = True if args.dry_run else None

    # Per-day rails: .env is authoritative, CLI is an explicit override. These
    # were previously hardcoded CLI defaults (6/day, $10/day gas) that silently
    # ignored MAX_REBALANCES_PER_DAY / MAX_GAS_PER_DAY_USD, so a service unit
    # that passes neither flag ran with limits the operator never chose.
    _settings = get_settings()
    max_rebalances = (
        args.max_rebalances
        if args.max_rebalances is not None
        else _settings.max_rebalances_per_day
    )
    max_gas = (
        Decimal(str(args.max_gas))
        if args.max_gas is not None
        else _settings.max_gas_per_day_usd
    )
    logger.info(
        f"Per-day rails: max_rebalances={max_rebalances}, max_gas_usd={max_gas} "
        f"(source: {'CLI' if args.max_rebalances is not None else '.env'}/"
        f"{'CLI' if args.max_gas is not None else '.env'})"
    )

    # Create runner
    runner = AutonomousRunner(
        duration_hours=args.duration,
        scan_interval_hours=args.interval,
        max_rebalances_per_day=max_rebalances,
        max_gas_per_day_usd=max_gas,
        dry_run=dry_run_arg,
        max_deploy_usd=(
            Decimal(str(args.max_deploy_usd))
            if args.max_deploy_usd is not None
            else None
        ),
    )

    # Setup signal handler for graceful shutdown
    def signal_handler(sig, frame):
        runner.stop()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # Initialize and run
    try:
        # Add timeout to initialization to prevent hanging
        # This protects against blocking RPC calls or other synchronous operations
        logger.info("Starting initialization with 5-minute timeout protection")
        try:
            await asyncio.wait_for(
                runner.initialize(),
                timeout=300  # 5 minutes max for initialization
            )
            logger.info("✅ Initialization completed successfully within timeout")
        except asyncio.TimeoutError:
            logger.error("❌ FATAL: Initialization timed out after 5 minutes!")
            print("\n❌ FATAL ERROR: Initialization timed out after 5 minutes")
            print("   This indicates a blocking operation (likely RPC connection)")
            print("   Check logs for the last completed step")
            sys.exit(1)

        summary = await runner.run()

        # Exit with success or failure based on errors
        if summary.get("errors", 0) > 0:
            sys.exit(1)

    except KeyboardInterrupt:
        print("\n\nInterrupted by user")
        sys.exit(0)
    except Exception as e:
        logger.error(f"Fatal error: {e}")
        print(f"\n❌ Fatal error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
