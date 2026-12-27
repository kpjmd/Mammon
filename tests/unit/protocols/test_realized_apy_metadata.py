"""Each lending adapter publishes `realized_apy` from its own on-chain index."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.protocols.aave import AAVE_V3_CONTRACTS, AaveV3Protocol
from src.protocols.moonwell import MOONWELL_CONTRACTS, MoonwellProtocol
from src.protocols.morpho_vault import SHARE_PRICE_SAMPLE_SHARES, get_vault_spec
from src.protocols.morpho_vault import read_vault_realized_apy

HEAD, NOW = 1_000_000, 1_798_000_000
YEAR = 365 * 24 * 3600
USDC, WETH = "0xUSDC", "0xWETH"


def _header(block):
    number = HEAD if block == "latest" else block
    return {"number": number, "timestamp": NOW - 2 * (HEAD - number)}


def _index_call(apr_percent, base=10**27):
    """An index growing at `apr_percent` of its value at the start of history."""

    def call(block_identifier=None):
        elapsed = _header(block_identifier)["timestamp"] - _header(HEAD - 129_625)["timestamp"]
        return base + base * apr_percent * elapsed // (100 * YEAR)

    return MagicMock(call=MagicMock(side_effect=call))


def _contract(**returns):
    functions = MagicMock()
    for name, value in returns.items():
        if isinstance(value, MagicMock):
            getattr(functions, name).return_value = value
        else:
            getattr(functions, name).return_value.call.return_value = value
    return SimpleNamespace(functions=functions)


async def _pools(module, protocol_cls, contracts, **config):
    w3 = MagicMock()
    w3.eth.contract.side_effect = lambda address, abi: contracts[address]
    w3.eth.get_block.side_effect = _header
    oracle = MagicMock(get_price=AsyncMock(return_value=Decimal(1)))
    with patch(f"src.protocols.{module}.get_web3", return_value=w3):
        pools = await protocol_cls({"price_oracle": oracle, **config}).get_pools()
    return {pool.tokens[0]: pool.metadata["realized_apy"] for pool in pools}


def _aave(income):
    reserve = [0] * 15
    reserve[2], reserve[8] = 9 * 10**25, "0xaToken"
    pool = _contract(
        getReservesList=[USDC, WETH],
        getReserveData=tuple(reserve),
        getReserveNormalizedIncome=income,
    )
    contracts = {
        AAVE_V3_CONTRACTS["base-mainnet"]["pool"]: pool,
        USDC: _contract(symbol="USDC", decimals=6, balanceOf=10),
        WETH: _contract(symbol="WETH", decimals=18, balanceOf=10),
        "0xaToken": _contract(totalSupply=100),
    }
    return pool, contracts


async def test_aave_reads_normalized_income_for_the_traded_token_only():
    pool, contracts = _aave(_index_call(4))
    realized = await _pools("aave", AaveV3Protocol, contracts)
    assert realized["USDC"] == pytest.approx(Decimal(4), abs=Decimal("0.03"))
    assert realized["WETH"] is None
    assert {c.args for c in pool.functions.getReserveNormalizedIncome.call_args_list} == {(USDC,)}


async def test_aave_without_history_stays_listed_with_unknown_yield():
    income = MagicMock(call=MagicMock(side_effect=RuntimeError("missing trie node")))
    realized = await _pools("aave", AaveV3Protocol, _aave(income)[1])
    assert realized["USDC"] is None


async def test_moonwell_reads_the_accrued_exchange_rate():
    market = _contract(
        underlying=USDC,
        supplyRatePerTimestamp=5 * 10**9,
        borrowRatePerTimestamp=6 * 10**9,
        getCash=20,
        totalBorrows=80,
        totalReserves=0,
        exchangeRateCurrent=_index_call(6, base=2 * 10**14),
    )
    contracts = {
        MOONWELL_CONTRACTS["base-mainnet"]["comptroller"]: _contract(getAllMarkets=["0xm"]),
        "0xm": market,
        USDC: _contract(symbol="USDC", decimals=6),
    }
    realized = await _pools("moonwell", MoonwellProtocol, contracts)
    assert realized["USDC"] == pytest.approx(Decimal(6), abs=Decimal("0.05"))


def test_vault_reads_the_share_price():
    vault = _contract(convertToAssets=_index_call(5, base=1_120_000_000_000))
    w3 = MagicMock()
    w3.eth.contract.return_value = vault
    w3.eth.get_block.side_effect = _header
    apy = read_vault_realized_apy(w3, get_vault_spec("USDC"))
    assert apy == pytest.approx(Decimal(5), abs=Decimal("0.05"))
    vault.functions.convertToAssets.assert_called_with(SHARE_PRICE_SAMPLE_SHARES)
