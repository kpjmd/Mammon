"""verify_positions must fail when a position matches the chain but cannot leave it.

Moonwell's receipt balance still read ~$110 after the market was drained, so a
balance-only comparison reported VERIFIED for a position that was not redeemable.
"""

import importlib
import os
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.protocols.base import ProtocolPool

WALLET = "0xAAAA000000000000000000000000000000000001"


@pytest.fixture
def verify_module(monkeypatch):
    """Import without leaking the script's import-time env mutation."""
    for key in ("USE_LOCAL_WALLET", "DRY_RUN_MODE"):
        monkeypatch.setenv(key, os.environ.get(key, ""))
    return importlib.import_module("scripts.verify_positions")


def _pool(metadata, protocol="Moonwell", pool_id="moonwell-usdc"):
    return ProtocolPool(
        pool_id=pool_id,
        name="USDC",
        tokens=["USDC"],
        apy=Decimal("16"),
        tvl=Decimal("6000000"),
        metadata=metadata,
    )


async def _verify(verify_module, monkeypatch, pools, *, recorded=True, balance="110"):
    proto = MagicMock()
    proto.name = "Moonwell"
    proto.get_user_balance = AsyncMock(return_value=Decimal(balance))
    proto.get_pools = (
        AsyncMock(side_effect=pools) if isinstance(pools, Exception) else AsyncMock(return_value=pools)
    )
    oracle = MagicMock(get_price=AsyncMock(return_value=Decimal("1")))
    row = SimpleNamespace(
        protocol="Moonwell",
        pool_id="moonwell-usdc",
        token="USDC",
        wallet_address=WALLET,
        value_usd=Decimal("110"),
    )
    tracker = MagicMock()
    tracker.get_current_positions = AsyncMock(return_value=[row] if recorded else [])
    monkeypatch.setattr(verify_module, "get_settings", lambda: SimpleNamespace(network="base"))
    monkeypatch.setattr(verify_module, "PositionTracker", lambda path: tracker)
    monkeypatch.setattr(
        verify_module,
        "_build_scanner_and_oracle",
        lambda settings: (SimpleNamespace(protocols=[proto]), oracle),
    )
    code = await verify_module.verify("x.db", WALLET, Decimal("1"), Decimal("0.5"))
    return code, proto


async def test_passes_when_position_is_withdrawable(verify_module, monkeypatch, capsys):
    pools = [_pool({"withdrawable_usd": Decimal("20000000"), "utilization": Decimal("0.8")})]
    code, _ = await _verify(verify_module, monkeypatch, pools)
    out = capsys.readouterr().out
    assert code == 0
    assert "withdrawable=$20,000,000.00" in out and "VERIFIED" in out


@pytest.mark.parametrize("cash", ["0", "109.99"])
async def test_fails_when_withdrawable_is_below_position(verify_module, monkeypatch, capsys, cash):
    pools = [_pool({"withdrawable_usd": Decimal(cash), "utilization": Decimal("1.02")})]
    code, _ = await _verify(verify_module, monkeypatch, pools)
    out = capsys.readouterr().out
    assert code == 1
    assert f"withdrawable=${cash if '.' in cash else cash + '.00'}" in out
    assert "NOT FULLY WITHDRAWABLE" in out


@pytest.mark.parametrize("pools", [[], [_pool({})], RuntimeError("rpc down")])
async def test_fails_when_liquidity_is_unreadable(verify_module, monkeypatch, capsys, pools):
    code, _ = await _verify(verify_module, monkeypatch, pools)
    out = capsys.readouterr().out
    assert code == 1
    assert "withdrawable=unknown" in out and "LIQUIDITY UNKNOWN" in out


async def test_unrecorded_position_shows_withdrawable(verify_module, monkeypatch, capsys):
    pools = [_pool({"withdrawable_usd": Decimal("0"), "utilization": Decimal("1.02")})]
    code, _ = await _verify(verify_module, monkeypatch, pools, recorded=False)
    out = capsys.readouterr().out
    assert code == 1
    assert "UNRECORDED" in out and "withdrawable=$0.00" in out


async def test_pools_are_enumerated_once(verify_module, monkeypatch):
    pools = [_pool({"withdrawable_usd": Decimal("20000000"), "utilization": Decimal("0.8")})]
    _, proto = await _verify(verify_module, monkeypatch, pools)
    proto.get_pools.assert_awaited_once()
