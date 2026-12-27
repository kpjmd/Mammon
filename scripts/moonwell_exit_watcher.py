#!/usr/bin/env python3
"""Redeem the Moonwell position as the frozen USDC market regains cash.

Runs beside mammon.service (a shared lock serializes their transactions). Dry
run by default: it polls real market cash and simulates redeems but sends
nothing. Live mode needs --live plus the confirmation phrase, typed at the
prompt or passed as --confirm for systemd.

Live mode is refused while SUPPORTED_PROTOCOLS contains Moonwell, because the
optimizer would deposit the rescued USDC straight back into the frozen market.

Usage (on the droplet, from /root/mammon):
    /root/.local/bin/poetry run python scripts/moonwell_exit_watcher.py
    /root/.local/bin/poetry run python scripts/moonwell_exit_watcher.py --live

Exit codes: 0 position closed, 2 refused or not confirmed, 3 gas budget spent.
"""

import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

import argparse
import asyncio
from decimal import Decimal
from typing import Any, Callable, Dict, Optional, Tuple

from web3 import Web3

from src.blockchain.moonwell_exit_watcher import (
    PROTOCOL,
    MoonwellExitWatcher,
    WatcherConfig,
    WatcherOutcome,
    WatcherStateError,
)
from src.blockchain.protocol_action_executor import (
    MOONWELL_MTOKEN_ABI,
    MOONWELL_MTOKEN_ADDRESSES,
    ProtocolActionExecutor,
)
from src.blockchain.wallet import WalletManager
from src.data.database import Database
from src.data.oracles import create_price_oracle
from src.utils.alerts import get_alert_manager
from src.utils.logger import get_logger, setup_logging

logger = get_logger(__name__)

CONFIRMATION = "EXIT-MOONWELL"
USDC_SCALE = Decimal(10**6)
# Polling uses the public endpoint so it does not eat the premium RPC quota.
DEFAULT_POLL_RPC = "https://mainnet.base.org"
# The wallet default (1 gwei) costs ~$0.40 per redeem, more than many of the
# amounts that appear. Competing redeemers were paying 0.03-0.2 gwei in Dec 2026.
DEFAULT_PRIORITY_FEE_GWEI = "0.05"
MAX_GAS_PRICE_GWEI = "0.5"


def market_readers(
    network: str, wallet: str, clients: Tuple[Web3, ...]
) -> Tuple[Callable[[], Decimal], Callable[[], Decimal]]:
    """Cash and position readers that fall back through the given RPC clients."""
    address = Web3.to_checksum_address(MOONWELL_MTOKEN_ADDRESSES[network]["USDC"])
    markets = [c.eth.contract(address=address, abi=MOONWELL_MTOKEN_ABI) for c in clients]

    def first(read: Callable[[Any], Decimal]) -> Decimal:
        for i, market in enumerate(markets):
            try:
                return read(market)
            except Exception:  # noqa: BLE001 - try the next endpoint, raise on the last
                if i == len(markets) - 1:
                    raise
        raise ValueError("no RPC clients")

    def position(market: Any) -> Decimal:
        code, mtokens, _, rate = market.functions.getAccountSnapshot(wallet).call()
        if code != 0:
            raise ValueError(f"getAccountSnapshot returned code {code}")
        return Decimal(mtokens * rate // 10**18) / USDC_SCALE

    return (
        lambda: first(lambda m: Decimal(m.functions.getCash().call()) / USDC_SCALE),
        lambda: first(position),
    )


def refusal(config: Dict[str, Any], live: bool) -> Optional[str]:
    """Why live mode must not start, or None."""
    if live and PROTOCOL in config["supported_protocols"]:
        return (
            "SUPPORTED_PROTOCOLS still contains Moonwell, so the optimizer would "
            "redeposit rescued USDC. Remove it from .env and restart mammon.service first."
        )
    return None


def confirmed(live: bool, confirm: Optional[str]) -> bool:
    if not live:
        return True
    if confirm is None:
        confirm = input(f'Redeem with real transactions? Type "{CONFIRMATION}": ')
    return confirm.strip() == CONFIRMATION


async def main(args: argparse.Namespace) -> int:
    from scripts.run_autonomous_optimizer import AutonomousRunner

    runner = AutonomousRunner(duration_hours=0.01, scan_interval_hours=1.0, dry_run=not args.live)
    config = {
        **runner._build_config(),
        "priority_fee_gwei": args.priority_fee_gwei,
        "max_gas_price_gwei": MAX_GAS_PRICE_GWEI,
    }
    reason = refusal(config, args.live)
    if reason:
        print(f"Refusing to start: {reason}")
        return 2
    if not confirmed(args.live, args.confirm):
        print("Not confirmed; nothing sent.")
        return 2

    # Redeems carry no ETH value, so no real price is needed.
    wallet = WalletManager(config=config, price_oracle=create_price_oracle("mock"))
    await wallet.initialize()
    executor = ProtocolActionExecutor(wallet, config)
    database = Database(runner.settings.database_url)
    database.create_all_tables()

    poll_client = Web3(Web3.HTTPProvider(args.poll_rpc_url, request_kwargs={"timeout": 5}))
    read_cash, read_position = market_readers(
        config["network"], await wallet.get_address(), (poll_client, executor.w3)
    )
    try:
        watcher = MoonwellExitWatcher(
            executor,
            read_cash,
            read_position,
            WatcherConfig(min_redeem=args.min_redeem, poll_seconds=args.poll_seconds),
            get_alert_manager(),
            database,
        )
    except WatcherStateError as e:
        print(f"Refusing to start: {e}")
        return 2
    logger.info(f"Moonwell exit watcher started ({'LIVE' if args.live else 'dry run'})")
    outcome = await watcher.run()
    print(f"Stopped: {outcome.value}")
    return 0 if outcome is WatcherOutcome.POSITION_CLOSED else 3


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--live", action="store_true", help="send transactions (default: dry run)")
    parser.add_argument("--confirm", help=f"{CONFIRMATION}, for non-interactive live starts")
    parser.add_argument("--min-redeem", type=Decimal, default=Decimal("1"), help="USDC")
    parser.add_argument("--poll-seconds", type=float, default=2.0)
    parser.add_argument("--priority-fee-gwei", default=DEFAULT_PRIORITY_FEE_GWEI)
    parser.add_argument("--poll-rpc-url", default=DEFAULT_POLL_RPC)
    return parser.parse_args()


if __name__ == "__main__":
    setup_logging()
    sys.exit(asyncio.run(main(parse_args())))
