"""Cross-process lock around broadcasting a transaction.

More than one process can send from the same wallet (the optimizer loop and the
Moonwell exit watcher). This serializes the broadcast with an advisory file
lock, which the OS releases if the holder dies, so it can never go stale.
"""

import asyncio
import fcntl
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional

DEFAULT_LOCK_FILE = "data/wallet_send.lock"
DEFAULT_TIMEOUT_SECONDS = 60.0
_RETRY_SECONDS = 0.05


class WalletSendLockTimeout(Exception):
    """Another process held the send lock too long; nothing was sent."""


@asynccontextmanager
async def wallet_send_lock(
    path: Optional[str] = None, timeout: float = DEFAULT_TIMEOUT_SECONDS
) -> AsyncIterator[None]:
    """Hold the wallet send lock, or raise WalletSendLockTimeout.

    Args:
        path: Lock file (default DEFAULT_LOCK_FILE, resolved at call time)
        timeout: Seconds to wait for another holder before giving up
    """
    lock_path = Path(path or DEFAULT_LOCK_FILE)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    with open(lock_path, "a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise WalletSendLockTimeout(
                        f"Wallet send lock {lock_path} still held after {timeout}s; not sending"
                    ) from None
                await asyncio.sleep(_RETRY_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
