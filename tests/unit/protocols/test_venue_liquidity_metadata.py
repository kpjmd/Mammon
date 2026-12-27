"""Every executable venue publishes `withdrawable_usd` and a real `utilization`.

An unreadable liquidity figure must surface as None with the pool still listed:
dropping the pool would also stop a held position there from being reconciled.
"""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.protocols.aave import AAVE_V3_CONTRACTS, AaveV3Protocol
from src.protocols.moonwell import MOONWELL_CONTRACTS, MoonwellProtocol
from src.protocols.morpho_vault import MorphoVaultProtocol
from src.strategies.liquidity_policy import LiquidityPolicy, VenueLiquidity
from tests.unit.morpho_vault_fakes import FakeWeb3

USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
ATOKEN = "0xaToken"
MTOKEN = "0xmUSDC"
POSITION = Decimal("110")


def _oracle(price="1"):
    oracle = MagicMock()
    oracle.get_price = AsyncMock(return_value=Decimal(price))
    return oracle


def _contract(**returns):
    """A contract mock; a value that is an exception is raised by .call()."""
    contract = MagicMock()
    for name, value in returns.items():
        call = getattr(contract.functions, name).return_value.call
        if isinstance(value, Exception):
            call.side_effect = value
        else:
            call.return_value = value
    return contract


async def _pool(module, protocol_cls, contracts, price="1"):
    w3 = MagicMock()
    w3.eth.contract.side_effect = lambda address, abi: contracts[address]
    with patch(f"src.protocols.{module}.get_web3", return_value=w3):
        proto = protocol_cls({"read_only": True, "price_oracle": _oracle(price)})
        [pool] = await proto.get_pools()
    return pool


async def _aave_pool(supply, held, price="1"):
    reserve = [0] * 15
    reserve[2], reserve[4], reserve[8] = 4 * 10**25, 5 * 10**25, ATOKEN
    usdc = _contract(symbol="USDC", decimals=6, balanceOf=held)
    pool = await _pool(
        "aave",
        AaveV3Protocol,
        {
            AAVE_V3_CONTRACTS["base-mainnet"]["pool"]: _contract(
                getReservesList=[USDC], getReserveData=tuple(reserve)
            ),
            USDC: usdc,
            ATOKEN: _contract(totalSupply=supply),
        },
        price,
    )
    usdc.functions.balanceOf.assert_called_with(ATOKEN)
    return pool


async def _moonwell_pool(cash, borrows, reserves, price="1"):
    return await _pool(
        "moonwell",
        MoonwellProtocol,
        {
            MOONWELL_CONTRACTS["base-mainnet"]["comptroller"]: _contract(getAllMarkets=[MTOKEN]),
            MTOKEN: _contract(
                underlying=USDC,
                supplyRatePerTimestamp=5 * 10**9,
                borrowRatePerTimestamp=6 * 10**9,
                getCash=cash,
                totalBorrows=borrows,
                totalReserves=reserves,
            ),
            USDC: _contract(symbol="USDC", decimals=6),
        },
        price,
    )


# ===== AAVE =====


async def test_aave_reports_real_utilization_and_cash():
    pool = await _aave_pool(supply=100_000_000 * 10**6, held=15_000_000 * 10**6)
    assert pool.metadata["utilization"] == Decimal("0.85")  # not the old 0.70 constant
    assert pool.metadata["withdrawable_usd"] == Decimal("15000000")


async def test_aave_withdrawable_is_priced_in_usd():
    pool = await _aave_pool(supply=100 * 10**6, held=50 * 10**6, price="0.99")
    assert pool.metadata["withdrawable_usd"] == Decimal("49.50")


async def test_aave_unreadable_cash_keeps_pool_but_blocks_entry():
    pool = await _aave_pool(supply=100_000_000 * 10**6, held=RuntimeError("rpc down"))
    assert pool.apy > 0
    assert pool.metadata["withdrawable_usd"] is None
    assert pool.metadata["utilization"] is None
    liq = VenueLiquidity.from_metadata(pool.metadata)
    assert not LiquidityPolicy().check_entry(liq, POSITION).eligible


async def test_aave_cash_above_supply_reads_as_zero_utilization():
    """Donated or treasury underlying can exceed the aToken supply."""
    pool = await _aave_pool(supply=100 * 10**6, held=101 * 10**6)
    assert pool.metadata["utilization"] == 0


async def test_aave_empty_reserve_has_unknown_utilization():
    pool = await _aave_pool(supply=0, held=0)
    assert pool.metadata["utilization"] is None


# ===== MOONWELL =====


async def test_moonwell_frozen_market_reports_no_withdrawable_cash():
    """The live state on 2026-12-27: cash 0, borrows above what suppliers are owed."""
    pool = await _moonwell_pool(cash=0, borrows=6_070_000 * 10**6, reserves=130_000 * 10**6)
    assert pool.apy > 15
    assert pool.metadata["withdrawable_usd"] == 0
    assert pool.metadata["utilization"] > Decimal("1.02")
    liq = VenueLiquidity.from_metadata(pool.metadata)
    assert not LiquidityPolicy().check_entry(liq, POSITION).eligible


async def test_moonwell_healthy_market():
    pool = await _moonwell_pool(cash=20 * 10**6, borrows=80 * 10**6, reserves=0, price="1.01")
    assert pool.metadata["withdrawable_usd"] == Decimal("20.20")
    assert pool.metadata["utilization"] == Decimal("0.8")


async def test_moonwell_without_net_supply_has_unknown_utilization():
    pool = await _moonwell_pool(cash=0, borrows=10, reserves=10)
    assert pool.metadata["utilization"] is None


# ===== MORPHO VAULT =====


async def test_vault_reports_walked_liquidity():
    with patch("src.protocols.morpho_vault.get_web3", return_value=FakeWeb3()), patch(
        "src.protocols.morpho_vault.get_settings"
    ):
        proto = MorphoVaultProtocol({"network": "base-mainnet", "price_oracle": _oracle("0.99")})
        [pool] = await proto.get_pools()
    # 120 of the vault's 600 USDC is free in the underlying markets.
    assert pool.metadata["withdrawable_usd"] == Decimal("118.80")
    assert pool.metadata["utilization"] == Decimal("0.8")


async def test_empty_vault_has_unknown_utilization():
    fake = FakeWeb3()
    fake.set_vault(totalAssets=0)
    with patch("src.protocols.morpho_vault.get_web3", return_value=fake), patch(
        "src.protocols.morpho_vault.get_settings"
    ):
        proto = MorphoVaultProtocol({"network": "base-mainnet", "price_oracle": _oracle()})
        [pool] = await proto.get_pools()
    assert pool.metadata["utilization"] is None


@pytest.mark.parametrize("key", ["withdrawable_usd", "utilization"])
async def test_mock_vault_pools_are_not_depositable(key):
    proto = MorphoVaultProtocol({"use_mock_data": True, "price_oracle": _oracle()})
    [pool] = await proto.get_pools()
    assert pool.metadata.get(key) is None
