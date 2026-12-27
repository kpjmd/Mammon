#!/usr/bin/env python3
"""Replay July-December 2026 through MAMMON's decision rules, old and new.

Reads Aave V3, Moonwell and the Gauntlet vault (USDC on Base) from archive
state, then runs the production policy, scoring and profitability code over the
history. Read-only: it holds no key and sends nothing.

    python scripts/backtest_liquidity_policy.py fetch  --data /tmp/history.json
    python scripts/backtest_liquidity_policy.py replay --data /tmp/history.json

`fetch` uses BACKTEST_RPC_URL (an archive node) or the public Base endpoint.
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).parent.parent))

import aiohttp
from eth_abi.abi import decode, encode
from eth_utils.crypto import keccak

from src.agents.optimizer import OptimizerAgent
from src.agents.yield_scanner import YieldOpportunity, split_enterable, split_scored
from src.protocols.morpho_vault import (
    SHARE_PRICE_SAMPLE_SHARES,
    get_vault_spec,
    supply_apr_percent,
    to_assets_down,
)
from src.protocols.realized_yield import annualized_growth
from src.strategies.liquidity_policy import (
    UTILIZATION_KEY,
    WITHDRAWABLE_KEY,
    LiquidityPolicy,
    LiquidityVerdict,
    VenueLiquidity,
)
from src.strategies.net_yield import REALIZED_APY_KEY
from src.strategies.profitability_calculator import ProfitabilityCalculator, TransactionType
from src.strategies.simple_yield import SimpleYieldStrategy
from src.utils.config import DEFAULT_EXIT_PRIORITY_FEE_GWEI, DEFAULT_PRIORITY_FEE_GWEI

PUBLIC_RPC = "https://mainnet.base.org"
MULTICALL = "0xcA11bde05977b3631167028862bE2a173976CA11"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
AAVE_POOL = "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5"
AAVE_ATOKEN = "0x4e65fE4DbA92790696d040ac24Aa414708F5c0AB"
MOONWELL_MARKET = "0xEdc817A28E8B93B03976FBd4a3dDBc9f7D176c22"
VAULT = get_vault_spec("USDC")

MARKET_PARAMS = "(address,address,address,address,uint256)"
MARKET_STATE = "(uint128,uint128,uint128,uint128,uint128,uint128)"
ZERO = "0x" + "00" * 20
MAX_QUEUE = 30  # MetaMorpho's own limit on the withdraw queue

HOUR = 3600
DAY = 24 * HOUR
CYCLE = 2 * HOUR  # the optimizer's cadence; spot rates are read on it
CHECK = 300  # the liquidity monitor's cadence; everything else is read on it
FIRST_DAY = datetime(2026, 6, 27, tzinfo=timezone.utc)  # 72h of history before July
LAST_DAY = datetime(2026, 12, 27, tzinfo=timezone.utc)
# Base went from 2s to 0.2s blocks here, so no interpolation may span it.
FASTER_BLOCKS = datetime(2026, 11, 5, 18, tzinfo=timezone.utc)

Call = Tuple[str, bytes]
Row = Dict[str, Any]


def _call(target: str, signature: str, *args: Any) -> Call:
    types = signature[signature.index("(") + 1 : -1]
    selector = keccak(text=signature)[:4]
    return target, selector + (encode(_split_types(types), list(args)) if types else b"")


def _split_types(types: str) -> List[str]:
    """Split "a,(b,c),d" on its top-level commas."""
    parts, depth, current = [], 0, ""
    for char in types:
        depth += (char == "(") - (char == ")")
        if char == "," and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += char
    return parts + [current]


class Archive:
    """Rate-limited JSON-RPC reader of historical state."""

    def __init__(self, session: aiohttp.ClientSession, url: str, per_second: float) -> None:
        self._session, self._url = session, url
        self._interval = 1 / per_second
        self._next_slot = 0.0
        self._timestamps: Dict[int, int] = {}

    async def _rpc(self, method: str, params: List[Any]) -> Any:
        error = "no attempt"
        for attempt in range(7):
            now = asyncio.get_running_loop().time()
            self._next_slot = max(self._next_slot + self._interval, now)
            await asyncio.sleep(self._next_slot - now)
            try:
                body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
                async with self._session.post(self._url, json=body) as response:
                    reply = await response.json(content_type=None)
                if reply.get("result") is not None:
                    return reply["result"]
                error = str(reply.get("error"))[:200]
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                error = type(e).__name__  # never the message: it can hold the URL
            await asyncio.sleep(0.5 * 2**attempt)
        raise RuntimeError(f"{method} failed: {error}")

    async def timestamp(self, block: int) -> int:
        if block not in self._timestamps:
            header = await self._rpc("eth_getBlockByNumber", [hex(block), False])
            self._timestamps[block] = int(header["timestamp"], 16)
        return self._timestamps[block]

    async def latest(self) -> int:
        return int(await self._rpc("eth_blockNumber", []), 16)

    async def block_at(self, timestamp: int, low: int, high: int, guess: int) -> int:
        """A block at most 2 seconds before a time, between two others.

        Starts from `guess` and then bisects, because block times have changed
        (2s to 0.2s on 2026-11-05).
        """
        while high - low > 1:
            middle = guess if low < guess < high else (low + high) // 2
            guess = 0
            seen = await self.timestamp(middle)
            if 0 <= timestamp - seen <= 2:
                return middle
            if seen <= timestamp:
                low = middle
            else:
                high = middle
        return low

    async def multicall(self, calls: Sequence[Call], block: int) -> List[Optional[bytes]]:
        _, data = _call(MULTICALL, "tryAggregate(bool,(address,bytes)[])", False, list(calls))
        raw = await self._rpc(
            "eth_call", [{"to": MULTICALL, "data": "0x" + data.hex()}, hex(block)]
        )
        results = decode(["(bool,bytes)[]"], bytes.fromhex(raw[2:]))[0]
        return [value if ok and value else None for ok, value in results]

    async def read_all(self, calls: Sequence[Call], block: int) -> List[bytes]:
        """Every result. Public nodes sometimes fail a call that then succeeds."""
        for _ in range(5):
            results = await self.multicall(calls, block)
            values = [value for value in results if value is not None]
            if len(values) == len(calls):
                return values
        failed = [i for i, value in enumerate(results) if value is None]
        raise RuntimeError(f"calls {failed} keep failing at block {block}")


def _uint(raw: bytes) -> int:
    return int.from_bytes(raw[:32], "big")


async def _vault_markets(archive: Archive, blocks: Sequence[int]) -> Dict[bytes, Tuple[Any, ...]]:
    """Every market in the vault's withdraw queue on any of these blocks."""

    async def queue(block: int) -> List[bytes]:
        calls = [_call(VAULT.address, "withdrawQueue(uint256)", i) for i in range(MAX_QUEUE)]
        return [raw for raw in await archive.multicall(calls, block) if raw]

    ids = sorted({i for ids in await asyncio.gather(*map(queue, blocks)) for i in ids})
    calls = [_call(VAULT.morpho, "idToMarketParams(bytes32)", i) for i in ids]
    params = await archive.read_all(calls, blocks[-1])
    return {i: decode([MARKET_PARAMS], raw)[0] for i, raw in zip(ids, params)}


BASE_CALLS: List[Call] = [
    _call(MULTICALL, "getCurrentBlockTimestamp()"),
    _call(USDC, "balanceOf(address)", AAVE_ATOKEN),
    _call(AAVE_ATOKEN, "totalSupply()"),
    _call(AAVE_POOL, "getReserveNormalizedIncome(address)", USDC),
    _call(AAVE_POOL, "getReserveData(address)", USDC),
    _call(MOONWELL_MARKET, "getCash()"),
    _call(MOONWELL_MARKET, "totalBorrows()"),
    _call(MOONWELL_MARKET, "totalReserves()"),
    _call(MOONWELL_MARKET, "supplyRatePerTimestamp()"),
    _call(MOONWELL_MARKET, "exchangeRateCurrent()"),
    _call(VAULT.address, "totalAssets()"),
    _call(VAULT.address, "convertToAssets(uint256)", SHARE_PRICE_SAMPLE_SHARES),
]


async def _sample(
    archive: Archive, block: int, markets: Dict[bytes, Tuple[Any, ...]], with_rates: bool
) -> Row:
    """One block's state. Amounts are raw USDC units, rates are percent."""
    ids = list(markets)
    calls = list(BASE_CALLS)
    for i in ids:
        calls.append(_call(VAULT.morpho, "market(bytes32)", i))
        calls.append(_call(VAULT.morpho, "position(bytes32,address)", i, VAULT.address))
    raw = await archive.read_all(calls, block)
    n = [_uint(value) for value in raw[: len(BASE_CALLS)]]
    aave_rate = int.from_bytes(raw[4][64:96], "big")

    held = []
    for position, i in enumerate(ids):
        market = decode([MARKET_STATE], raw[len(BASE_CALLS) + 2 * position])[0]
        shares = _uint(raw[len(BASE_CALLS) + 2 * position + 1])
        if shares:
            held.append((i, market, to_assets_down(shares, market[0], market[1])))
    liquidity = sum(min(assets, max(m[0] - m[2], 0)) for _, m, assets in held)
    return {
        "ts": n[0],
        "aave": {"cash": n[1], "supply": n[2], "index": n[3], "spot": aave_rate / 1e25},
        "moonwell": {
            "cash": n[5],
            "borrows": n[6],
            "reserves": n[7],
            "index": n[9],
            "spot": n[8] * 31536000 / 1e16,
        },
        "vault": {
            "assets": n[10],
            "index": n[11],
            "liquidity": liquidity,
            "allocated": sum(assets for _, _, assets in held),
            "spot": await _vault_rate(archive, block, markets, held) if with_rates else None,
        },
    }


async def _vault_rate(
    archive: Archive, block: int, markets: Dict[bytes, Tuple[Any, ...]], held: List[Any]
) -> float:
    lent = [h for h in held if markets[h[0]][3] != ZERO]
    signature = f"borrowRateView({MARKET_PARAMS},{MARKET_STATE})"
    calls = [_call(markets[i][3], signature, markets[i], market) for i, market, _ in lent]
    rates = await archive.read_all(calls, block) if calls else []
    earned = sum(
        float(supply_apr_percent(_uint(rate), market[0], market[2], market[5])) * assets
        for rate, (_, market, assets) in zip(rates, lent)
    )
    return float(earned / max(sum(assets for _, _, assets in held), 1))


async def fetch(
    url: str, per_second: float, since: datetime, until: datetime, step: int
) -> List[Row]:
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        archive = Archive(session, url, per_second)
        head = await archive.latest()
        last = min(int(until.timestamp()), await archive.timestamp(head))
        first = int(since.timestamp())
        switch = int(FASTER_BLOCKS.timestamp())
        days = sorted({*range(first, last, DAY), last, *([switch] if first < switch < last else [])})
        anchors: List[Tuple[int, int]] = []
        for day in days:  # in turn: each search is seeded with the last pace seen
            low, guess = 1, 0
            if len(anchors) > 1:
                (t0, b0), (t1, low) = anchors[-2:]
                guess = low + (low - b0) * (day - t1) // (t1 - t0)
            anchors.append((day, await archive.block_at(day, low, head, guess)))
        markets = await _vault_markets(archive, [block for _, block in anchors])
        print(f"{len(anchors)} anchor blocks, {len(markets)} vault markets", flush=True)

        def block_near(ts: int) -> int:
            i = min(bisect_right(days, ts), len(days) - 1) - 1
            (t0, b0), (t1, b1) = anchors[i], anchors[i + 1]
            return b0 + (b1 - b0) * (ts - t0) // (t1 - t0)

        rows: List[Row] = []
        times = range(first, last, step)
        for batch in range(0, len(times), 500):
            rows += await asyncio.gather(
                *(
                    _sample(archive, block_near(ts), markets, with_rates=ts % CYCLE == 0)
                    for ts in times[batch : batch + 500]
                )
            )
            print(f"{len(rows)}/{len(times)} samples", flush=True)
        return rows


# ===== replay =====

AAVE, MOONWELL, MORPHO = "Aave V3", "Moonwell", "Morpho"
FIELDS = {AAVE: "aave", MOONWELL: "moonwell", MORPHO: "vault"}
POSITION = Decimal("110.8")
REALIZED_WINDOW = 72 * HOUR
FALSE_EXIT_WINDOW = 30 * DAY  # an exit was right if the venue ran dry this soon
ETH_USD = Decimal(1600)  # about the price in late December 2026
BASE_FEE_GWEI = Decimal("0.005")
# (withdraw, approve + deposit) gas. Aave and the vault measured on a Base fork;
# Moonwell's deposit from our own receipts, its withdrawal assumed equal.
GAS_UNITS = {AAVE: (169_000, 250_000), MOONWELL: (331_000, 387_000), MORPHO: (396_000, 484_000)}


class OldCalculator(ProfitabilityCalculator):
    """What the gate believed before Stage 4: small gas units, no tip, no approval."""

    DEFAULT_GAS_ESTIMATES = {
        TransactionType.WITHDRAW: 150_000,
        TransactionType.APPROVE: 0,
        TransactionType.SWAP: 200_000,
        TransactionType.DEPOSIT: 150_000,
    }
    FALLBACK_GAS_PRICE_GWEI = Decimal("0.01")


@dataclass(frozen=True)
class Setup:
    """One set of rules to replay."""

    name: str
    venues: Tuple[str, ...]
    old: bool = False  # rank by spot APY, no liquidity gate, no monitor, 1 gwei tip
    min_profit: Decimal = Decimal("0.25")
    min_rebalance: Decimal = Decimal(25)
    exit_checks: int = 2

    @property
    def tip_gwei(self) -> Decimal:
        return Decimal(1) if self.old else DEFAULT_PRIORITY_FEE_GWEI

    def config(self) -> Dict[str, Any]:
        return {
            "supported_protocols": list(self.venues),
            "min_apy_improvement": Decimal("0.25"),
            "min_rebalance_amount": self.min_rebalance,
            "liquidity_exit_consecutive_checks": self.exit_checks,
        }


@dataclass
class Event:
    """One transfer of the position. `cost` is gas, in USD."""

    ts: int
    kind: str  # "move", "exit" or "deploy"
    source: Optional[str]
    target: Optional[str]
    amount: Decimal
    cost: Decimal
    reason: str = ""


@dataclass
class Outcome:
    events: List[Event]
    venue: Optional[str]  # where the money is at the end; None = wallet
    value: Decimal  # on paper, after gas
    withdrawable: Decimal  # what could be taken out at the end

    def of(self, kind: str) -> List[Event]:
        return [event for event in self.events if event.kind == kind]


class _Silent:
    async def log_event(self, *args: Any, **kwargs: Any) -> None:
        """The replay must not write to MAMMON's audit log."""


class History:
    """Samples in time order, seen the way the adapters publish them."""

    def __init__(self, rows: Sequence[Row]) -> None:
        self.rows = sorted(rows, key=lambda row: row["ts"])
        self._times = [row["ts"] for row in self.rows]

    def at(self, ts: int) -> Optional[Row]:
        """The last sample at or before `ts`, unless it is over an hour older."""
        i = bisect_right(self._times, ts) - 1
        return self.rows[i] if i >= 0 and ts - self._times[i] <= HOUR else None

    def between(self, start: int, end: int) -> List[Row]:
        return [row for row in self.rows if start <= row["ts"] < end]

    @staticmethod
    def liquidity(row: Row, venue: str) -> VenueLiquidity:
        state = row[FIELDS[venue]]
        if venue == AAVE:
            cash, used = state["cash"], 1 - Decimal(state["cash"]) / state["supply"]
        elif venue == MOONWELL:
            supplied = state["cash"] + state["borrows"] - state["reserves"]
            cash, used = state["cash"], Decimal(state["borrows"]) / supplied
        else:
            cash, used = state["liquidity"], 1 - Decimal(state["liquidity"]) / state["assets"]
        return VenueLiquidity(Decimal(cash) / 10**6, max(used, Decimal(0)))

    def realized(self, row: Row, venue: str) -> Optional[Decimal]:
        then = self.at(row["ts"] - REALIZED_WINDOW)
        if then is None:
            return None
        field = FIELDS[venue]
        seconds = row["ts"] - then["ts"]
        return annualized_growth(then[field]["index"], row[field]["index"], seconds)

    def opportunity(self, row: Row, venue: str) -> YieldOpportunity:
        liquidity = self.liquidity(row, venue)
        metadata = {
            WITHDRAWABLE_KEY: liquidity.withdrawable_usd,
            UTILIZATION_KEY: liquidity.utilization,
            REALIZED_APY_KEY: self.realized(row, venue),
        }
        spot = Decimal(str(row[FIELDS[venue]]["spot"]))
        return YieldOpportunity(venue, venue, venue, spot, Decimal(0), ["USDC"], metadata)


def _gas(units: int, tip_gwei: Decimal) -> Decimal:
    return units * (BASE_FEE_GWEI + tip_gwei) / 10**9 * ETH_USD


class Replay:
    """Walks one position through history under one Setup."""

    def __init__(self, history: History, setup: Setup, venue: Optional[str]) -> None:
        self.history, self.setup, self.venue = history, setup, venue
        self.value = POSITION
        self.events: List[Event] = []
        self._streak = 0
        config = setup.config()
        self._calculator = (OldCalculator if setup.old else ProfitabilityCalculator)(
            min_annual_gain_usd=setup.min_profit, max_break_even_days=30
        )
        self._strategy = SimpleYieldStrategy(config, self._calculator)
        self._optimizer = OptimizerAgent(config, None, self._strategy)  # type: ignore[arg-type]
        self._optimizer.audit_logger = _Silent()  # type: ignore[assignment]
        self._policy = LiquidityPolicy.from_config(config)

    async def run(self, start: int, end: int, cycles: bool = True) -> Outcome:
        """Check liquidity on every sample; optimize on those with spot rates."""
        rows = self.history.between(start, end)
        previous = rows[0]
        for row in rows:
            if self.venue:
                field = FIELDS[self.venue]
                self.value *= Decimal(row[field]["index"]) / previous[field]["index"]
                if not self.setup.old:
                    self._check_liquidity(row)
            if cycles and row["vault"]["spot"] is not None:
                await self._cycle(row)
            previous = row
        return Outcome(self.events, self.venue, self.value, self._payable(previous))

    def _payable(self, row: Row) -> Decimal:
        if self.venue is None:
            return self.value
        cash = self.history.liquidity(row, self.venue).withdrawable_usd or Decimal(0)
        return min(self.value, cash)

    def _check_liquidity(self, row: Row) -> None:
        assert self.venue is not None
        liquidity = self.history.liquidity(row, self.venue)
        judged = self._policy.assess_held(liquidity, self.value, self._streak)
        self._streak = judged.high_utilization_streak
        # The real monitor takes what is there; here it is all or nothing, which
        # can only make an exit look later than it would be.
        if judged.verdict is LiquidityVerdict.EXIT and self._payable(row) >= self.value:
            self._transfer(row, "exit", None, DEFAULT_EXIT_PRIORITY_FEE_GWEI, judged.reason)

    def _transfer(
        self, row: Row, kind: str, target: Optional[str], tip: Decimal, reason: str
    ) -> None:
        units = GAS_UNITS[self.venue][0] if self.venue else 0
        units += GAS_UNITS[target][1] if target else 0
        cost = _gas(units, tip)
        self.events.append(
            Event(row["ts"], kind, self.venue, target, self.value, cost, reason)
        )
        self.value -= cost
        self.venue, self._streak = target, 0

    async def _cycle(self, row: Row) -> None:
        scan = [self.history.opportunity(row, venue) for venue in self.setup.venues]
        if self.venue is None:
            target = await self._idle_target(scan)
        else:
            target = await self._better_target(scan, self.venue)
            if self._payable(row) < self.value:
                return  # the withdrawal would fail
        if target:
            kind = "move" if self.venue else "deploy"
            self._transfer(row, kind, target, self.setup.tip_gwei, "")

    async def _better_target(self, scan: List[YieldOpportunity], held: str) -> Optional[str]:
        positions = {held: self.value}
        if self.setup.old:
            found = await self._strategy.analyze_opportunities(
                positions, {opp.protocol: opp.apy for opp in scan}
            )
        else:
            found = await self._optimizer.find_rebalance_opportunities(positions, scan)
        return found[0].to_protocol if found else None

    async def _idle_target(self, scan: List[YieldOpportunity]) -> Optional[str]:
        if self.setup.old:
            best = max(scan, key=lambda opp: opp.apy)
            target, apy = best.protocol, best.apy
        else:
            enterable, _ = split_enterable(scan, self._policy, self.value)
            scored, _ = split_scored(enterable)
            if not scored:
                return None
            target, apy = scored[0][0].protocol, scored[0][1].expected_apy
        gain = await self._calculator.calculate_profitability(Decimal(0), apy, self.value)
        return target if gain.is_profitable else None


@dataclass
class ExitReview:
    """Was an exit right, and what did it cost?"""

    event: Event
    lowest_cash: Decimal  # the least the venue could pay out in the next 30 days
    idle_hours: float
    missed_yield: Decimal

    @property
    def ran_dry(self) -> bool:
        """The venue could not have paid us in full: the exit was needed."""
        return self.lowest_cash < self.event.amount

    @property
    def cost(self) -> Decimal:
        return self.event.cost + self.missed_yield


def review_exits(history: History, outcome: Outcome, end: int) -> List[ExitReview]:
    """Judge each exit by what the venue did next.

    Its cost is the gas both ways plus the yield the old venue paid while the
    money sat in the wallet.
    """
    reviews = []
    for i, event in enumerate(outcome.events):
        if event.kind != "exit" or event.source is None:
            continue
        back = outcome.events[i + 1] if i + 1 < len(outcome.events) else None
        until = back.ts if back else end
        later = history.between(event.ts, min(event.ts + FALSE_EXIT_WINDOW, end))
        lowest = min(
            history.liquidity(row, event.source).withdrawable_usd or Decimal(0) for row in later
        )
        idle = history.between(event.ts, until + 1)
        field = FIELDS[event.source]
        growth = Decimal(idle[-1][field]["index"]) / idle[0][field]["index"] - 1
        missed = event.amount * growth + (back.cost if back else 0)
        reviews.append(ExitReview(event, lowest, (until - event.ts) / HOUR, missed))
    return reviews


def _when(ts: int) -> str:
    # Samples are the last block before a round time, so often a second early.
    return datetime.fromtimestamp(ts + 1, timezone.utc).strftime("%m-%d %H:%M")


def _at(month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(datetime(2026, month, day, hour, minute, tzinfo=timezone.utc).timestamp()) - 1


def _print_outcome(title: str, outcome: Outcome) -> None:
    gas = sum((event.cost for event in outcome.events), Decimal(0))
    print(
        f"{title:<46} {outcome.value - POSITION:+7.2f} {outcome.withdrawable:8.2f} "
        f"{gas:6.3f} {len(outcome.of('move')):5} {len(outcome.of('exit')):5}  "
        f"{outcome.venue or 'wallet'}"
    )


def _print_events(history: History, outcome: Outcome, end: int) -> None:
    reviews = {review.event.ts: review for review in review_exits(history, outcome, end)}
    for event in outcome.events:
        line = f"    {_when(event.ts)} {event.kind:<6} {event.source or 'wallet'} -> "
        line += f"{event.target or 'wallet'}, gas ${event.cost:.3f}"
        if event.kind == "exit":
            review = reviews[event.ts]
            line += f" [{event.reason}] {'JUSTIFIED' if review.ran_dry else 'FALSE'}: "
            line += f"venue's 30-day low ${review.lowest_cash:,.0f}, "
            line += f"idle {review.idle_hours:.1f}h, total cost ${review.cost:.3f}"
        print(line)


async def replay(rows: Sequence[Row], exit_checks: int) -> bool:
    """Run every scenario, print the evidence, return whether the criteria hold."""
    history = History(rows)
    start, end = _at(7, 1), history.rows[-1]["ts"] + 1
    everything, live, stage5 = (AAVE, MOONWELL, MORPHO), (AAVE, MOONWELL), (AAVE, MORPHO)
    dear = {"min_profit": Decimal(1), "min_rebalance": Decimal(100)}

    async def walk(setup: Setup, venue: Optional[str], *span: int, **options: Any) -> Outcome:
        return await Replay(history, setup, venue).run(*(span or (start, end)), **options)

    print(f"{_when(start)} to {_when(end)}, ${POSITION}, {exit_checks} checks to exit\n")
    print(f"{'rules, start -> venues':<46} {'gain $':>7} {'can take':>8} {'gas $':>6} moves exits  ends in")
    runs: Dict[str, Outcome] = {}
    for name, venues, venue, extra in (
        ("old, today's thresholds, Moonwell -> live", live, MOONWELL, {"old": True, **dear}),
        ("old, Stage 5 thresholds, Moonwell -> live", live, MOONWELL, {"old": True}),
        ("new, Moonwell -> live", live, MOONWELL, {}),
        ("new, Moonwell -> all three", everything, MOONWELL, {}),
        ("old, today's thresholds, Aave -> Stage 5", stage5, AAVE, {"old": True, **dear}),
        ("old, Stage 5 thresholds, Aave -> Stage 5", stage5, AAVE, {"old": True}),
        ("new, today's thresholds, Aave -> Stage 5", stage5, AAVE, dict(dear)),
        ("new, Aave -> Stage 5", stage5, AAVE, {}),
        ("new, idle -> Stage 5", stage5, None, {}),
        ("new, Aave -> Aave only", (AAVE,), AAVE, {}),
        ("new, Morpho -> Morpho only", (MORPHO,), MORPHO, {}),
    ):
        setup = Setup(name, venues, exit_checks=exit_checks, **extra)
        runs[name] = await walk(setup, venue)
        _print_outcome(name, runs[name])
    for name, outcome in runs.items():
        print(f"\n{name}")
        _print_events(history, outcome, end)

    monitor = Setup("monitor", (MOONWELL,), exit_checks=exit_checks)
    drain = await walk(monitor, MOONWELL, _at(8, 27), _at(8, 28), cycles=False)
    spike_rules = Setup("spike", stage5, exit_checks=exit_checks)
    spike = await walk(spike_rules, MORPHO, _at(11, 18), _at(11, 21))
    print("\nMoonwell on 08-27, monitor only")
    _print_events(history, drain, _at(8, 28))
    print("Holding the Gauntlet vault, 11-18 to 11-21")
    _print_events(history, spike, _at(11, 21))

    def left_in_time(outcome: Outcome) -> bool:
        left = [e.ts for e in outcome.events if e.source == MOONWELL]
        entered = [e.ts for e in outcome.events if e.target == MOONWELL]
        return bool(left) and max(left) < _at(8, 28) and all(ts < max(left) for ts in entered)

    window = (_at(8, 27, 9, 30), _at(8, 27, 10, 33))
    starts = [runs["new, Moonwell -> live"], runs["new, Moonwell -> all three"]]
    results = {
        "(a) leaves Moonwell before 08-28, never returns": all(map(left_in_time, starts)),
        "(b) monitor exits 08-27 between 09:30 and 10:33": len(drain.events) == 1
        and window[0] <= drain.events[0].ts <= window[1],
        "(c) Gauntlet spike: no move for yield": not spike.of("move"),
        "(c) Gauntlet spike: no safety exit": not spike.of("exit"),
    }
    print()
    for criterion, passed in results.items():
        print(f"{'PASS' if passed else 'FAIL'}  {criterion}")
    return all(results.values())


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("fetch", "replay"))
    parser.add_argument("--data", type=Path, required=True, help="history file (JSON)")
    parser.add_argument("--rps", type=float, default=10, help="fetch: requests per second")
    parser.add_argument("--since", type=_utc, default=FIRST_DAY, help="fetch: first time (UTC)")
    parser.add_argument("--until", type=_utc, default=LAST_DAY, help="fetch: last time (UTC)")
    parser.add_argument("--step", type=int, default=CHECK, help="fetch: seconds between samples")
    parser.add_argument("--exit-checks", type=int, default=2, help="replay: checks to exit")
    args = parser.parse_args()
    if args.command == "fetch":
        url = os.environ.get("BACKTEST_RPC_URL", PUBLIC_RPC)
        rows = asyncio.run(fetch(url, args.rps, args.since, args.until, args.step))
        args.data.write_text(json.dumps(rows))
        print(f"{len(rows)} samples written to {args.data}")
        return
    logging.disable(logging.CRITICAL)  # the rules log every decision, thousands of times
    if not asyncio.run(replay(json.loads(args.data.read_text()), args.exit_checks)):
        sys.exit(1)


if __name__ == "__main__":
    main()
