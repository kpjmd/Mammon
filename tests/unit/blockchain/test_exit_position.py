"""exit_position: take out what the venue can pay, to our own wallet."""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from eth_abi import encode
from hexbytes import HexBytes
from web3 import Web3
from web3.datastructures import AttributeDict

from src.blockchain.protocol_action_executor import (
    AAVE_V3_POOL_ADDRESSES,
    AAVE_V3_POOL_TRANSACTION_ABI,
    AAVE_WITHDRAW_ALL,
    ProtocolActionExecutor,
)
from tests.unit.agents.test_vault_emergency_exit import _executor as _vault_executor
from tests.unit.agents.test_vault_emergency_exit import _vault_writes
from tests.unit.blockchain.test_protocol_action_executor_moonwell import Chain, _log
from tests.unit.blockchain.test_protocol_action_executor_moonwell import (
    _executor as _moonwell_executor,
)
from tests.unit.morpho_vault_fakes import FakeWeb3, usdc

POOL = AAVE_V3_POOL_ADDRESSES["base-mainnet"]
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
ATOKEN = "0x4e65fE4DbA92790696d040ac24Aa414708F5c0AB"
WALLET = "0xE06860747338660a0474b81E401BE60aeCf96f91"
OTHER = "0x000000000000000000000000000000000000dEaD"
MIN = Decimal("5")


def _withdraw_log(amount_raw, to=WALLET, address=POOL, reserve=USDC):
    topic = lambda a: HexBytes(encode(["address"], [a]))  # noqa: E731
    return AttributeDict({
        "address": address,
        "topics": [
            HexBytes(Web3.keccak(text="Withdraw(address,address,address,uint256)")),
            topic(reserve), topic(WALLET), topic(to),
        ],
        "data": HexBytes(encode(["uint256"], [amount_raw])),
        "blockNumber": 1, "transactionHash": HexBytes(b"\x01" * 32),
        "transactionIndex": 0, "blockHash": HexBytes(b"\x02" * 32), "logIndex": 0,
        "removed": False,
    })


def _aave(position="110.77", cash="24000000", logs=(), status=1, dry_run=False, call=None):
    """Executor over the real pool ABI, with only chain responses faked."""
    real = Web3().eth.contract(address=POOL, abi=AAVE_V3_POOL_TRANSACTION_ABI)
    position_raw, cash_raw = usdc(position), usdc(cash)
    pool = MagicMock(address=POOL, events=real.events, encode_abi=real.encode_abi)
    reserve = [0] * 15
    reserve[8] = ATOKEN
    pool.functions.getReserveData.return_value.call.return_value = tuple(reserve)

    def withdraw(asset, amount, to):
        fn = MagicMock()
        fn.call.side_effect = call
        fn.call.return_value = min(amount, position_raw)
        return fn

    pool.functions.withdraw.side_effect = withdraw
    atoken, underlying = MagicMock(), MagicMock()
    atoken.functions.balanceOf.return_value.call.return_value = position_raw
    underlying.functions.balanceOf.return_value.call.return_value = cash_raw
    underlying.functions.decimals.return_value.call.return_value = 6
    w3 = MagicMock()
    w3.eth.contract.side_effect = lambda address, abi: {
        POOL: pool, ATOKEN: atoken, USDC: underlying,
    }[address]
    w3.eth.wait_for_transaction_receipt.return_value = AttributeDict({
        "status": status, "gasUsed": 180_000, "blockNumber": 5, "logs": list(logs),
        "effectiveGasPrice": 10**8, "l1Fee": "0x64",
    })
    wallet = MagicMock(
        get_address=AsyncMock(return_value=WALLET), send_transaction=AsyncMock(return_value="0xabc")
    )
    with patch("src.blockchain.protocol_action_executor.get_web3", return_value=w3), patch(
        "src.blockchain.protocol_action_executor.get_settings"
    ):
        ex = ProtocolActionExecutor(wallet, {"network": "base-mainnet", "dry_run_mode": dry_run})
    ex.audit_logger = MagicMock(log_event=AsyncMock())
    return ex


def _sent_withdraw(ex):
    sent = ex.wallet.send_transaction.await_args.kwargs
    assert sent["to"] == POOL and sent["value"] == 0
    abi = Web3().eth.contract(abi=AAVE_V3_POOL_TRANSACTION_ABI)
    _, args = abi.decode_function_input(sent["data"])
    return args


async def test_aave_full_exit_leaves_no_dust():
    ex = _aave(logs=[_withdraw_log(usdc("110.7701"))])
    result = await ex.exit_position("Aave V3", "USDC", MIN)
    assert _sent_withdraw(ex) == {"asset": USDC, "amount": AAVE_WITHDRAW_ALL, "to": WALLET}
    assert result["success"] is True
    assert result["amount_out"] == Decimal("110.7701") and result["remaining"] == 0
    assert result["gas_cost_wei"] == 180_000 * 10**8 + 100


async def test_aave_partial_exit_takes_only_the_cash():
    ex = _aave(cash="40", logs=[_withdraw_log(usdc("40"))])
    result = await ex.exit_position("Aave V3", "USDC", MIN)
    assert _sent_withdraw(ex)["amount"] == usdc("40")
    assert result["remaining"] == Decimal("70.77")


@pytest.mark.parametrize("position,cash", [("110", "0"), ("110", "4.99"), ("0", "24000000")])
async def test_aave_sends_nothing_when_there_is_nothing_to_take(position, cash):
    ex = _aave(position=position, cash=cash)
    result = await ex.exit_position("Aave V3", "USDC", MIN)
    assert result["success"] is False and "tx_hash" not in result
    ex.wallet.send_transaction.assert_not_awaited()


async def test_aave_simulated_revert_sends_nothing():
    ex = _aave(call=RuntimeError("reserve paused"))
    with pytest.raises(RuntimeError):
        await ex.exit_position("Aave V3", "USDC", MIN)
    ex.wallet.send_transaction.assert_not_awaited()


@pytest.mark.parametrize("logs,status", [
    ([], 0),
    ([], 1),
    ([_withdraw_log(1, to=OTHER)], 1),
    ([_withdraw_log(1, address=OTHER)], 1),
    ([_withdraw_log(1, reserve=OTHER)], 1),
])
async def test_aave_success_needs_the_pool_to_have_paid_us(logs, status):
    result = await _aave(logs=logs, status=status).exit_position("Aave V3", "USDC", MIN)
    assert result["success"] is False and result["tx_hash"] == "0xabc"
    assert result["amount_out"] == 0 and result["remaining"] == Decimal("110.77")


async def test_aave_dry_run_simulates_only():
    ex = _aave(dry_run=True)
    result = await ex.exit_position("Aave V3", "USDC", MIN)
    assert result["dry_run"] is True and result["amount_out"] == Decimal("110.77")
    ex.wallet.send_transaction.assert_not_awaited()


async def test_moonwell_exit_redeems_available_cash():
    chain = Chain()
    chain.cash = usdc("40")
    chain.logs = [_log("Redeem", WALLET, usdc("40"))]
    result = await _moonwell_executor(chain).exit_position("Moonwell", "USDC", MIN)
    assert chain.simulated == [("redeemUnderlying", (usdc("40"),))]
    assert result["success"] is True and result["amount_out"] == Decimal("40")


async def test_morpho_exit_full_partial_and_none():
    fake = FakeWeb3()
    fake.wallet_holds("100")
    ex = _vault_executor(fake, dry_run=False)
    result = await ex.exit_position("Morpho", "USDC", MIN)
    assert [name for name, _ in _vault_writes(fake)] == ["redeem"]
    assert result["success"] is True and result["remaining"] == 0

    fake.max_withdraw = usdc("30")
    result = await ex.exit_position("Morpho", "USDC", MIN)
    assert result["amount_out"] == Decimal("30") and round(result["remaining"]) == 70

    fake.max_withdraw = usdc("4")
    result = await ex.exit_position("Morpho", "USDC", MIN)
    assert result["success"] is False and "tx_hash" not in result
    fake.wallet_shares = 0
    assert (await ex.exit_position("Morpho", "USDC", MIN))["success"] is False
    assert len(fake.built) == 2


async def test_morpho_reverted_exit_reports_everything_still_there():
    fake = FakeWeb3()
    fake.wallet_holds("100")
    fake.receipt_status = 0
    result = await _vault_executor(fake, dry_run=False).exit_position("Morpho", "USDC", MIN)
    assert result["success"] is False and result["amount_out"] == 0
    assert round(result["remaining"]) == 100


async def test_unknown_protocol_has_no_exit_path():
    with pytest.raises(NotImplementedError):
        await _aave().exit_position("Aerodrome", "USDC", MIN)
