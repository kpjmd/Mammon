"""Moonwell exit watcher: loop behavior, budget, persistence and the script gates."""

from argparse import Namespace
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import scripts.moonwell_exit_watcher as script
from src.blockchain.moonwell_exit_watcher import (
    MoonwellExitWatcher,
    WatcherConfig,
    WatcherOutcome,
    WatcherState,
    WatcherStateError,
)
from src.data.database import Database
from src.data.models import Decision, Transaction

D = Decimal


class Harness:
    def __init__(self, tmp_path, cash, position="100", results=(), database=None, **config):
        self.cash = [c if isinstance(c, Exception) else D(c) for c in cash]
        self.position = D(position)
        self.executor = MagicMock()
        self.executor.redeem_available_moonwell = AsyncMock(side_effect=list(results))
        self.alerts = MagicMock(critical=AsyncMock(), error=AsyncMock())
        self.sleeps = []
        self.now = 0.0
        self.position_reads = 0
        self.config = WatcherConfig(state_file=str(tmp_path / "state.json"), **config)
        self.watcher = MoonwellExitWatcher(
            self.executor, self._read_cash, self._read_position, self.config,
            self.alerts, database, sleep=self._sleep, clock=lambda: self.now,
        )

    def _read_cash(self):
        value = self.cash.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    def _read_position(self):
        self.position_reads += 1
        return self.position

    async def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def redeemed(amount, remaining, tx="0x1", success=True, gas=10**13):
    return {
        "success": success, "tx_hash": tx, "amount_out": D(amount), "remaining": D(remaining),
        "gas_used": 250000, "gas_cost_wei": gas, "error": None if success else "moved no funds",
    }


async def test_drains_position_in_pieces_then_stops(tmp_path):
    h = Harness(tmp_path, ["0", "30", "0", "500"],
                results=[redeemed("30", "70", "0x1"), redeemed("70", "0", "0x2")])
    assert await h.watcher.run() is WatcherOutcome.POSITION_CLOSED
    assert h.executor.redeem_available_moonwell.await_count == 2
    assert h.watcher.state.redeemed == D("100")
    assert h.position_reads == 1  # remainder comes from events, not laggy re-reads
    titles = [c.args[0] for c in h.alerts.critical.await_args_list]
    assert titles == [
        "Moonwell exit: redeemed 30.00 USDC",
        "Moonwell exit: redeemed 70.00 USDC",
        "Moonwell exit watcher stopped: position closed",
    ]


async def test_ignores_cash_below_minimum(tmp_path):
    h = Harness(tmp_path, ["0.99"])
    assert await h.watcher.step() is None
    h.executor.redeem_available_moonwell.assert_not_awaited()


async def test_small_remainder_can_still_be_redeemed(tmp_path):
    """A leftover under the $1 minimum must not be stranded forever."""
    h = Harness(tmp_path, ["0.5"], position="0.4", results=[redeemed("0.4", "0")])
    await h.watcher.step()
    assert await h.watcher.step() is WatcherOutcome.POSITION_CLOSED


async def test_stops_at_gas_budget_and_budget_survives_restart(tmp_path):
    lost = redeemed("0", "100", success=False, gas=6 * 10**14)
    h = Harness(tmp_path, ["5"], results=[lost])
    assert await h.watcher.run() is WatcherOutcome.GAS_BUDGET_SPENT
    h.executor.redeem_available_moonwell.assert_awaited_once()

    restarted = Harness(tmp_path, ["5"])
    assert await restarted.watcher.step() is WatcherOutcome.GAS_BUDGET_SPENT
    restarted.executor.redeem_available_moonwell.assert_not_awaited()


def test_corrupt_state_fails_closed(tmp_path):
    (tmp_path / "state.json").write_text("{not json")
    with pytest.raises(WatcherStateError):
        WatcherState(str(tmp_path / "state.json"))


async def test_lost_race_is_not_announced_as_redeemed(tmp_path):
    h = Harness(tmp_path, ["5"], results=[redeemed("0", "100", success=False)])
    await h.watcher.step()
    h.alerts.critical.assert_not_awaited()
    assert h.watcher.state.gas_spent_wei == 10**13


async def test_rpc_errors_back_off_and_alert_once(tmp_path):
    h = Harness(tmp_path, [ConnectionError("rpc down")] * 5 + ["500"],
                results=[redeemed("100", "0")], alert_after_errors=3)
    assert await h.watcher.run() is WatcherOutcome.POSITION_CLOSED
    assert h.sleeps[:5] == [4, 8, 16, 32, 60]
    h.alerts.error.assert_awaited_once()


async def test_refreshes_position_periodically(tmp_path):
    h = Harness(tmp_path, ["0", "0", "0"], position_refresh_seconds=100)
    await h.watcher.step()
    h.now = 50
    await h.watcher.step()
    assert h.position_reads == 1
    h.now, h.position = 100, D("0")
    assert await h.watcher.step() is WatcherOutcome.POSITION_CLOSED


async def test_dry_run_reports_each_window_once(tmp_path):
    dry = {"success": True, "dry_run": True, "tx_hash": "0xdry", "amount_out": D("5")}
    h = Harness(tmp_path, ["5", "5", "0", "5"], results=[dry, dry])
    for _ in range(4):
        assert await h.watcher.step() is None
    assert h.executor.redeem_available_moonwell.await_count == 2
    assert h.watcher.state.redeemed == 0
    h.alerts.critical.assert_not_awaited()


async def test_records_transaction_and_decision(tmp_path):
    db = Database(f"sqlite:///{tmp_path}/w.db")
    db.create_all_tables()
    h = Harness(tmp_path, ["5"], results=[redeemed("5", "95")], database=db)
    await h.watcher.step()
    async with db.get_session() as session:
        tx = session.query(Transaction).one()
        assert (tx.operation, tx.status, tx.from_protocol) == ("moonwell_exit", "completed", "Moonwell")
        assert session.query(Decision).one().decision_type == "moonwell_exit"


async def test_database_failure_does_not_stop_the_exit(tmp_path):
    db = MagicMock()
    db.get_session.side_effect = RuntimeError("locked")
    h = Harness(tmp_path, ["500"], results=[redeemed("100", "0")], database=db)
    assert await h.watcher.run() is WatcherOutcome.POSITION_CLOSED


# ===== script gates =====


def test_live_refused_while_moonwell_is_tradeable():
    config = {"supported_protocols": ["Aave V3", "Moonwell"]}
    assert "redeposit" in script.refusal(config, live=True)
    assert script.refusal(config, live=False) is None
    assert script.refusal({"supported_protocols": ["Aave V3"]}, live=True) is None


@pytest.mark.parametrize("typed,ok", [("EXIT-MOONWELL", True), ("yes", False), ("", False)])
def test_confirmation_phrase(typed, ok):
    assert script.confirmed(True, typed) is ok
    with patch("builtins.input", return_value=typed):
        assert script.confirmed(True, None) is ok


def test_dry_run_needs_no_confirmation():
    with patch("builtins.input") as prompt:
        assert script.confirmed(False, None) is True
    prompt.assert_not_called()


async def _main(live, confirm=None, supported=("Aave V3",)):
    args = Namespace(live=live, confirm=confirm, min_redeem=D("1"), poll_seconds=2.0,
                     priority_fee_gwei="0.05", poll_rpc_url="http://localhost:1")
    runner = MagicMock()
    runner._build_config.return_value = {
        "network": "base-mainnet", "supported_protocols": list(supported)}
    runner.settings.database_url = "sqlite://"
    wallet = MagicMock(initialize=AsyncMock(), get_address=AsyncMock(return_value=script.PROTOCOL))
    watcher = MagicMock(run=AsyncMock(return_value=WatcherOutcome.POSITION_CLOSED))
    with patch("scripts.run_autonomous_optimizer.AutonomousRunner", return_value=runner) as make, \
         patch.object(script, "WalletManager", return_value=wallet) as wallet_cls, \
         patch.object(script, "ProtocolActionExecutor"), \
         patch.object(script, "MoonwellExitWatcher", return_value=watcher):
        code = await script.main(args)
    return code, make, wallet_cls


async def test_main_defaults_to_dry_run_with_low_fee():
    code, make, wallet_cls = await _main(live=False)
    assert code == 0
    assert make.call_args.kwargs["dry_run"] is True
    config = wallet_cls.call_args.kwargs["config"]
    assert config["priority_fee_gwei"] == "0.05"
    assert config["max_gas_price_gwei"] == "0.5"


async def test_main_live_gates():
    assert (await _main(True, "EXIT-MOONWELL", ("Aave V3", "Moonwell")))[0] == 2
    code, _, wallet_cls = await _main(True, "nope")
    assert code == 2
    wallet_cls.assert_not_called()
    code, make, _ = await _main(True, "EXIT-MOONWELL")
    assert code == 0 and make.call_args.kwargs["dry_run"] is False


def test_readers_fall_back_to_second_rpc():
    bad, good = MagicMock(), MagicMock()
    bad.eth.contract.return_value.functions.getCash.return_value.call.side_effect = OSError
    good.eth.contract.return_value.functions.getCash.return_value.call.return_value = 2_500_000
    cash, _ = script.market_readers("base-mainnet", "0x0", (bad, good))
    assert cash() == D("2.5")
