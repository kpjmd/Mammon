"""Liquidity gate end to end: a frozen market is never a deposit target.

Uses the real scanner filter, OptimizerAgent, SimpleYieldStrategy, risk assessor
and ScheduledOptimizer; only the protocol reads, the wallet and the executor are
faked. The frozen venue is Moonwell as it stood after the 2026-08-27 drain: cash
0, utilization 1.02, ~16% APY.
"""

from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.optimizer import OptimizerAgent
from src.agents.risk_assessor import RiskAssessorAgent
from src.agents.scheduled_optimizer import ScheduledOptimizer
from src.agents.yield_scanner import YieldOpportunity, YieldScannerAgent
from src.data.position_tracker import PositionTracker
from src.strategies.risk_adjusted import RiskAdjustedStrategy
from src.strategies.simple_yield import SimpleYieldStrategy

WALLET = "0xAAAA000000000000000000000000000000000001"

FROZEN = {"withdrawable_usd": Decimal("0"), "utilization": Decimal("1.02")}
HEALTHY = {"withdrawable_usd": Decimal("23000000"), "utilization": Decimal("0.85")}
UNREADABLE = {"withdrawable_usd": None, "utilization": None}


@pytest.fixture(autouse=True)
def _no_rpc_lag_waits(monkeypatch):
    """Post-deploy reconcile sleeps between re-reads; the fakes never lag."""
    monkeypatch.setattr("src.agents.scheduled_optimizer.asyncio.sleep", AsyncMock())


def _opp(protocol: str, apy: str, metadata: Optional[Dict[str, Any]]) -> YieldOpportunity:
    """A venue that has been paying its spot APY, unless metadata says otherwise."""
    if metadata:
        metadata = {"realized_apy": Decimal(apy), **metadata}
    return YieldOpportunity(
        protocol=protocol,
        pool_id=f"{protocol.lower().replace(' ', '-')}-usdc",
        pool_name=f"{protocol} USDC",
        apy=Decimal(apy),
        tvl=Decimal("6000000"),
        tokens=["USDC"],
        metadata=metadata,
    )


MOONWELL_FROZEN = _opp("Moonwell", "16", FROZEN)
AAVE = _opp("Aave V3", "3.5", HEALTHY)


def _scanner(opps: List[YieldOpportunity], balances: Optional[Dict[str, str]] = None):
    """A real scanner whose protocol sweep returns `opps` (no network)."""
    from src.strategies.liquidity_policy import LiquidityPolicy

    scanner = object.__new__(YieldScannerAgent)
    scanner.config = {}
    scanner.liquidity_policy = LiquidityPolicy()
    scanner.audit_logger = MagicMock()
    scanner.audit_logger.log_event = AsyncMock()
    scanner.price_oracle = MagicMock()
    scanner.price_oracle.get_price = AsyncMock(return_value=Decimal("1"))
    ranked = sorted(opps, key=lambda o: o.apy, reverse=True)
    scanner.scan_all_protocols = AsyncMock(return_value=ranked)
    scanner.protocols = []
    for opp in opps:
        proto = MagicMock(spec=["name", "get_user_balance"])
        proto.name = opp.protocol
        proto.get_user_balance = AsyncMock(
            return_value=Decimal((balances or {}).get(opp.protocol, "0"))
        )
        scanner.protocols.append(proto)
    return scanner


def _profitable_calc():
    calc = MagicMock()
    calc.calculate_profitability = AsyncMock(
        return_value=MagicMock(
            is_profitable=True,
            net_gain_first_year=Decimal("5"),
            break_even_days=1,
            roi_on_costs=Decimal("100"),
            rejection_reasons=[],
            annual_gain_usd=Decimal("5"),
        )
    )
    return calc


def _loop(tmp_path, opps, *, idle="0", balances=None, **config):
    """A live-mode ScheduledOptimizer around the real decision path."""
    config = {
        "dry_run_mode": False,
        "min_rebalance_amount": Decimal("10"),
        "circuit_breaker_state_file": str(tmp_path / "breaker.json"),
        "heartbeat_file": str(tmp_path / "heartbeat.json"),
        "liquidity_alert_state_file": str(tmp_path / "liq.json"),
        **config,
    }
    scanner = _scanner(opps, balances)
    calc = _profitable_calc()
    agent = OptimizerAgent(config, scanner, SimpleYieldStrategy(config, profitability_calc=calc))
    agent.audit_logger = MagicMock(log_event=AsyncMock())
    wallet = MagicMock()
    wallet.address = WALLET
    wallet.get_balance = AsyncMock(return_value=Decimal(idle))
    executor = MagicMock()
    executor.execute_rebalance = AsyncMock(
        return_value=MagicMock(success=True, total_gas_cost_usd=Decimal("0.01"))
    )
    risk = RiskAssessorAgent(config)
    risk.audit_logger = MagicMock(log_event=AsyncMock())
    opt = ScheduledOptimizer(
        config=config,
        yield_scanner=scanner,
        optimizer=agent,
        risk_assessor=risk,
        rebalance_executor=executor,
        wallet_manager=wallet,
        profitability_calc=calc,
        audit_logger=MagicMock(log_event=AsyncMock()),
        database=None,
        position_tracker=PositionTracker(str(tmp_path / "gate.db")),
    )
    opt._alerts = MagicMock(critical=AsyncMock(), warn=AsyncMock(), error=AsyncMock())
    return opt


def _executed(opt):
    return [
        (r.from_protocol, r.to_protocol, r.amount)
        for r in (c.args[0] for c in opt.rebalance_executor.execute_rebalance.await_args_list)
    ]


# ===== find_best_yield =====


async def test_best_yield_skips_frozen_market():
    best = await _scanner([MOONWELL_FROZEN, AAVE]).find_best_yield("USDC")
    assert best.protocol == "Aave V3"


@pytest.mark.parametrize("metadata", [None, {}, UNREADABLE, {"utilization": Decimal("0.5")}])
async def test_best_yield_skips_missing_metadata(metadata):
    opps = [_opp("Moonwell", "16", metadata), AAVE]
    assert (await _scanner(opps).find_best_yield("USDC")).protocol == "Aave V3"
    assert await _scanner(opps[:1]).find_best_yield("USDC") is None


async def test_best_yield_ranks_among_eligible():
    opps = [MOONWELL_FROZEN, AAVE, _opp("Morpho", "4.3", HEALTHY)]
    assert (await _scanner(opps).find_best_yield("USDC")).protocol == "Morpho"


async def test_best_yield_scales_floor_with_position():
    scanner = _scanner([AAVE])  # $23M withdrawable supports up to $23k
    assert await scanner.find_best_yield("USDC", position_usd=Decimal("23000")) is not None
    assert await scanner.find_best_yield("USDC", position_usd=Decimal("23001")) is None


async def test_compare_current_position_ignores_frozen_alternative():
    result = await _scanner([MOONWELL_FROZEN, AAVE]).compare_current_position(
        "Morpho", "vault", Decimal("3.0")
    )
    assert result["best_alternative"]["protocol"] == "Aave V3"


# ===== rebalance targets =====


async def _recommend(opps, positions, strategy_cls=SimpleYieldStrategy, **config):
    config = {"min_rebalance_amount": Decimal("10"), **config}
    strategy = strategy_cls(config, profitability_calc=_profitable_calc())
    agent = OptimizerAgent(config, _scanner(opps), strategy)
    return await agent.find_rebalance_opportunities(positions)


async def test_frozen_market_is_never_a_rebalance_target():
    assert await _recommend([MOONWELL_FROZEN, AAVE], {"Aave V3": Decimal("110")}) == []


@pytest.mark.parametrize("strategy_cls", [SimpleYieldStrategy, RiskAdjustedStrategy])
async def test_held_frozen_market_is_not_a_target_for_other_positions(strategy_cls):
    """Moonwell stays visible as our own venue, but must not attract the Aave leg."""
    positions = {"Moonwell": Decimal("60"), "Aave V3": Decimal("50")}
    recs = await _recommend([MOONWELL_FROZEN, AAVE], positions, strategy_cls)
    assert [r.to_protocol for r in recs if r.to_protocol == "Moonwell"] == []


async def test_eligible_target_still_recommended():
    better = _opp("Moonwell", "16", HEALTHY)
    recs = await _recommend([better, AAVE], {"Aave V3": Decimal("110")})
    assert [(r.from_protocol, r.to_protocol) for r in recs] == [("Aave V3", "Moonwell")]


async def test_held_ineligible_venue_can_still_be_left():
    """Ineligible only bars entry: the held APY is kept as the comparison base."""
    weak = _opp("Moonwell", "1", {**HEALTHY, "utilization": Decimal("0.93")})
    recs = await _recommend([weak, AAVE], {"Moonwell": Decimal("110")})
    assert [(r.from_protocol, r.to_protocol) for r in recs] == [("Moonwell", "Aave V3")]
    assert recs[0].current_apy == Decimal("1")


async def test_new_allocation_skips_frozen_market():
    agent = OptimizerAgent(
        {}, _scanner([MOONWELL_FROZEN, AAVE]), SimpleYieldStrategy({}, _profitable_calc())
    )
    assert await agent.optimize_new_allocation(Decimal("110")) == {"Aave V3": Decimal("110")}


# ===== full cycle =====


async def test_rescued_usdc_is_not_redeposited_into_moonwell(tmp_path):
    opt = _loop(tmp_path, [MOONWELL_FROZEN, AAVE], idle="110")
    await opt._execute_optimization_cycle()
    assert _executed(opt) == [(None, "Aave V3", Decimal("110"))]


async def test_partially_rescued_usdc_goes_to_aave_while_the_rest_stays_tracked(tmp_path):
    opt = _loop(tmp_path, [MOONWELL_FROZEN, AAVE], idle="50", balances={"Moonwell": "60"})
    await opt._execute_optimization_cycle()
    assert _executed(opt) == [(None, "Aave V3", Decimal("50"))]
    rows = await opt.position_tracker.get_current_positions(wallet_address=WALLET)
    assert [(r.protocol, r.amount) for r in rows] == [("Moonwell", Decimal("60"))]


@pytest.mark.parametrize("aave_metadata", [UNREADABLE, FROZEN])
async def test_idle_usdc_waits_when_no_venue_is_eligible(tmp_path, aave_metadata):
    opt = _loop(tmp_path, [MOONWELL_FROZEN, _opp("Aave V3", "3.5", aave_metadata)], idle="110")
    await opt._execute_optimization_cycle()
    assert _executed(opt) == []


async def test_risk_assessor_receives_target_liquidity(tmp_path):
    opt = _loop(tmp_path, [MOONWELL_FROZEN, AAVE], idle="110")
    opt.risk_assessor.assess_rebalance_risk = AsyncMock(
        wraps=opt.risk_assessor.assess_rebalance_risk
    )
    await opt._execute_optimization_cycle()
    kwargs = opt.risk_assessor.assess_rebalance_risk.await_args.kwargs
    assert kwargs["target_utilization"] == Decimal("0.85")
    assert kwargs["target_withdrawable_usd"] == Decimal("23000000")


async def test_risk_assessor_receives_target_liquidity_on_rebalance(tmp_path):
    better = _opp("Moonwell", "16", {**HEALTHY, "utilization": Decimal("0.80")})
    opt = _loop(tmp_path, [better, AAVE], balances={"Aave V3": "110"})
    opt.risk_assessor.assess_rebalance_risk = AsyncMock(
        wraps=opt.risk_assessor.assess_rebalance_risk
    )
    await opt._execute_optimization_cycle()
    kwargs = opt.risk_assessor.assess_rebalance_risk.await_args.kwargs
    assert kwargs["target_utilization"] == Decimal("0.80")
    assert _executed(opt) == [("Aave V3", "Moonwell", Decimal("110"))]


async def test_idle_deploy_counts_what_is_already_held_towards_the_floor(tmp_path):
    """Two deposits must not add up to a position the venue is too thin for."""
    opt = _loop(
        tmp_path,
        [AAVE],
        idle="900",
        balances={"Aave V3": "22500"},
    )
    await opt._execute_optimization_cycle()
    assert _executed(opt) == []  # 900 alone would pass; 23,400 needs $23.4M


# ===== alerts =====


def _critical_messages(opt):
    return [c.args for c in opt._alerts.critical.await_args_list]


async def test_frozen_held_position_alerts_once(tmp_path):
    opt = _loop(tmp_path, [MOONWELL_FROZEN, AAVE], balances={"Moonwell": "110.77"})
    for _ in range(3):
        await opt._execute_optimization_cycle()
    [(title, message)] = _critical_messages(opt)
    assert "Moonwell" in title
    assert "$110.77" in message and "$0.00" in message


async def test_fully_withdrawable_position_does_not_alert(tmp_path):
    opt = _loop(tmp_path, [AAVE], balances={"Aave V3": "110"})
    await opt._execute_optimization_cycle()
    assert _critical_messages(opt) == []


async def test_alert_repeats_after_recovery_and_refreeze(tmp_path):
    opt = _loop(tmp_path, [MOONWELL_FROZEN], balances={"Moonwell": "110"})
    healthy = [_opp("Moonwell", "5", HEALTHY)]
    for scan in ([MOONWELL_FROZEN], healthy, [MOONWELL_FROZEN]):
        opt.yield_scanner.scan_all_protocols.return_value = scan
        await opt._execute_optimization_cycle()
    assert len(_critical_messages(opt)) == 2


async def test_held_venue_missing_from_scan_alerts_as_unknown_once(tmp_path):
    opt = _loop(tmp_path, [AAVE], balances={"Aave V3": "110"})
    await opt._execute_optimization_cycle()
    opt.yield_scanner.scan_all_protocols.return_value = []
    for _ in range(2):
        await opt._execute_optimization_cycle()
    [(title, message)] = _critical_messages(opt)
    assert "unknown" in title.lower() and "Aave V3" in title


async def test_alert_failure_never_breaks_the_cycle(tmp_path):
    opt = _loop(tmp_path, [MOONWELL_FROZEN], balances={"Moonwell": "110"})
    opt._held_liquidity_alerts.observe = MagicMock(side_effect=RuntimeError("disk"))
    assert await opt._execute_optimization_cycle() == []


# ===== per-transaction cap =====


@pytest.mark.parametrize(
    "config,expected",
    [
        ({"max_transaction_value_usd": Decimal("100")}, "100"),
        ({"max_transaction_value_usd": Decimal("100"), "max_deploy_usd": 40}, "40"),
        ({"max_transaction_value_usd": Decimal("100"), "max_deploy_usd": 400}, "100"),
        ({"max_transaction_value_usd": Decimal("1000")}, "110"),
        ({}, "110"),
    ],
)
async def test_idle_deploy_is_capped_at_transaction_limit(tmp_path, config, expected):
    opt = _loop(tmp_path, [AAVE], idle="110", **config)
    await opt._execute_optimization_cycle()
    assert _executed(opt) == [(None, "Aave V3", Decimal(expected))]


async def test_capped_amount_passes_executor_validation(tmp_path):
    """The cap must match the limit _validate_recommendation enforces."""
    from src.blockchain.rebalance_executor import RebalanceExecutor
    from src.security.limits import SpendingLimits

    config = {"max_transaction_value_usd": Decimal("100")}
    opt = _loop(tmp_path, [AAVE], idle="110", **config)
    await opt._execute_optimization_cycle()
    [rec] = [c.args[0] for c in opt.rebalance_executor.execute_rebalance.await_args_list]

    executor = object.__new__(RebalanceExecutor)
    executor.spending_limits = SpendingLimits(config)
    await executor._validate_recommendation(rec, MagicMock())  # does not raise


async def test_zero_transaction_limit_deploys_nothing(tmp_path):
    opt = _loop(tmp_path, [AAVE], idle="110", max_transaction_value_usd=Decimal("0"))
    await opt._execute_optimization_cycle()
    assert _executed(opt) == []
