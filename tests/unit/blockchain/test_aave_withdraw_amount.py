"""A routine Aave withdrawal: how much is asked of the pool."""

from decimal import Decimal

import pytest

from src.blockchain.protocol_action_executor import AAVE_WITHDRAW_ALL
from tests.unit.blockchain.test_exit_position import USDC, WALLET, _aave
from tests.unit.morpho_vault_fakes import usdc


async def _requested(tracked, position):
    ex = _aave(position=position)
    result = await ex.execute_withdraw("Aave V3", "USDC", Decimal(tracked))
    assert result["success"] is True
    asset, amount, to = ex.aave_pool.functions.withdraw.call_args.args
    assert (asset, to) == (USDC, WALLET)
    return amount


@pytest.mark.parametrize("tracked", ["110.80", "110.79", "110.75"])
async def test_whole_position_uses_withdraw_all(tracked):
    """Positions are tracked in cents. Rounded up, an exact amount is above the
    balance and Aave reverts; rounded down, it strands dust."""
    assert await _requested(tracked, position="110.797") == AAVE_WITHDRAW_ALL


async def test_partial_withdrawal_stays_exact():
    assert await _requested("50", position="110.797") == usdc("50")


async def test_request_far_above_the_position_is_refused():
    """Not rounding: the books are wrong, so do not guess."""
    ex = _aave(position="50")
    with pytest.raises(ValueError, match="exceeds"):
        await ex.execute_withdraw("Aave V3", "USDC", Decimal("110.80"))
    ex.wallet.send_transaction.assert_not_awaited()
