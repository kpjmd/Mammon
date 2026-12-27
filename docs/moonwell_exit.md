# Exiting the frozen Moonwell USDC market

Moonwell's Base core USDC market (`0xEdc817A28E8B93B03976FBd4a3dDBc9f7D176c22`) has had no lasting cash since the MAMO
exploit of 2026-08-27. Redeems return error code 14 **without reverting**, so receipt status 1 does not mean success.
`scripts/moonwell_exit_watcher.py` polls the market's cash and redeems `min(position, cash)` whenever at least $1
appears.

## 1. Stop new deposits into Moonwell (required first)

Add `SUPPORTED_PROTOCOLS=Aave V3` to `/root/mammon/.env` and restart `mammon.service` between cycles. Otherwise the
optimizer redeposits rescued USDC. The position is still scanned and reconciled. The watcher refuses `--live` until
this is set, but it reads `.env`, not the running service: the restart matters.

## 2. Dry run

    cp scripts/mammon-exit-watcher.service /etc/systemd/system/
    systemctl daemon-reload && systemctl start mammon-exit-watcher
    journalctl -u mammon-exit-watcher -f

Look for `[DRY RUN] Would redeem ... after N s` and for RPC errors.

## 3. Go live

`systemctl edit mammon-exit-watcher`, add:

    [Service]
    Environment="WATCHER_ARGS=--live --confirm EXIT-MOONWELL"

then `systemctl restart mammon-exit-watcher`. Each redeem posts to Discord and writes `transactions` and `decisions`
rows (`moonwell_exit`).

## Limits

| | |
|---|---|
| Destination | our own wallet only (`redeem` / `redeemUnderlying`) |
| Fees | 0.05 gwei priority, refuses to send above 0.5 gwei. The watcher sets its own fees; the optimizer's `PRIORITY_FEE_GWEI` does not apply |
| Total gas | stops at 0.0006 ETH, persisted in `data/moonwell_exit_watcher.json` |
| Concurrent sends | serialized with the optimizer by `data/wallet_send.lock` |

Exit codes: 0 position closed, 2 refused or not confirmed, 3 gas budget spent. systemd restarts it only after a crash.
