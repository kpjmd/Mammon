"""Liquidity monitor: leave a held venue while it can still pay.

Uses the real ScheduledOptimizer, policy and position tracker; only the venue
reads and the withdrawal are faked. DRAINING is Moonwell's USDC market as read
from chain at 09:35 UTC on 2026-08-27, an hour before its cash was gone.
"""

import json
from decimal import Decimal
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.liquidity_monitor import LiquidityMonitor, MonitorConfig
from src.data.database import Database
from src.data.models import Decision, Transaction
from src.protocols.base import HeldVenueState
from src.strategies.liquidity_policy import LiquidityPolicy, LiquidityVerdict
from tests.unit.agents.test_liquidity_gate import (
    AAVE,
    HEALTHY,
    MOONWELL_FROZEN,
    WALLET,
    _executed,
    _loop,
    _no_rpc_lag_waits,
    _opp,
)

__all__ = ["_no_rpc_lag_waits"]  # autouse fixture, used by importing it

HEALTHY_VENUE = ("2714661", "0.807")
DRAINING = ("333357", "0.978")
TIGHT = ("23000000", "0.93")
SQUEEZED = ("23000000", "0.96")  # plenty of cash, but utilization above the exit line
EMPTY = ("0", "1.02")


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class Venue:
    """A lending venue whose on-chain state the test sets."""

    def __init__(self, name: str = "Moonwell", position: str = "110.77", state=HEALTHY_VENUE):
        self.name = name
        self.position = Decimal(position)
        self.set(state)
        self.error: Optional[Exception] = None
        self.get_user_balance = AsyncMock(side_effect=lambda *_: self.position)

    def set(self, state) -> None:
        self.cash, self.utilization = (None if v is None else Decimal(v) for v in state)

    async def read_held_state(self, token: str, wallet: str) -> HeldVenueState:
        assert (token, wallet) == ("USDC", WALLET)
        if self.error:
            raise self.error
        pool = f"{self.name.lower()}-usdc"
        return HeldVenueState(pool, self.position, self.cash, self.utilization)


def _exited(venue: Venue, out: Optional[str] = None) -> Dict[str, Any]:
    amount = Decimal(out) if out else venue.position
    venue.position -= amount
    return {
        "success": True,
        "tx_hash": f"0xexit{venue.position}",
        "amount_out": amount,
        "remaining": venue.position,
        "gas_used": 200_000,
    }


class Harness:
    """A live-mode optimizer with auto exit on, and a clock the test moves."""

    def __init__(self, tmp_path, *venues: Venue, **config):
        config = {"liquidity_auto_exit": True, **config}
        self.opt = _loop(tmp_path, [], **config)
        self.clock = Clock()
        monitor = self.opt._liquidity_monitor
        monitor._clock = monitor.state._clock = self.clock
        self.opt.yield_scanner.protocols = list(venues)
        self.exit = AsyncMock(side_effect=lambda *_: _exited(venues[0]))
        self.opt.rebalance_executor.protocol_executor.exit_position = self.exit

    async def check(self) -> bool:
        self.clock.now += 300
        return await self.opt.check_held_liquidity()

    @property
    def critical(self):
        return [c.args for c in self.opt._alerts.critical.await_args_list]


# ===== when to exit =====


async def test_draining_market_is_exited_on_the_first_check(tmp_path):
    venue = Venue(state=DRAINING)
    h = Harness(tmp_path, venue)
    assert await h.check() is True
    h.exit.assert_awaited_once_with("Moonwell", "USDC", Decimal("5"))
    [(title, message)] = h.critical
    assert "Left Moonwell" in title and "110.77" in title
    assert "withdrawable $333,357 < $1,000,000" in message

    # The position is read from chain each time, so there is no second exit.
    await h.check()
    assert h.exit.await_count == 1


async def test_healthy_venue_is_left_alone(tmp_path):
    h = Harness(tmp_path, Venue())
    for _ in range(5):
        await h.check()
    h.exit.assert_not_awaited()
    assert h.critical == [] and h.opt._alerts.warn.await_count == 0


async def test_high_utilization_needs_two_checks_in_a_row(tmp_path):
    venue = Venue("Aave V3", state=SQUEEZED)
    h = Harness(tmp_path, venue)
    await h.check()
    venue.set(HEALTHY_VENUE)
    await h.check()
    venue.set(SQUEEZED)
    await h.check()
    h.exit.assert_not_awaited()
    await h.check()
    h.exit.assert_awaited_once()


async def test_checks_before_the_interval_do_nothing(tmp_path):
    """Two reads seconds apart must not count as two consecutive checks."""
    venue = Venue("Aave V3", state=SQUEEZED)
    h = Harness(tmp_path, venue)
    await h.check()
    for _ in range(29):
        h.clock.now += 10
        assert await h.opt.check_held_liquidity() is False
    h.exit.assert_not_awaited()
    h.clock.now += 10
    assert await h.opt.check_held_liquidity() is True
    h.exit.assert_awaited_once()


async def test_tight_venue_warns_once_a_day_and_holds(tmp_path):
    h = Harness(tmp_path, Venue("Aave V3", state=TIGHT))
    for _ in range(4):
        await h.check()
    assert h.opt._alerts.warn.await_count == 1
    h.clock.now += 86400
    await h.check()
    assert h.opt._alerts.warn.await_count == 2
    h.exit.assert_not_awaited()


async def test_position_not_worth_its_gas_is_ignored(tmp_path):
    h = Harness(tmp_path, Venue(position="4.99", state=DRAINING))
    await h.check()
    h.exit.assert_not_awaited()
    assert h.critical == []


async def test_venues_without_the_read_are_skipped(tmp_path):
    aerodrome = MagicMock(spec=["name", "get_user_balance"])
    venue = Venue(state=DRAINING)
    h = Harness(tmp_path, venue)
    h.opt.yield_scanner.protocols = [aerodrome, venue]
    await h.check()
    h.exit.assert_awaited_once()


# ===== nothing to withdraw =====


async def test_frozen_market_sends_nothing_and_alerts_once(tmp_path):
    h = Harness(tmp_path, Venue(state=EMPTY))
    for _ in range(5):
        await h.check()
    h.exit.assert_not_awaited()
    [(title, _)] = h.critical
    assert "not fully withdrawable" in title


async def test_frozen_alert_is_not_repeated_after_the_cycle_sent_it(tmp_path):
    venue = Venue(state=EMPTY)
    h = Harness(tmp_path, venue)
    h.opt.yield_scanner.scan_all_protocols.return_value = [MOONWELL_FROZEN]
    await h.opt._execute_optimization_cycle()
    await h.check()
    assert len(h.critical) == 1


async def test_partial_exit_reports_the_rest_and_retries(tmp_path):
    venue = Venue(state=("40", "0.99"))
    h = Harness(tmp_path, venue)
    h.exit.side_effect = lambda *_: _exited(venue, "40")
    await h.check()
    title, message = h.critical[0]
    assert title == "Withdrew 40.00 USDC from Moonwell, not all of it"
    assert "70.77 USDC is still there" in message
    await h.check()
    assert h.exit.await_count == 2


# ===== what blocks a withdrawal =====


async def test_off_by_default_alerts_but_never_sends(tmp_path):
    h = Harness(tmp_path, Venue(state=DRAINING), liquidity_auto_exit=False)
    for _ in range(3):
        await h.check()
    h.exit.assert_not_awaited()
    [(title, message)] = h.critical
    assert title == "Withdraw from Moonwell now" and "LIQUIDITY_AUTO_EXIT" in message


@pytest.mark.parametrize("value", [None, "true", 1, "false"])
def test_only_a_real_true_enables_sending(value):
    assert MonitorConfig.from_config({"liquidity_auto_exit": value}).auto_exit is False


async def test_blocked_exit_alert_repeats_after_six_hours(tmp_path):
    h = Harness(tmp_path, Venue(state=DRAINING), liquidity_auto_exit=False)
    await h.check()
    h.clock.now += 6 * 3600
    await h.check()
    assert len(h.critical) == 2


async def test_tripped_breaker_blocks_the_exit_and_says_so(tmp_path):
    h = Harness(tmp_path, Venue(state=DRAINING))
    h.opt.breaker.is_tripped = lambda: True
    await h.check()
    h.exit.assert_not_awaited()
    assert "circuit breaker" in h.critical[0][1]


async def test_dry_run_never_sends(tmp_path):
    h = Harness(tmp_path, Venue(state=DRAINING), dry_run_mode=True)
    await h.check()
    h.exit.assert_not_awaited()
    assert h.critical == []


async def test_daily_quota_stops_repeated_sends(tmp_path):
    venue = Venue(position="1000", state=("40", "0.99"))
    h = Harness(tmp_path, venue, liquidity_exit_max_tx_per_day=2)
    h.exit.side_effect = lambda *_: _exited(venue, "40")
    for _ in range(5):
        await h.check()
    assert h.exit.await_count == 2
    assert "limit of 2" in h.critical[-1][1]
    h.clock.now += 86400
    await h.check()
    assert h.exit.await_count == 3


async def test_exit_ignores_the_daily_rebalance_cap(tmp_path):
    h = Harness(tmp_path, Venue(state=DRAINING), max_rebalances_per_day=0)
    await h.check()
    h.exit.assert_awaited_once()


# ===== failures =====


async def test_failed_send_alerts_once_and_retries_without_using_quota(tmp_path):
    h = Harness(tmp_path, Venue(state=DRAINING), liquidity_exit_max_tx_per_day=1)
    h.exit.side_effect = ValueError("Gas price too high")
    for _ in range(3):
        await h.check()
    assert h.exit.await_count == 3
    [(title, message)] = h.critical
    assert "failed" in title and "Gas price too high" in message


async def test_failed_transaction_uses_quota(tmp_path):
    h = Harness(tmp_path, Venue(state=DRAINING), liquidity_exit_max_tx_per_day=1)
    h.exit.side_effect = None
    h.exit.return_value = {"success": False, "tx_hash": "0xbad", "error": "moved no funds"}
    for _ in range(3):
        await h.check()
    assert h.exit.await_count == 1


async def test_one_unreadable_check_is_not_news_three_are(tmp_path):
    venue = Venue("Aave V3")
    h = Harness(tmp_path, venue)
    h.opt.yield_scanner.scan_all_protocols.return_value = [AAVE]
    await h.opt.reconcile_positions()  # so the position is on record
    venue.error = ConnectionError("rpc down")
    await h.check()
    await h.check()
    assert h.critical == []
    for _ in range(3):
        await h.check()
    [(title, message)] = h.critical
    assert "Cannot check Aave V3" in title and "$110.77" in message
    h.exit.assert_not_awaited()


async def test_unreadable_liquidity_never_triggers_an_exit(tmp_path):
    h = Harness(tmp_path, Venue(state=(None, None)))
    for _ in range(4):
        await h.check()
    h.exit.assert_not_awaited()


async def test_unreadable_venue_we_do_not_hold_is_silent(tmp_path):
    other = Venue("Morpho")
    other.error = ConnectionError("rpc down")
    h = Harness(tmp_path, other)
    for _ in range(5):
        await h.check()
    assert h.critical == []


async def test_one_unreadable_venue_does_not_hide_another(tmp_path):
    broken, draining = Venue("Aave V3"), Venue(state=DRAINING)
    broken.error = ConnectionError("rpc down")
    h = Harness(tmp_path, draining)
    h.opt.yield_scanner.protocols = [broken, draining]
    await h.check()
    h.exit.assert_awaited_once()


async def test_price_outage_does_not_stop_the_monitor(tmp_path):
    h = Harness(tmp_path, Venue(state=DRAINING))
    h.opt.yield_scanner.price_oracle.get_price = AsyncMock(side_effect=RuntimeError("stale"))
    await h.check()
    h.exit.assert_awaited_once()


async def test_no_wallet_address_is_an_error_not_a_pass(tmp_path):
    h = Harness(tmp_path, Venue(state=DRAINING))
    h.opt.wallet_manager.address = None
    with pytest.raises(ValueError):
        await h.check()


# ===== records =====


async def test_exit_is_recorded_and_the_position_row_closed(tmp_path):
    venue = Venue(state=DRAINING)
    h = Harness(tmp_path, venue)
    h.opt.database = Database(f"sqlite:///{tmp_path}/rows.db")
    h.opt.database.create_all_tables()
    h.opt.yield_scanner.scan_all_protocols.return_value = [MOONWELL_FROZEN]
    await h.opt.reconcile_positions()
    assert await h.opt._get_current_positions() == {"Moonwell": Decimal("110.77")}

    await h.check()

    assert await h.opt._get_current_positions() == {}
    async with h.opt.database.get_session() as session:
        [tx] = session.query(Transaction).all()
        [decision] = session.query(Decision).all()
    assert (tx.operation, tx.from_protocol, tx.status) == (
        "liquidity_exit",
        "Moonwell",
        "completed",
    )
    assert decision.decision_type == "liquidity_exit" and "$333,357" in decision.rationale


# ===== state file =====


def _monitor(path, clock):
    config = MonitorConfig(state_file=str(path), max_exit_tx_per_day=1)
    return LiquidityMonitor(config, LiquidityPolicy(), clock, clock)


def test_quota_and_alert_memory_survive_a_restart(tmp_path):
    clock, path = Clock(), tmp_path / "s.json"
    first = _monitor(path, clock)
    first.state.record_exit()
    assert first.state.is_news("Moonwell:warn")
    second = _monitor(path, clock)
    assert not second.exit_quota_left()
    assert not second.state.is_news("Moonwell:warn")
    clock.now += 86401
    assert second.exit_quota_left() and second.state.is_news("Moonwell:warn")


@pytest.mark.parametrize("content", ["{corrupt", "[]", json.dumps({"exit_times": ["x"]})])
def test_unreadable_state_still_allows_a_bounded_number_of_exits(tmp_path, content):
    path = tmp_path / "s.json"
    path.write_text(content)
    monitor = _monitor(path, Clock())
    assert monitor.exit_quota_left()
    monitor.state.record_exit()
    assert not _monitor(path, Clock()).exit_quota_left()


async def test_check_reports_the_verdict(tmp_path):
    monitor = _monitor(tmp_path / "s.json", Clock())
    [check] = await monitor.check([Venue(state=DRAINING)], "USDC", WALLET, Decimal("1"))
    assert check.assessment.verdict is LiquidityVerdict.EXIT
    assert check.withdrawable_usd == Decimal("110.77")


# ===== rescued USDC in the next cycle =====


async def test_rescued_usdc_is_deployed_despite_a_standing_recommendation(tmp_path):
    """Frozen venue paying less than Aave: the move out is recommended every
    cycle and can never run. It must not keep the rescued part idle."""
    frozen = _opp("Moonwell", "1", MOONWELL_FROZEN.metadata)
    opt = _loop(tmp_path, [frozen, AAVE], idle="50", balances={"Moonwell": "60"})
    await opt._execute_optimization_cycle()
    assert _executed(opt) == [(None, "Aave V3", Decimal("50"))]


async def test_unprofitable_recommendation_does_not_block_idle_deploy(tmp_path):
    weak = _opp("Moonwell", "1", HEALTHY)
    opt = _loop(tmp_path, [weak, AAVE], idle="50", balances={"Moonwell": "60"})
    opt._is_profitable = AsyncMock(return_value=(False, ["too small"]))
    await opt._execute_optimization_cycle()
    assert _executed(opt) == [(None, "Aave V3", Decimal("50"))]


async def test_idle_deploy_waits_when_a_rebalance_ran(tmp_path):
    weak = _opp("Moonwell", "1", HEALTHY)
    opt = _loop(tmp_path, [weak, AAVE], idle="50", balances={"Moonwell": "60"})
    await opt._execute_optimization_cycle()
    assert _executed(opt) == [("Moonwell", "Aave V3", Decimal("60"))]
