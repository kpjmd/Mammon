"""What a lending venue actually paid over the last 72 hours.

A spot rate is one instant: it jumps when a market is squeezed, which is when it
says least about the future. Every venue also carries an index that only grows
by interest really credited to suppliers (Aave's normalized income, Moonwell's
exchange rate, a vault's share price). Comparing it with its value 72 hours ago
gives the realized rate, with no history table to lose.

Blocks are found by timestamp, never by a fixed block time: Base went from 2s to
0.2s per block on 2026-11-05.
"""

from decimal import Decimal
from typing import Any, Callable, Optional, Tuple

from src.utils.logger import get_logger

logger = get_logger(__name__)

SECONDS_PER_YEAR = 31536000
REALIZED_WINDOW_SECONDS = 72 * 3600
# The real timestamps are used, so any block this close to 72h ago will do.
HISTORY_TOLERANCE_SECONDS = 600
# "Now" is read a few seconds back: a replica may not have the very latest block.
HEAD_LAG_BLOCKS = 25


def annualized_growth(index_then: int, index_now: int, seconds: int) -> Decimal:
    """Growth between two index readings as a linear yearly rate, in percent."""
    if index_then <= 0 or index_now <= 0 or seconds <= 0:
        raise ValueError(f"cannot annualize {index_then} -> {index_now} over {seconds}s")
    growth = Decimal(index_now) / Decimal(index_then) - 1
    return growth * SECONDS_PER_YEAR / seconds * 100


def block_before(w3: Any, timestamp: int, high: int) -> Tuple[int, int]:
    """(number, timestamp) of a block at most 10 minutes before `timestamp`."""
    low = 0
    while high - low > 1:
        middle = (low + high) // 2
        seen = int(w3.eth.get_block(middle)["timestamp"])
        if seen > timestamp:
            high = middle
        elif timestamp - seen <= HISTORY_TOLERANCE_SECONDS:
            return middle, seen
        else:
            low = middle
    raise ValueError(f"no block found shortly before {timestamp}")


def read_realized_apy(w3: Any, read_index: Callable[[int], int], venue: str) -> Optional[Decimal]:
    """Realized 72h supply rate in percent; None if any part of it is unreadable.

    Args:
        w3: Web3 on a node that serves state from 72 hours ago.
        read_index: Reads the venue's supply index at a block number.
        venue: Name for the log.
    """
    try:
        recent = w3.eth.get_block(int(w3.eth.get_block("latest")["number"]) - HEAD_LAG_BLOCKS)
        number, now = int(recent["number"]), int(recent["timestamp"])
        old_number, then = block_before(w3, now - REALIZED_WINDOW_SECONDS, number)
        return annualized_growth(read_index(old_number), read_index(number), now - then)
    except Exception as e:  # noqa: BLE001 - unknown history blocks deposits, not the scan
        logger.warning(f"{venue}: 72h realized APY unavailable ({type(e).__name__}); not ranked")
        return None
