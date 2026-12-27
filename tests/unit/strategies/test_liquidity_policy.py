"""Liquidity gates: when a venue may take a deposit, and when a held one must go.

Regression background: Moonwell's USDC market was drained on 2026-08-27 (cash 0,
utilization 1.02) but kept advertising ~16% APY, so an APY-only ranking read a
frozen market as the best venue.
"""

from dataclasses import fields
from decimal import Decimal

import pytest

from src.strategies.liquidity_policy import (
    LiquidityPolicy,
    LiquidityVerdict,
    VenueLiquidity,
    Withdrawability,
    classify_withdrawability,
)

POLICY = LiquidityPolicy()
POSITION = Decimal("110")


def _liq(withdrawable, utilization) -> VenueLiquidity:
    return VenueLiquidity.from_metadata(
        {"withdrawable_usd": withdrawable, "utilization": utilization}
    )


HEALTHY = _liq(Decimal("20000000"), Decimal("0.85"))
FROZEN = _liq(Decimal("0"), Decimal("1.02"))


# ===== PARSING =====


@pytest.mark.parametrize(
    "value",
    [None, "n/a", Decimal("NaN"), Decimal("Infinity"), Decimal("-1"), True, object(), float("nan")],
)
def test_unreadable_values_parse_to_none(value):
    liq = _liq(value, value)
    assert liq.withdrawable_usd is None
    assert liq.utilization is None
    assert not liq.is_known


@pytest.mark.parametrize("metadata", [None, {}, object()])
def test_missing_metadata_is_unknown(metadata):
    assert not VenueLiquidity.from_metadata(metadata).is_known


def test_numeric_types_parse_exactly():
    liq = _liq(5, 0.7)
    assert liq.withdrawable_usd == Decimal("5")
    assert liq.utilization == Decimal("0.7")


# ===== ENTER =====


def test_healthy_venue_is_enterable():
    assert POLICY.check_entry(HEALTHY, POSITION).eligible


def test_frozen_market_is_not_enterable():
    check = POLICY.check_entry(FROZEN, POSITION)
    assert not check.eligible
    assert "utilization" in check.reason and "withdrawable" in check.reason


@pytest.mark.parametrize(
    "withdrawable,utilization",
    [(None, Decimal("0.5")), (Decimal("20000000"), None), (None, None)],
)
def test_missing_data_is_never_enterable(withdrawable, utilization):
    check = POLICY.check_entry(_liq(withdrawable, utilization), POSITION)
    assert not check.eligible
    assert "unreadable" in check.reason


@pytest.mark.parametrize(
    "utilization,eligible", [("0.9199", True), ("0.92", False), ("0.93", False)]
)
def test_entry_utilization_boundary(utilization, eligible):
    liq = _liq(Decimal("20000000"), Decimal(utilization))
    assert POLICY.check_entry(liq, POSITION).eligible is eligible


@pytest.mark.parametrize("cash,eligible", [("5000000", True), ("4999999.99", False)])
def test_entry_absolute_floor_boundary(cash, eligible):
    assert POLICY.check_entry(_liq(Decimal(cash), Decimal("0.5")), POSITION).eligible is eligible


@pytest.mark.parametrize("position,eligible", [("8000", True), ("8001", False)])
def test_entry_position_multiple_takes_over_for_large_positions(position, eligible):
    liq = _liq(Decimal("8000000"), Decimal("0.5"))
    assert POLICY.check_entry(liq, Decimal(position)).eligible is eligible


# ===== HELD: WARN / EXIT / HOLD =====


def test_healthy_held_venue_is_ok():
    result = POLICY.assess_held(HEALTHY, POSITION)
    assert result.verdict is LiquidityVerdict.OK
    assert result.high_utilization_streak == 0


@pytest.mark.parametrize("utilization", ["0.92", "0.9499"])
def test_warn_band(utilization):
    liq = _liq(Decimal("20000000"), Decimal(utilization))
    assert POLICY.assess_held(liq, POSITION).verdict is LiquidityVerdict.WARN


def test_exit_on_low_cash_needs_no_second_check():
    assert POLICY.assess_held(FROZEN, POSITION).verdict is LiquidityVerdict.EXIT


@pytest.mark.parametrize("cash,verdict", [("1000000", "OK"), ("999999", "EXIT")])
def test_exit_absolute_floor_boundary(cash, verdict):
    liq = _liq(Decimal(cash), Decimal("0.5"))
    assert POLICY.assess_held(liq, POSITION).verdict is LiquidityVerdict[verdict]


@pytest.mark.parametrize("position,verdict", [("20000", "OK"), ("20001", "EXIT")])
def test_exit_position_multiple_boundary(position, verdict):
    liq = _liq(Decimal("2000000"), Decimal("0.5"))
    assert POLICY.assess_held(liq, Decimal(position)).verdict is LiquidityVerdict[verdict]


def test_exit_on_high_utilization_requires_two_consecutive_checks():
    high = _liq(Decimal("20000000"), Decimal("0.95"))
    first = POLICY.assess_held(high, POSITION)
    assert first.verdict is LiquidityVerdict.WARN
    assert first.high_utilization_streak == 1
    second = POLICY.assess_held(high, POSITION, first.high_utilization_streak)
    assert second.verdict is LiquidityVerdict.EXIT


def test_high_utilization_streak_resets_on_recovery():
    high = _liq(Decimal("20000000"), Decimal("0.96"))
    first = POLICY.assess_held(high, POSITION)
    recovered = POLICY.assess_held(HEALTHY, POSITION, first.high_utilization_streak)
    assert recovered.high_utilization_streak == 0
    again = POLICY.assess_held(high, POSITION, recovered.high_utilization_streak)
    assert again.verdict is LiquidityVerdict.WARN


@pytest.mark.parametrize("liq", [_liq(None, None), _liq(None, Decimal("1.02")), _liq(Decimal("0"), None)])
def test_unreadable_held_venue_holds_and_keeps_streak(liq):
    """An unreadable check is neither an exit signal nor evidence of recovery."""
    result = POLICY.assess_held(liq, POSITION, 1)
    assert result.verdict is LiquidityVerdict.UNKNOWN
    assert result.high_utilization_streak == 1


# ===== WITHDRAWABILITY =====


@pytest.mark.parametrize(
    "liq,expected",
    [
        (HEALTHY, Withdrawability.FULL),
        (_liq(POSITION, Decimal("0.99")), Withdrawability.FULL),
        (_liq(Decimal("109.99"), Decimal("0.99")), Withdrawability.SHORT),
        (FROZEN, Withdrawability.SHORT),
        (_liq(Decimal("0"), None), Withdrawability.SHORT),
        (_liq(None, Decimal("0.5")), Withdrawability.UNKNOWN),
        (_liq(Decimal("20000000"), None), Withdrawability.UNKNOWN),
    ],
)
def test_classify_withdrawability(liq, expected):
    assert classify_withdrawability(liq, POSITION) is expected


# ===== CONFIG =====


def test_from_config_overrides_and_defaults():
    policy = LiquidityPolicy.from_config(
        {"liquidity_enter_max_utilization": 0.8, "liquidity_exit_consecutive_checks": 3}
    )
    assert policy.enter_max_utilization == Decimal("0.8")
    assert policy.exit_consecutive_checks == 3
    assert policy.enter_min_withdrawable_usd == Decimal("5000000")
    assert LiquidityPolicy.from_config({}) == LiquidityPolicy()


@pytest.mark.parametrize(
    "overrides",
    [
        {"liquidity_enter_max_utilization": "0"},
        {"liquidity_enter_max_utilization": "1.5"},
        {"liquidity_enter_max_utilization": "NaN"},
        {"liquidity_enter_min_withdrawable_usd": "-1"},
        {"liquidity_exit_consecutive_checks": 0},
        # Entering a venue that already meets an exit rule would churn.
        {"liquidity_enter_max_utilization": "0.97"},
        {"liquidity_enter_min_withdrawable_usd": "500000"},
        {"liquidity_enter_position_multiple": "50"},
    ],
)
def test_unsafe_config_is_rejected(overrides):
    with pytest.raises(ValueError):
        LiquidityPolicy.from_config(overrides)


# ===== SETTINGS → RUNNER → POLICY =====


def test_settings_defaults_match_policy_defaults():
    from src.utils.config import Settings

    settings = Settings()
    for field in fields(LiquidityPolicy):
        assert getattr(settings, f"liquidity_{field.name}") == field.default


def test_env_override_reaches_the_scanner_config(monkeypatch):
    from scripts.run_autonomous_optimizer import AutonomousRunner

    monkeypatch.setenv("LIQUIDITY_ENTER_MAX_UTILIZATION", "0.88")
    policy = LiquidityPolicy.from_config(AutonomousRunner(dry_run=True)._build_config())
    assert policy == LiquidityPolicy(enter_max_utilization=Decimal("0.88"))
