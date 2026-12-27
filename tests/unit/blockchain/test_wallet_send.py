"""WalletManager's live send path: priority fee setting, fee cap and send lock."""

from contextlib import nullcontext
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from web3 import Web3

import src.utils.process_lock as lock_module
from src.blockchain.protocol_action_executor import MOONWELL_MTOKEN_ABI, MOONWELL_MTOKEN_ADDRESSES
from src.blockchain.wallet import WalletManager

MARKET = MOONWELL_MTOKEN_ADDRESSES["base-mainnet"]["USDC"]
REDEEM = Web3().eth.contract(address=MARKET, abi=MOONWELL_MTOKEN_ABI).encode_abi(
    "redeemUnderlying", args=[5_000_000]
)
GWEI = 10**9


async def _send(base_fee=5_000_000, urgent=False, **config):
    wm = WalletManager({
        "use_local_wallet": True, "network": "base-mainnet", "dry_run_mode": False,
        "max_transaction_value_usd": "110", "daily_spending_limit_usd": "2500", **config,
    })
    wm.address = "0xE06860747338660a0474b81E401BE60aeCf96f91"
    wm.audit_logger = MagicMock(log_event=AsyncMock(), log_threat_detection=AsyncMock())
    wm.wallet_provider = MagicMock()
    wm.wallet_provider.send_transaction.return_value = b"\x01" * 32
    w3 = MagicMock()
    w3.to_wei, w3.from_wei = Web3.to_wei, Web3.from_wei
    w3.eth.get_block.return_value = {"baseFeePerGas": base_fee}
    w3.eth.estimate_gas.return_value = 250_000
    simulate = AsyncMock(return_value={"success": True, "gas_used": 250_000})
    with patch("src.utils.web3_provider.get_web3", return_value=w3), patch(
        "src.blockchain.wallet.get_web3", return_value=w3
    ), patch("src.blockchain.transactions.TransactionBuilder") as builder:
        builder.return_value.simulate_transaction = simulate
        try:
            with wm.urgent_fees() if urgent else nullcontext():
                await wm.send_transaction(to=MARKET, data=REDEEM, value=Decimal("0"))
        finally:
            sent = wm.wallet_provider.send_transaction.call_args
    return sent.args[0]


async def test_priority_fee_default_is_a_hundredth_of_a_gwei():
    tx = await _send()
    assert tx["maxPriorityFeePerGas"] == GWEI // 100
    assert tx["maxFeePerGas"] == GWEI // 100 + 2 * 5_000_000


async def test_urgent_sends_use_the_exit_fee_and_only_inside_the_block():
    tx = await _send(urgent=True, priority_fee_gwei="0.01", exit_priority_fee_gwei="0.2")
    assert tx["maxPriorityFeePerGas"] == GWEI // 5
    tx = await _send(priority_fee_gwei="0.01", exit_priority_fee_gwei="0.2")
    assert tx["maxPriorityFeePerGas"] == GWEI // 100


async def test_urgent_never_bids_below_the_normal_fee():
    tx = await _send(urgent=True, priority_fee_gwei="0.3", exit_priority_fee_gwei="0.1")
    assert tx["maxPriorityFeePerGas"] == GWEI * 3 // 10


async def test_urgent_ends_when_the_send_fails():
    wm = WalletManager({"use_local_wallet": True, "network": "base-mainnet"})
    with pytest.raises(RuntimeError):
        with wm.urgent_fees():
            assert wm.current_priority_fee_gwei() == Decimal("0.1")
            raise RuntimeError("boom")
    assert wm.current_priority_fee_gwei() == Decimal("0.01")


async def test_priority_fee_from_config_reaches_the_transaction():
    tx = await _send(priority_fee_gwei="0.05", max_gas_price_gwei="0.5")
    assert tx["maxPriorityFeePerGas"] == GWEI // 20
    assert tx["to"] == MARKET and tx["data"] == REDEEM and tx["value"] == 0


async def test_watcher_fee_cap_blocks_a_base_fee_spike():
    with pytest.raises(ValueError, match="Gas price too high"):
        await _send(base_fee=GWEI, priority_fee_gwei="0.05", max_gas_price_gwei="0.5")


async def test_send_takes_the_cross_process_lock(monkeypatch):
    entered = []
    real = lock_module.wallet_send_lock

    def spy():
        entered.append(True)
        return real()

    monkeypatch.setattr("src.blockchain.wallet.wallet_send_lock", spy)
    await _send()
    assert entered == [True]
