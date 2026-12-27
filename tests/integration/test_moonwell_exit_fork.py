"""Moonwell exit against the real frozen USDC market on an anvil fork of Base.

Impersonates the MAMMON wallet (which holds a real mUSDC position) and drives
the real executor and watcher. Cash is created on the fork by a dev account
supplying USDC. Nothing touches mainnet.

Skipped unless MAMMON_FORK_RPC_URL points at a fork of a block where the
market has no cash and the wallet still holds its position:

    anvil --fork-url https://mainnet.base.org --port 8546
    MAMMON_FORK_RPC_URL=http://127.0.0.1:8546 \
        poetry run pytest tests/integration/test_moonwell_exit_fork.py -o addopts="" -v
"""

import os
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from web3 import Web3

from scripts.moonwell_exit_watcher import market_readers
from src.blockchain.moonwell_exit_watcher import (
    MoonwellExitWatcher,
    WatcherConfig,
    WatcherOutcome,
)
from src.blockchain.protocol_action_executor import (
    ERC20_ABI,
    MOONWELL_MTOKEN_ABI,
    MOONWELL_MTOKEN_ADDRESSES,
    ProtocolActionExecutor,
)
from tests.integration.test_morpho_vault_fork import (
    DEV_ACCOUNT,
    SPEC,
    AnvilWallet,
    _fund_usdc,
    _usdc_balance,
)

FORK_RPC = os.environ.get("MAMMON_FORK_RPC_URL")
pytestmark = pytest.mark.skipif(not FORK_RPC, reason="MAMMON_FORK_RPC_URL not set")

MAMMON_WALLET = "0xE06860747338660a0474b81E401BE60aeCf96f91"
MARKET = MOONWELL_MTOKEN_ADDRESSES["base-mainnet"]["USDC"]


@pytest.fixture
def fork() -> Any:
    w3 = Web3(Web3.HTTPProvider(FORK_RPC, request_kwargs={"timeout": 60}))
    snapshot = w3.provider.make_request("evm_snapshot", [])["result"]
    w3.provider.make_request("anvil_impersonateAccount", [MAMMON_WALLET])
    w3.provider.make_request("anvil_setBalance", [MAMMON_WALLET, hex(10**18)])
    yield w3
    w3.provider.make_request("evm_revert", [snapshot])


def _executor(w3: Web3) -> ProtocolActionExecutor:
    with patch("src.blockchain.protocol_action_executor.get_web3", return_value=w3), patch(
        "src.blockchain.protocol_action_executor.get_settings"
    ):
        ex = ProtocolActionExecutor(
            AnvilWallet(w3, MAMMON_WALLET), {"network": "base-mainnet", "dry_run_mode": False}
        )
    ex.audit_logger = MagicMock(log_event=AsyncMock())
    return ex


def _supply(w3: Web3, amount: int) -> None:
    """Dev account supplies USDC, which puts cash into the market."""
    raw = amount * 10**6
    _fund_usdc(w3, DEV_ACCOUNT, raw)
    usdc = w3.eth.contract(address=SPEC.asset, abi=ERC20_ABI)
    market = w3.eth.contract(address=MARKET, abi=MOONWELL_MTOKEN_ABI)
    for fn in (usdc.functions.approve(MARKET, raw), market.functions.mint(raw)):
        receipt = w3.eth.wait_for_transaction_receipt(fn.transact({"from": DEV_ACCOUNT}))
        assert receipt["status"] == 1


@pytest.mark.timeout(180)
async def test_frozen_market_refuses_then_watcher_drains(fork: Any, tmp_path: Any) -> None:
    ex = _executor(fork)
    cash, position = market_readers("base-mainnet", MAMMON_WALLET, (fork,))
    start = position()
    assert start > 100 and cash() < 1

    # The bug this guards against: code 14 confirms with receipt status 1.
    raw_tx = fork.eth.send_transaction({
        "from": MAMMON_WALLET, "to": MARKET, "gas": 1_000_000,
        "data": fork.eth.contract(address=MARKET, abi=MOONWELL_MTOKEN_ABI).encode_abi(
            "redeemUnderlying", args=[10**6]),
    })
    receipt = fork.eth.wait_for_transaction_receipt(raw_tx)
    assert receipt["status"] == 1 and _usdc_balance(fork, MAMMON_WALLET) == 0

    refused = await ex.execute_withdraw("Moonwell", "USDC", Decimal("1"))
    assert refused["success"] is False and refused["error_code"] == 14

    supplies = [40, 500]

    async def next_window(_: float) -> None:
        if supplies:
            _supply(fork, supplies.pop(0))

    watcher = MoonwellExitWatcher(
        ex, cash, position, WatcherConfig(state_file=str(tmp_path / "s.json")),
        MagicMock(critical=AsyncMock(), error=AsyncMock()), sleep=next_window,
    )
    assert await watcher.run() is WatcherOutcome.POSITION_CLOSED
    assert supplies == []
    got = _usdc_balance(fork, MAMMON_WALLET)
    assert got >= start
    assert watcher.state.redeemed == got
    assert position() < Decimal("0.01")
    assert 0 < watcher.state.gas_spent_wei
    print(f"redeemed {got} USDC from a {start} USDC position")
