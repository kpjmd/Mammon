"""Moonwell mint/redeem: success means funds moved, not receipt status 1.

mToken calls return an error code instead of reverting, so a refused redeem
still confirms with status 1. These tests use the real ABI and real event
decoding, with only the chain responses faked.
"""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from eth_abi import encode
from hexbytes import HexBytes
from web3 import Web3
from web3.datastructures import AttributeDict

from src.blockchain.protocol_action_executor import (
    MOONWELL_MTOKEN_ABI,
    MOONWELL_MTOKEN_ADDRESSES,
    ProtocolActionExecutor,
)

MARKET = MOONWELL_MTOKEN_ADDRESSES["base-mainnet"]["USDC"]
WALLET = "0xE06860747338660a0474b81E401BE60aeCf96f91"
OTHER = "0x000000000000000000000000000000000000dEaD"
RATE = 248800061663399
MTOKENS = 445224503153  # 110.77 USDC at RATE
POSITION = Decimal(MTOKENS * RATE // 10**18) / 10**6


def _log(event: str, account: str, amount_raw: int, address: str = MARKET) -> AttributeDict:
    return AttributeDict({
        "address": address,
        "topics": [HexBytes(Web3.keccak(text=f"{event}(address,uint256,uint256)"))],
        "data": HexBytes(encode(["address", "uint256", "uint256"], [account, amount_raw, 1])),
        "blockNumber": 1, "transactionHash": HexBytes(b"\x01" * 32),
        "transactionIndex": 0, "blockHash": HexBytes(b"\x02" * 32), "logIndex": 0,
        "removed": False,
    })


class Chain:
    """Fake chain state behind a real web3 contract for the mToken."""

    def __init__(self) -> None:
        self.cash = 0
        self.mtokens = MTOKENS
        self.codes = [0]  # simulated return codes, last one repeats
        self.status = 1
        self.logs: list = []
        self.simulated: list = []


@pytest.fixture
def chain() -> Chain:
    return Chain()


def _executor(chain: Chain, dry_run: bool = False) -> ProtocolActionExecutor:
    real = Web3().eth.contract(address=MARKET, abi=MOONWELL_MTOKEN_ABI)

    class Fn:
        def __init__(self, name, args):
            self.name, self.args = name, args

        def call(self, tx=None):
            if self.name == "getCash":
                return chain.cash
            if self.name == "getAccountSnapshot":
                return (0, chain.mtokens, 0, RATE)
            assert tx == {"from": WALLET}  # simulated as us, not the zero address
            chain.simulated.append((self.name, self.args))
            code = chain.codes.pop(0) if len(chain.codes) > 1 else chain.codes[0]
            if isinstance(code, Exception):
                raise code
            return code

    class Functions:
        def __getattr__(self, name):
            return lambda *args: Fn(name, args)

    market = MagicMock(address=MARKET, functions=Functions(), events=real.events)
    market.encode_abi = real.encode_abi
    erc20 = MagicMock()
    erc20.functions.decimals.return_value.call.return_value = 6
    erc20.functions.allowance.return_value.call.return_value = 2**255
    w3 = MagicMock()
    w3.eth.contract.side_effect = lambda address, abi: market if address == MARKET else erc20
    w3.eth.wait_for_transaction_receipt.side_effect = lambda _: AttributeDict({
        "status": chain.status, "gasUsed": 250_000, "blockNumber": 5, "logs": chain.logs,
        "effectiveGasPrice": 10**8, "l1Fee": "0x64",
    })
    wallet = MagicMock()
    wallet.get_address = AsyncMock(return_value=WALLET)
    wallet.send_transaction = AsyncMock(return_value="0xabc")
    with patch("src.blockchain.protocol_action_executor.get_web3", return_value=w3), patch(
        "src.blockchain.protocol_action_executor.get_settings"
    ):
        ex = ProtocolActionExecutor(wallet, {"network": "base-mainnet", "dry_run_mode": dry_run})
    ex.audit_logger = MagicMock(log_event=AsyncMock())
    return ex


async def test_withdraw_refused_by_market_sends_nothing(chain):
    chain.codes = [14]
    ex = _executor(chain)
    result = await ex.execute_withdraw("Moonwell", "USDC", Decimal("110"))
    assert result["success"] is False
    assert result["error_code"] == 14
    assert "insufficient cash" in result["error"]
    ex.wallet.send_transaction.assert_not_awaited()


async def test_withdraw_status_1_without_redeem_event_is_failure(chain):
    """Cash was taken between the simulation and our inclusion."""
    ex = _executor(chain)
    result = await ex.execute_withdraw("Moonwell", "USDC", Decimal("110"))
    assert result["success"] is False
    assert result["tx_hash"] == "0xabc"
    assert result["amount_out"] == 0
    assert "moved no funds" in result["error"]


@pytest.mark.parametrize("log", [
    _log("Redeem", OTHER, 5_000_000),
    _log("Redeem", WALLET, 5_000_000, address=OTHER),
    _log("Mint", WALLET, 5_000_000),
])
async def test_withdraw_ignores_events_that_are_not_ours(chain, log):
    chain.logs = [log]
    result = await _executor(chain).execute_withdraw("Moonwell", "USDC", Decimal("5"))
    assert result["success"] is False


async def test_withdraw_success_reports_event_amount_and_cost(chain):
    chain.logs = [_log("Redeem", WALLET, 5_000_000)]
    ex = _executor(chain)
    result = await ex.execute_withdraw("Moonwell", "USDC", Decimal("5"))
    assert result["success"] is True
    assert result["amount_out"] == Decimal("5")
    assert result["gas_cost_wei"] == 250_000 * 10**8 + 100
    sent = ex.wallet.send_transaction.await_args.kwargs
    assert sent["to"] == MARKET
    assert sent["data"].startswith(Web3.keccak(text="redeemUnderlying(uint256)")[:4].to_0x_hex())


async def test_withdraw_reverted_receipt_is_failure(chain):
    chain.status = 0
    result = await _executor(chain).execute_withdraw("Moonwell", "USDC", Decimal("5"))
    assert result["success"] is False


async def test_withdraw_rejects_zero_amount(chain):
    with pytest.raises(ValueError):
        await _executor(chain).execute_withdraw("Moonwell", "USDC", Decimal("0"))


async def test_deposit_refused_by_market_sends_nothing(chain):
    chain.codes = [9]
    ex = _executor(chain)
    result = await ex.execute_deposit("Moonwell", "USDC", Decimal("25"))
    assert result["success"] is False and result["error_code"] == 9
    ex.wallet.send_transaction.assert_not_awaited()


async def test_deposit_status_1_without_mint_event_is_failure(chain):
    result = await _executor(chain).execute_deposit("Moonwell", "USDC", Decimal("25"))
    assert result["success"] is False
    assert result["action"] == "deposit"


async def test_deposit_success(chain):
    chain.logs = [_log("Mint", WALLET, 25_000_000)]
    result = await _executor(chain).execute_deposit("Moonwell", "USDC", Decimal("25"))
    assert result["success"] is True and result["amount_out"] == Decimal("25")


async def test_simulation_retries_after_fresh_approval(chain):
    chain.codes = [RuntimeError("allowance not visible yet"), 0]
    ex = _executor(chain)
    fn = MagicMock()
    fn.call.side_effect = chain.codes
    with patch("src.blockchain.protocol_action_executor.asyncio.sleep", AsyncMock()):
        assert await ex._simulate_mtoken_call(fn, WALLET, attempts=3) == 0
    fn.call.side_effect = RuntimeError("reverts")
    with pytest.raises(RuntimeError):
        await ex._simulate_mtoken_call(fn, WALLET, attempts=1)


# ===== redeem_available_moonwell =====


async def test_available_redeems_only_the_cash(chain):
    chain.cash = 7_090_000
    chain.logs = [_log("Redeem", WALLET, 7_090_000)]
    result = await _executor(chain).redeem_available_moonwell("USDC", Decimal("1"))
    assert chain.simulated == [("redeemUnderlying", (7_090_000,))]
    assert result["amount_out"] == Decimal("7.09")
    assert result["remaining"] == POSITION - Decimal("7.09")


async def test_available_redeems_every_mtoken_when_cash_covers_position(chain):
    chain.cash = 500_000_000
    chain.logs = [_log("Redeem", WALLET, int(POSITION * 10**6))]
    result = await _executor(chain).redeem_available_moonwell("USDC", Decimal("1"))
    assert chain.simulated == [("redeem", (MTOKENS,))]
    assert result["remaining"] == 0


async def test_available_uses_exact_redeem_when_cash_barely_equals_position(chain):
    """Interest accrues before execution, so redeeming all tokens could need more."""
    chain.cash = int(POSITION * 10**6)
    chain.logs = [_log("Redeem", WALLET, chain.cash)]
    await _executor(chain).redeem_available_moonwell("USDC", Decimal("1"))
    assert chain.simulated[0][0] == "redeemUnderlying"


@pytest.mark.parametrize("cash", [0, 990_000])
async def test_available_skips_below_minimum(chain, cash):
    chain.cash = cash
    ex = _executor(chain)
    result = await ex.redeem_available_moonwell("USDC", Decimal("1"))
    assert result["success"] is False and "tx_hash" not in result
    assert result["remaining"] == POSITION
    ex.wallet.send_transaction.assert_not_awaited()


async def test_available_lost_race_keeps_position(chain):
    chain.cash = 7_000_000
    result = await _executor(chain).redeem_available_moonwell("USDC", Decimal("1"))
    assert result["success"] is False and result["tx_hash"] == "0xabc"
    assert result["remaining"] == POSITION and result["amount_out"] == 0


async def test_available_no_position(chain):
    chain.mtokens = 0
    result = await _executor(chain).redeem_available_moonwell("USDC", Decimal("1"))
    assert result["success"] is False and result["remaining"] == 0


async def test_available_dry_run_simulates_and_sends_nothing(chain):
    chain.cash = 7_000_000
    ex = _executor(chain, dry_run=True)
    result = await ex.redeem_available_moonwell("USDC", Decimal("1"))
    assert result["dry_run"] is True and result["amount_out"] == Decimal("7")
    assert chain.simulated
    ex.wallet.send_transaction.assert_not_awaited()
