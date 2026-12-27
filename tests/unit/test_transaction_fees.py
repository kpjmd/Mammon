"""The fee the wallet bids is the fee the profitability gate counts."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock

import pytest
from web3 import Web3

from scripts.run_autonomous_optimizer import AutonomousRunner
from src.agents.scheduled_optimizer import ScheduledOptimizer
from src.blockchain.gas_estimator import GasEstimator
from src.blockchain.protocol_action_executor import ProtocolActionExecutor
from src.strategies.base_strategy import RebalanceRecommendation
from src.strategies.profitability_calculator import ProfitabilityCalculator
from src.strategies.simple_yield import SimpleYieldStrategy

D = Decimal
GWEI = 10**9
BASE_FEE = 5_000_000


def _config(monkeypatch=None, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return AutonomousRunner(dry_run=True)._build_config()


# ===== runner wiring =====


def test_default_fees_reach_the_wallet_config():
    config = _config()
    assert config["priority_fee_gwei"] == D("0.01")
    assert config["exit_priority_fee_gwei"] == D("0.1")


def test_droplet_ceiling_of_two_gwei_does_not_raise_the_bid(monkeypatch):
    assert _config(monkeypatch, MAX_PRIORITY_FEE_GWEI="2")["priority_fee_gwei"] == D("0.01")


def test_max_priority_fee_caps_both_bids(monkeypatch):
    config = _config(monkeypatch, MAX_PRIORITY_FEE_GWEI="0.02", PRIORITY_FEE_GWEI="0.5")
    assert config["priority_fee_gwei"] == config["exit_priority_fee_gwei"] == D("0.02")


def test_gas_price_cap_reaches_the_wallet_config(monkeypatch):
    assert _config(monkeypatch, MAX_GAS_PRICE_GWEI="3")["max_gas_price_gwei"] == D(3)


def test_min_rebalance_amount_reaches_the_strategy(monkeypatch):
    config = _config(monkeypatch, MIN_REBALANCE_AMOUNT="25")
    assert SimpleYieldStrategy(config).min_rebalance_amount == D(25)


# ===== gas estimator =====


def _estimator(priority_fee_gwei, suggested=1_000_000, fail=False):
    estimator = object.__new__(GasEstimator)
    eth = MagicMock()
    eth.get_block.return_value = {"baseFeePerGas": BASE_FEE}
    if fail:
        eth.get_block.side_effect = RuntimeError("rpc down")
    type(eth).max_priority_fee = PropertyMock(return_value=suggested)
    estimator.w3 = SimpleNamespace(eth=eth, to_wei=Web3.to_wei, from_wei=Web3.from_wei)
    estimator.network = "base-mainnet"
    estimator.supports_eip1559 = True
    estimator.max_gas_price_gwei = None
    estimator.cache_ttl = 0
    estimator._gas_price_cache = None
    estimator.priority_fee_gwei = priority_fee_gwei
    estimator.price_oracle = MagicMock(get_price=AsyncMock(return_value=D(2000)))
    return estimator


async def test_estimate_uses_our_bid_not_the_nodes_suggestion():
    assert await _estimator(D(1)).get_gas_price() == BASE_FEE + GWEI
    assert await _estimator(None).get_gas_price() == BASE_FEE + 1_000_000


async def test_fallback_price_still_includes_our_bid():
    assert await _estimator(D(1), fail=True).get_gas_price() == GWEI // 100 + GWEI


async def test_move_that_pays_at_a_low_fee_is_refused_at_one_gwei():
    """+1% on $110: worth $1.10 a year, against about $1.79 of gas at 1 gwei."""
    results = []
    for fee in (D("0.01"), D(1)):
        calc = ProfitabilityCalculator(D("0.25"), 30, D("0.01"), gas_estimator=_estimator(fee))
        results.append(await calc.calculate_profitability(D(4), D(5), D(110)))
    cheap, dear = results
    assert cheap.is_profitable and cheap.costs.total_cost < D("0.03")
    assert not dear.is_profitable and dear.costs.total_cost > D("1.5")


# ===== recovery of stranded funds =====


@pytest.mark.parametrize("fee, deployable", [("0.01", True), ("1", False)])
async def test_recovery_is_gated_on_its_gas_cost(fee, deployable):
    """Small stranded funds redeploy despite the profit gate, up to a gas ceiling."""
    optimizer = object.__new__(ScheduledOptimizer)
    optimizer.recovery_max_gas_usd = D(1)
    optimizer.profitability_calc = ProfitabilityCalculator(
        D(1000), 30, D("0.01"), gas_estimator=_estimator(D(fee))
    )
    rec = RebalanceRecommendation(None, "Aave V3", "USDC", D(50), D(4), "recover", 80)
    assert await optimizer._is_recovery_deployable(rec) is deployable


# ===== which sends are urgent =====


@pytest.mark.parametrize("venue", ["Aave V3", "Moonwell", "Morpho"])
async def test_exits_bid_the_exit_fee(venue):
    calls = await _urgency(lambda ex: ex.exit_position(venue, "USDC", D(5)))
    assert calls == [True]


@pytest.mark.parametrize("emergency", [True, False])
async def test_only_emergency_withdrawals_are_urgent(emergency):
    calls = await _urgency(lambda ex: ex.execute_withdraw("Morpho", "USDC", D(5), emergency))
    assert calls == [emergency]


async def _urgency(action):
    """Run `action` on an executor that records whether each send was urgent."""
    from src.blockchain.wallet import WalletManager

    wallet = object.__new__(WalletManager)
    wallet.config = {}
    executor = object.__new__(ProtocolActionExecutor)
    executor.wallet = wallet
    calls = []

    async def send(*args, **kwargs):
        calls.append(wallet.current_priority_fee_gwei() == D("0.1"))
        return {}

    executor._exit_aave_v3 = executor.redeem_available_moonwell = send
    executor._exit_morpho_vault = executor._withdraw_morpho_vault = send
    await action(executor)
    assert wallet.current_priority_fee_gwei() == D("0.01")
    return calls
