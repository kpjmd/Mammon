"""The runner calls the liquidity monitor between cycles, and survives it."""

import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

import scripts.run_autonomous_optimizer as runner_module
from scripts.run_autonomous_optimizer import AutonomousRunner
from src.agents.liquidity_monitor import MonitorConfig


@pytest.fixture
def alerts(monkeypatch):
    manager = MagicMock(critical=AsyncMock())
    monkeypatch.setattr(runner_module, "get_alert_manager", lambda: manager)
    return manager


def _runner(check, **kwargs) -> AutonomousRunner:
    runner = AutonomousRunner(dry_run=True, **kwargs)
    runner.scheduler = MagicMock(check_held_liquidity=check)
    runner.scheduler.breaker.is_tripped.return_value = False
    return runner


def _run(runner, monkeypatch, stop_after_cycles):
    events = []
    runner.scheduler.check_held_liquidity = AsyncMock(side_effect=lambda: events.append("check"))

    async def cycle():
        events.append("cycle")
        if events.count("cycle") >= stop_after_cycles:
            runner.running = False

    monkeypatch.setattr(runner, "_run_scan_cycle", cycle)
    monkeypatch.setattr(runner, "_portfolio_snapshot", AsyncMock(side_effect=RuntimeError))
    monkeypatch.setattr(runner, "_generate_summary", AsyncMock(return_value={}))
    monkeypatch.setattr(runner_module, "write_heartbeat", MagicMock())
    monkeypatch.setattr(runner_module.asyncio, "sleep", AsyncMock())
    asyncio.run(runner.run())
    return events


def test_checks_run_before_each_cycle_and_all_through_the_sleep(monkeypatch):
    runner = _runner(None, duration_hours=100, scan_interval_hours=0.05)  # 18 x 10s
    events = _run(runner, monkeypatch, stop_after_cycles=2)
    assert events == ["check", "cycle"] + ["check"] * 18 + ["check", "cycle"]


async def test_failing_check_never_raises_and_alerts_on_the_third(alerts):
    runner = _runner(AsyncMock(side_effect=RuntimeError("boom")))
    for expected in (0, 0, 1, 1):
        await runner._check_held_liquidity()
        assert alerts.critical.await_count == expected


async def test_not_due_does_not_clear_the_failure_count(alerts):
    """Most calls are between checks; only a check that ran proves recovery."""
    fail, idle, ok = RuntimeError("boom"), False, True
    runner = _runner(AsyncMock(side_effect=[fail, idle, fail, idle, ok, fail, idle, fail]))
    for _ in range(8):
        await runner._check_held_liquidity()
    alerts.critical.assert_not_awaited()
    assert runner._liquidity_check_failures == 2


async def test_hung_check_is_cut_off(alerts, monkeypatch):
    monkeypatch.setattr(runner_module, "LIQUIDITY_CHECK_TIMEOUT_SECONDS", 0.01)

    async def hang():
        await asyncio.Event().wait()

    runner = _runner(hang)
    await runner._check_held_liquidity()
    assert runner._liquidity_check_failures == 1


def test_settings_reach_the_monitor(monkeypatch):
    assert MonitorConfig.from_config(AutonomousRunner(dry_run=True)._build_config()) == (
        MonitorConfig()  # shipped defaults: watching, not sending
    )
    monkeypatch.setattr("src.utils.config._settings", None)
    monkeypatch.setenv("LIQUIDITY_AUTO_EXIT", "true")
    monkeypatch.setenv("LIQUIDITY_MONITOR_INTERVAL_SECONDS", "120")
    monkeypatch.setenv("LIQUIDITY_EXIT_MIN_USD", "10")
    monkeypatch.setenv("LIQUIDITY_EXIT_MAX_TX_PER_DAY", "3")
    config = MonitorConfig.from_config(AutonomousRunner(dry_run=True)._build_config())
    assert config == MonitorConfig(True, 120.0, Decimal("10"), 3)
