"""Dedupe for held-position liquidity alerts: once per state change, persisted."""

from src.strategies.liquidity_policy import Withdrawability as W
from src.utils.liquidity_alerts import HeldLiquidityAlertStore


def _store(tmp_path):
    return HeldLiquidityAlertStore(tmp_path / "liq.json")


def test_alerts_once_per_state_change(tmp_path):
    store = _store(tmp_path)
    states = [W.FULL, W.SHORT, W.SHORT, W.FULL, W.FULL, W.SHORT]
    assert [store.observe("Moonwell", s) for s in states] == [
        False, True, False, False, False, True,
    ]


def test_dedupe_survives_restart(tmp_path):
    assert _store(tmp_path).observe("Moonwell", W.SHORT)
    assert not _store(tmp_path).observe("Moonwell", W.SHORT)


def test_scan_blip_does_not_realert_a_known_short(tmp_path):
    store = _store(tmp_path)
    states = [W.SHORT, W.UNKNOWN, W.UNKNOWN, W.SHORT, W.UNKNOWN]
    # Unknown is its own alert, but returning to the same SHORT is not news.
    assert [store.observe("Moonwell", s) for s in states] == [True, True, False, False, True]


def test_protocols_are_independent_and_dropped_when_no_longer_held(tmp_path):
    store = _store(tmp_path)
    assert store.observe("Moonwell", W.SHORT)
    assert store.observe("Aave V3", W.SHORT)
    store.retain(["Aave V3"])
    assert not store.observe("Aave V3", W.SHORT)
    assert store.observe("Moonwell", W.SHORT)  # re-entered: a new event


def test_corrupt_state_errs_towards_alerting(tmp_path):
    (tmp_path / "liq.json").write_text("{not json")
    store = _store(tmp_path)
    assert store.observe("Moonwell", W.SHORT)
    assert not store.observe("Moonwell", W.SHORT)


def test_unwritable_state_still_dedupes_in_process(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    store = HeldLiquidityAlertStore(blocker / "liq.json")
    assert store.observe("Moonwell", W.SHORT)
    assert not store.observe("Moonwell", W.SHORT)
