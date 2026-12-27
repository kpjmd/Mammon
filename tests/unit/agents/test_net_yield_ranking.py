"""The live path ranks venues by net yield and weighs gas on expected income.

Same harness as test_liquidity_gate: real scanner filter, OptimizerAgent,
SimpleYieldStrategy and ScheduledOptimizer around faked chain reads.
"""

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from src.agents.optimizer import OptimizerAgent
from src.strategies.profitability_calculator import ProfitabilityCalculator
from src.strategies.risk_adjusted import RiskAdjustedStrategy
from src.strategies.simple_yield import SimpleYieldStrategy
from tests.unit.agents.test_liquidity_gate import FROZEN, _executed, _loop, _opp, _scanner

D = Decimal
POSITION = D("110.8")


def _venue(protocol, spot, realized, utilization="0.5", **extra):
    return _opp(
        protocol,
        spot,
        {
            "withdrawable_usd": D(100_000_000),
            "utilization": D(utilization),
            "realized_apy": None if realized is None else D(realized),
            **extra,
        },
    )


async def _recommend(opps, held, strategy_cls=SimpleYieldStrategy, **calc):
    calculator = ProfitabilityCalculator(**{"min_annual_gain_usd": D("0.25"), **calc})
    config = {
        "min_rebalance_amount": D(25),
        "min_apy_improvement": 0.25,
        "supported_protocols": ["Aave V3", "Morpho"],
    }
    strategy = strategy_cls(config, profitability_calc=calculator)
    agent = OptimizerAgent(config, _scanner(opps), strategy)
    agent.audit_logger.log_event = AsyncMock()
    recs = await agent.find_rebalance_opportunities({p: POSITION for p in held})
    return recs, strategy.last_rejections


# ===== idle deploy =====


async def test_idle_deploy_ignores_a_spot_spike():
    spiking = _venue("Aave V3", "16", "3.6")
    best = await _scanner([spiking, _venue("Morpho", "4.4", "4.3")]).find_best_yield("USDC")
    assert best.protocol == "Morpho"


async def test_idle_deploy_prefers_the_looser_market():
    tight = _venue("Aave V3", "5", "5", utilization="0.90")
    best = await _scanner([tight, _venue("Morpho", "4", "4")]).find_best_yield("USDC")
    assert best.protocol == "Morpho"


async def test_score_never_overrides_the_liquidity_gate():
    frozen = _opp("Moonwell", "90", {**FROZEN, "realized_apy": D(90)})
    scanner = _scanner([frozen, _venue("Aave V3", "1", "1", utilization="0.919")])
    assert (await scanner.find_best_yield("USDC")).protocol == "Aave V3"


async def test_missing_history_gets_no_deposit(tmp_path):
    unknown = _venue("Aave V3", "9", None)
    assert await _scanner([unknown]).find_best_yield("USDC") is None
    opt = _loop(tmp_path, [unknown], idle="110")
    await opt._execute_optimization_cycle()
    assert _executed(opt) == []


async def test_idle_deploy_is_judged_on_expected_not_spot_apy(tmp_path):
    opt = _loop(tmp_path, [_venue("Aave V3", "9", "3.5")], idle="110")
    await opt._execute_optimization_cycle()
    [call] = opt.rebalance_executor.execute_rebalance.await_args_list
    assert call.args[0].expected_apy == D("3.5")
    assert opt.profitability_calc.calculate_profitability.await_args.kwargs["target_apy"] == D("3.5")


# ===== rebalance =====


@pytest.mark.parametrize("strategy_cls", [SimpleYieldStrategy, RiskAdjustedStrategy])
async def test_rebalances_on_realized_yield(strategy_cls):
    opps = [_venue("Aave V3", "4", "3.5"), _venue("Morpho", "9", "5")]
    [rec], _ = await _recommend(opps, ["Aave V3"], strategy_cls)
    assert (rec.from_protocol, rec.to_protocol) == ("Aave V3", "Morpho")
    assert rec.expected_apy == D("5")
    if strategy_cls is SimpleYieldStrategy:
        assert rec.current_apy == D("3.5")


async def test_spot_spike_moves_nothing():
    """Gauntlet, November 2026: 13% spot over a 4.5% week."""
    opps = [_venue("Aave V3", "13", "4.5"), _venue("Morpho", "4.5", "4.4")]
    assert (await _recommend(opps, ["Morpho"]))[0] == []


async def test_penalty_alone_never_pays_for_a_move():
    """The tighter market earns more; leaving it would cost gas and income."""
    opps = [_venue("Aave V3", "5", "5", utilization="0.91"), _venue("Morpho", "4.9", "4.9")]
    recs, rejections = await _recommend(opps, ["Aave V3"])
    assert recs == []
    assert "No APY improvement" in rejections[0].reason


async def test_higher_income_in_a_tight_market_is_not_chased():
    opps = [_venue("Aave V3", "6", "6", utilization="0.91"), _venue("Morpho", "4.9", "4.9")]
    assert (await _recommend(opps, ["Morpho"]))[0] == []


async def test_held_venue_without_history_is_held():
    opps = [_venue("Aave V3", "3", None), _venue("Morpho", "9", "9")]
    recs, [rejection] = await _recommend(opps, ["Aave V3"])
    assert recs == []
    assert "no 72h history" in rejection.reason
    assert rejection.target_apy == D(9)


async def test_new_allocation_uses_the_score():
    opps = [_venue("Aave V3", "9", "3"), _venue("Morpho", "5", "4")]
    agent = OptimizerAgent({}, _scanner(opps), SimpleYieldStrategy({}))
    assert await agent.optimize_new_allocation(D(110)) == {"Morpho": D(110)}


async def test_pools_of_other_tokens_do_not_count():
    weth = _venue("Aave V3", "20", "20")
    weth.tokens = ["WETH"]
    recs, _ = await _recommend([weth, _venue("Aave V3", "4", "4"), _venue("Morpho", "4", "4")],
                               ["Morpho"])
    assert recs == []
