"""Ranking score: conservative yield, minus a penalty for a tight market."""

from decimal import Decimal

import pytest

from src.strategies.net_yield import NetYieldPolicy

D = Decimal
POLICY = NetYieldPolicy()


def _meta(realized="5", utilization="0.5", **extra):
    return {"realized_apy": realized, "utilization": utilization, **extra}


@pytest.mark.parametrize(
    "spot, realized, expected",
    [("16", "4", "4"), ("4", "16", "4"), ("4", "4", "4"), ("4", "-1", "-1")],
)
def test_yield_is_the_lower_of_spot_and_realized(spot, realized, expected):
    result = POLICY.assess(D(spot), _meta(realized))
    assert result.expected_apy == result.score == D(expected)


def test_rewards_count_half():
    assert POLICY.assess(D(4), _meta("5", reward_apy=D(3))).expected_apy == D("5.5")


@pytest.mark.parametrize("reward", ["-1", "nan", object()])
def test_unusable_reward_counts_as_nothing(reward):
    assert POLICY.assess(D(4), _meta("5", reward_apy=reward)).expected_apy == D(4)


@pytest.mark.parametrize(
    "utilization, points",
    [("0", "0"), ("0.85", "0"), ("0.885", "1.5"), ("0.92", "3"), ("0.99", "6")],
)
def test_utilization_penalty(utilization, points):
    result = POLICY.assess(D(10), _meta("10", utilization))
    assert result.penalty == D(points)
    assert result.expected_apy == D(10)  # what we expect to earn is unchanged
    assert result.score == D(10) - D(points)


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        {},
        {"utilization": "0.5"},
        {"realized_apy": None, "utilization": "0.5"},
        {"realized_apy": "nan", "utilization": "0.5"},
        {"realized_apy": "4"},
        {"realized_apy": "4", "utilization": None},
        {"realized_apy": True, "utilization": "0.5"},
    ],
)
def test_missing_history_or_utilization_has_no_score(metadata):
    assert POLICY.assess(D(16), metadata) is None


def test_unusable_spot_has_no_score():
    assert POLICY.assess(D("nan"), _meta()) is None


def test_rejects_a_nonsense_policy():
    with pytest.raises(ValueError):
        NetYieldPolicy(penalty_from=D("0.95"), penalty_full_at=D("0.92"))
    with pytest.raises(ValueError):
        NetYieldPolicy(reward_weight=D("1.5"))
