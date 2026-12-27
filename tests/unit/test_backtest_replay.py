"""The backtest replay itself, on histories small enough to check by hand."""

from decimal import Decimal

import pytest

from scripts.backtest_liquidity_policy import (
    AAVE,
    CYCLE,
    DAY,
    HOUR,
    MOONWELL,
    MORPHO,
    History,
    Replay,
    Setup,
    review_exits,
)

D = Decimal
M = 10**6
START = 1_800_000_000 // CYCLE * CYCLE
YEAR = 365 * DAY
STEP = 300


def _rows(days, rates=(4, 4, 4), used=lambda venue, t: 0.5, supply=100_000_000 * M):
    """Steady yields for 72h of lead-in plus `days`; `used(venue, t)` is utilization."""
    rows = []
    for t in range(-3 * DAY, days * DAY, STEP):
        index = [int(10**27 * (1 + r / 100 * (t + 3 * DAY) / YEAR)) for r in rates]
        cash = [int(supply * (1 - used(v, t))) for v in ("aave", "moonwell", "vault")]
        rows.append(
            {
                "ts": START + t,
                "aave": {"cash": cash[0], "supply": supply, "index": index[0], "spot": rates[0]},
                "moonwell": {
                    "cash": cash[1],
                    "borrows": supply - cash[1],
                    "reserves": 0,
                    "index": index[1],
                    "spot": rates[1],
                },
                "vault": {
                    "assets": supply,
                    "index": index[2],
                    "liquidity": cash[2],
                    "allocated": supply,
                    "spot": rates[2] if t % CYCLE == 0 else None,
                },
            }
        )
    return rows


async def _run(rows, setup, venue, days, **options):
    history = History(rows)
    end = START + days * DAY
    outcome = await Replay(history, setup, venue).run(START, end, **options)
    return history, outcome, end


async def test_position_earns_the_index_growth_of_its_venue():
    _, outcome, _ = await _run(_rows(10), Setup("hold", (AAVE,)), AAVE, 10)
    assert outcome.events == []
    assert float(outcome.value - D("110.8")) == pytest.approx(110.8 * 0.04 * 10 / 365, rel=1e-2)


async def test_new_rules_move_once_for_a_better_venue_and_pay_gas():
    _, outcome, _ = await _run(_rows(2, (4, 4, 5)), Setup("new", (AAVE, MORPHO)), AAVE, 2)
    (move,) = outcome.events
    assert (move.kind, move.source, move.target) == ("move", AAVE, MORPHO)
    assert D("0.01") < move.cost < D("0.05")


async def test_old_rules_pay_the_one_gwei_tip():
    _, outcome, _ = await _run(
        _rows(1, (4, 4, 5)), Setup("old", (AAVE, MORPHO), old=True), AAVE, 1
    )
    assert outcome.events[0].cost > D(1)


async def test_new_rules_wait_for_72h_of_history():
    rows = [row for row in _rows(1, (4, 4, 5)) if row["ts"] >= START]
    _, outcome, _ = await _run(rows, Setup("new", (AAVE, MORPHO)), AAVE, 1)
    assert outcome.events == []


async def test_drained_venue_traps_the_old_rules_and_not_the_new():
    def drain(venue, t):
        """Falls through the exit floor at 3h, empty from 4h on."""
        if venue != "moonwell" or t < 3 * HOUR:
            return 0.5
        return 0.995 if t < 4 * HOUR else 1.0

    rows = _rows(1, (4, 9, 4), drain)
    venues = (AAVE, MOONWELL)
    _, old, _ = await _run(rows, Setup("old", venues, old=True), MOONWELL, 1)
    assert old.venue == MOONWELL and old.withdrawable == 0

    history, new, end = await _run(rows, Setup("new", venues), MOONWELL, 1)
    leave, deploy = new.events
    assert (leave.kind, leave.ts) == ("exit", START + 3 * HOUR)
    assert (deploy.kind, deploy.target) == ("deploy", AAVE)
    assert new.withdrawable == new.value
    (review,) = review_exits(history, new, end)
    assert review.ran_dry


async def test_false_exit_is_reported_with_gas_and_missed_yield():
    def spike(venue, t):
        return 0.94 + 0.02 * (HOUR < t <= HOUR + 2 * STEP) if 0 < t < DAY else 0.5

    history, outcome, end = await _run(_rows(2, used=spike), Setup("new", (AAVE,)), AAVE, 2)
    leave, back = outcome.events
    assert leave.ts == START + HOUR + 2 * STEP  # the second reading at 96%
    assert back.ts == START + DAY  # above the 92% entry line until then
    (review,) = review_exits(history, outcome, end)
    assert not review.ran_dry and review.lowest_cash == 4_000_000
    assert review.idle_hours == pytest.approx(22.8, abs=0.1)
    idle_yield = 110.8 * 0.04 * review.idle_hours / 24 / 365
    assert float(review.cost - leave.cost - back.cost) == pytest.approx(idle_yield, rel=0.02)


async def test_more_checks_ride_out_the_same_spike():
    def spike(venue, t):
        return 0.96 if HOUR < t <= HOUR + 2 * STEP else 0.5

    setup = Setup("new", (AAVE,), exit_checks=3)
    _, outcome, _ = await _run(_rows(1, used=spike), setup, AAVE, 1)
    assert outcome.events == []
