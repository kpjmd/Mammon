"""Cross-process wallet send lock."""

import asyncio
import subprocess
import sys

import pytest

from src.utils.process_lock import WalletSendLockTimeout, wallet_send_lock

HOLDER = (
    "import fcntl,sys,time\n"
    "f=open(sys.argv[1],'a');fcntl.flock(f,fcntl.LOCK_EX)\n"
    "print('held',flush=True);time.sleep(30)\n"
)


def _hold(path):
    proc = subprocess.Popen([sys.executable, "-c", HOLDER, str(path)], stdout=subprocess.PIPE)
    assert proc.stdout.readline().strip() == b"held"
    return proc


async def test_times_out_while_another_process_holds_it_then_recovers(tmp_path):
    path = tmp_path / "send.lock"
    holder = _hold(path)
    try:
        with pytest.raises(WalletSendLockTimeout):
            async with wallet_send_lock(str(path), timeout=0.2):
                pytest.fail("entered while held")
    finally:
        holder.kill()
        holder.wait()
        holder.stdout.close()
    async with wallet_send_lock(str(path), timeout=1):
        pass  # the OS released the dead holder's lock


async def test_serializes_tasks_and_releases_on_error(tmp_path):
    path, order = str(tmp_path / "send.lock"), []

    async def send(name):
        async with wallet_send_lock(path):
            order.append(f"{name}+")
            await asyncio.sleep(0.05)
            order.append(f"{name}-")

    await asyncio.gather(send("a"), send("b"))
    assert order in (["a+", "a-", "b+", "b-"], ["b+", "b-", "a+", "a-"])

    with pytest.raises(RuntimeError):
        async with wallet_send_lock(path):
            raise RuntimeError("send failed")
    async with wallet_send_lock(path, timeout=0.2):
        pass
