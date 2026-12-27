"""72h realized APY from index growth between two blocks found by timestamp."""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from src.protocols.realized_yield import (
    HISTORY_TOLERANCE_SECONDS,
    annualized_growth,
    block_before,
    read_realized_apy,
)

HOUR = 3600
YEAR = 365 * 24 * HOUR
NOW = 1_798_000_000


class Chain:
    """Blocks 2s apart until `switch`, then 5 per second, like Base."""

    def __init__(self, switch_age: int = 48 * HOUR, slow_blocks: int = 500_000) -> None:
        self.switch_time = NOW - switch_age
        self.slow_blocks = slow_blocks
        self.head = slow_blocks + switch_age * 5
        self.reads = 0
        self.eth = SimpleNamespace(get_block=self._get_block)

    def time_of(self, number: int) -> int:
        if number <= self.slow_blocks:
            return self.switch_time - 2 * (self.slow_blocks - number)
        return self.switch_time + (number - self.slow_blocks) // 5

    def _get_block(self, block):
        self.reads += 1
        number = self.head if block == "latest" else block
        return {"number": number, "timestamp": self.time_of(number)}


@pytest.mark.parametrize("age", [1 * HOUR, 47 * HOUR, 49 * HOUR, 72 * HOUR, 200 * HOUR])
def test_block_is_found_by_time_across_a_block_time_change(age):
    chain = Chain()
    number, timestamp = block_before(chain, NOW - age, chain.head)
    assert timestamp == chain.time_of(number)
    assert 0 <= NOW - age - timestamp <= HISTORY_TOLERANCE_SECONDS
    assert chain.reads < 30


def test_no_block_that_old_raises():
    with pytest.raises(ValueError, match="no block"):
        block_before(Chain(), NOW - 10 * YEAR, Chain().head)


def test_growth_is_annualized_linearly():
    """Same convention as the adapters' spot rates (APR, not compounded)."""
    three_days = 72 * HOUR
    now = 10**27 + 10**27 * 5 * three_days // (100 * YEAR)
    assert annualized_growth(10**27, now, three_days) == pytest.approx(Decimal(5), abs=Decimal("1e-9"))
    assert annualized_growth(100, 99, YEAR) == Decimal(-1)  # realized bad debt


@pytest.mark.parametrize("then, now, seconds", [(0, 1, 1), (1, 0, 1), (1, 1, 0), (1, 1, -5)])
def test_meaningless_inputs_raise(then, now, seconds):
    with pytest.raises(ValueError):
        annualized_growth(then, now, seconds)


def test_realized_apy_uses_the_blocks_actual_timestamps():
    chain = Chain()
    seen = []

    def index(block: int) -> int:
        seen.append(block)
        elapsed = chain.time_of(block) - (NOW - 1000 * HOUR)
        return 10**27 + 10**27 * 4 * elapsed // (100 * YEAR)

    apy = read_realized_apy(chain, index, "test")
    old, recent = sorted(seen)
    assert chain.time_of(recent) - chain.time_of(old) == pytest.approx(72 * HOUR, abs=700)
    assert apy == pytest.approx(Decimal("3.98"), abs=Decimal("0.03"))  # over an index > 1


@pytest.mark.parametrize("failing", ["old", "recent", "header", "zero"])
def test_missing_history_is_none(failing):
    """No archive state, a lagging replica or a bad value: unknown, never a guess."""
    chain = Chain()

    def index(block: int) -> int:
        is_old = chain.time_of(block) < NOW - 24 * HOUR
        if (failing == "old" and is_old) or (failing == "recent" and not is_old):
            raise RuntimeError("missing trie node")
        return 0 if failing == "zero" else 10**27

    if failing == "header":
        chain.eth.get_block = lambda block: (_ for _ in ()).throw(RuntimeError("rpc down"))
    assert read_realized_apy(chain, index, "test") is None
