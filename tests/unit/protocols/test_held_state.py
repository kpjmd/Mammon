"""read_held_state: position and exit liquidity, and never a silent zero."""

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from src.protocols.aave import AAVE_V3_CONTRACTS, AaveV3Protocol
from src.protocols.moonwell import MOONWELL_CONTRACTS, MoonwellProtocol
from src.protocols.morpho_vault import MorphoVaultProtocol
from tests.unit.morpho_vault_fakes import SPEC, FakeWeb3
from tests.unit.protocols.test_venue_liquidity_metadata import (
    ATOKEN,
    MTOKEN,
    USDC,
    _contract,
    _oracle,
)

WALLET = "0xE06860747338660a0474b81E401BE60aeCf96f91"


def _protocol(module, cls, contracts):
    w3 = MagicMock()
    w3.eth.contract.side_effect = lambda address, abi: contracts[address]
    with patch(f"src.protocols.{module}.get_web3", return_value=w3):
        return cls({"read_only": True, "price_oracle": _oracle()})


def _aave(held=15_000_000, supply=100_000_000, balance=110_770_000):
    reserve = [0] * 15
    reserve[8] = ATOKEN
    pool = _contract(getReservesList=["0xWETH", USDC], getReserveData=tuple(reserve))
    contracts = {
        AAVE_V3_CONTRACTS["base-mainnet"]["pool"]: pool,
        "0xWETH": _contract(symbol="WETH"),
        USDC: _contract(symbol="USDC", decimals=6, balanceOf=held),
        ATOKEN: _contract(totalSupply=supply, balanceOf=balance),
    }
    return _protocol("aave", AaveV3Protocol, contracts), contracts


def _moonwell(balance=445_224_503_153, cash=333_357_000_000, **market):
    values = {
        "underlying": USDC,
        "balanceOf": balance,
        "exchangeRateStored": 248_800_061_663_399,
        "getCash": cash,
        "totalBorrows": 14_800_000_000_000,
        "totalReserves": 0,
        **market,
    }
    contracts = {
        MOONWELL_CONTRACTS["base-mainnet"]["comptroller"]: _contract(
            getAllMarkets=["0xNative", MTOKEN]
        ),
        "0xNative": _contract(underlying=RuntimeError("execution reverted")),
        USDC: _contract(symbol="USDC", decimals=6),
        MTOKEN: _contract(**values),
    }
    return _protocol("moonwell", MoonwellProtocol, contracts), contracts


async def test_aave_state():
    proto, contracts = _aave()
    state = await proto.read_held_state("USDC", WALLET)
    assert state.pool_id == "aave-v3-usdc"
    assert (state.position, state.withdrawable) == (Decimal("110.77"), Decimal("15"))
    assert state.utilization == Decimal("0.85")
    contracts[ATOKEN].functions.balanceOf.assert_called_with(WALLET)
    contracts[USDC].functions.balanceOf.assert_called_with(ATOKEN)


async def test_moonwell_state():
    proto, _ = _moonwell()
    state = await proto.read_held_state("USDC", WALLET)
    assert state.pool_id == "moonwell-usdc"
    assert round(state.position, 2) == Decimal("110.77")
    assert state.withdrawable == Decimal("333357")
    assert round(state.utilization, 3) == Decimal("0.978")


async def test_morpho_vault_state():
    fake = FakeWeb3()
    fake.wallet_holds("100")
    # An exit must be possible whoever curates the vault now.
    fake.set_vault(curator="0x000000000000000000000000000000000000dEaD")
    with patch("src.protocols.morpho_vault.get_web3", return_value=fake), patch(
        "src.protocols.morpho_vault.get_settings"
    ):
        proto = MorphoVaultProtocol({"network": "base-mainnet", "price_oracle": _oracle()})
    state = await proto.read_held_state("USDC", WALLET)
    assert state.pool_id == SPEC.pool_id
    assert round(state.position, 2) == Decimal("100")
    # 100 free in one market, 20 in the other, of 600 deposited.
    assert round(state.withdrawable, 2) == Decimal("120")
    assert round(state.utilization, 2) == Decimal("0.80")

    fake.wallet_shares = 0
    assert (await proto.read_held_state("USDC", WALLET)).withdrawable is None


async def test_no_position_skips_the_liquidity_reads():
    proto, contracts = _aave(balance=0)
    state = await proto.read_held_state("USDC", WALLET)
    assert (state.position, state.withdrawable, state.utilization) == (0, None, None)
    contracts[ATOKEN].functions.totalSupply.assert_not_called()
    proto, contracts = _moonwell(balance=0)
    assert (await proto.read_held_state("USDC", WALLET)).position == 0
    contracts[MTOKEN].functions.getCash.assert_not_called()


async def test_failed_position_read_raises_instead_of_reading_zero():
    proto, _ = _aave(balance=ConnectionError("rpc down"))
    with pytest.raises(ConnectionError):
        await proto.read_held_state("USDC", WALLET)
    proto, _ = _moonwell(balance=ConnectionError("rpc down"))
    with pytest.raises(ConnectionError):
        await proto.read_held_state("USDC", WALLET)


async def test_failed_liquidity_read_is_unknown_or_raises():
    proto, _ = _aave(held=ConnectionError("rpc down"))
    state = await proto.read_held_state("USDC", WALLET)
    assert state.position > 0 and state.withdrawable is None and state.utilization is None
    proto, _ = _moonwell(cash=ConnectionError("rpc down"))
    with pytest.raises(ConnectionError):
        await proto.read_held_state("USDC", WALLET)


async def test_unknown_market_raises():
    for proto in (_aave()[0], _moonwell()[0]):
        with pytest.raises(ValueError):
            await proto.read_held_state("DAI", WALLET)


async def test_lowercase_wallet_address_is_accepted():
    for (proto, contracts), token in ((_aave(), ATOKEN), (_moonwell(), MTOKEN)):
        await proto.read_held_state("USDC", WALLET.lower())
        contracts[token].functions.balanceOf.assert_called_with(WALLET)


async def test_market_lookup_happens_once():
    proto, contracts = _aave()
    for _ in range(3):
        await proto.read_held_state("USDC", WALLET)
    pool = contracts[AAVE_V3_CONTRACTS["base-mainnet"]["pool"]]
    assert pool.functions.getReservesList.call_count == 1
