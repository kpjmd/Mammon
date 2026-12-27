# Liquidity monitor

Checks the venues that hold our funds every 5 minutes and, when switched on, withdraws before a market runs dry. An
optimization cycle only runs every 2 hours; on 2026-08-27 Moonwell's USDC market went from $2.7M of cash to $333k in
10 minutes and to nothing an hour later.

It runs inside `mammon.service`, in the same loop as the cycles, so an exit can never overlap a rebalance. Code:
`src/agents/liquidity_monitor.py` (reads and judges), `ScheduledOptimizer.check_held_liquidity` (acts),
`ProtocolActionExecutor.exit_position` (withdraws).

## What it does

The thresholds are the `LIQUIDITY_EXIT_*` settings, shared with `src/strategies/liquidity_policy.py`.

| State of a held venue | Action |
|---|---|
| Utilization at or above 92% | One warning a day |
| Withdrawable below max($1M, 100x position), or utilization at or above 95% on two checks in a row | **Exit** |
| Exit, but less than $5 can leave | Nothing is sent. One "not fully withdrawable" alert |
| Unreadable | Never an exit. Critical alert after 3 checks in a row |

An exit withdraws the whole position, or as much as the venue can pay, to our own wallet. The rest is retried on every
check. The next cycle redeploys the USDC to a venue that passes the entry gates.

## Switching on automatic exits

`LIQUIDITY_AUTO_EXIT` is off by default: an exit verdict then only sends the alert `Withdraw from <venue> now`, repeated
every 6 hours. To let it withdraw, set `LIQUIDITY_AUTO_EXIT=true` in `/root/mammon/.env` and restart `mammon.service`
between cycles.

## What limits an exit

- `LIQUIDITY_EXIT_MAX_TX_PER_DAY` (6) transactions in 24 hours, persisted in `data/liquidity_monitor.json`.
- A tripped circuit breaker blocks it. The alert says so; withdraw manually or resume the optimizer.
- `DRY_RUN_MODE`, a paused wallet and the wallet's gas-price cap.
- Every withdrawal is simulated first, and success means the venue's own event shows it paid our wallet.

The profit gates and the daily rebalance cap do not apply. An exit bids `EXIT_PRIORITY_FEE_GWEI` (0.1 gwei, ten times
a routine send) and costs about $0.03 from Aave or $0.07 from the Morpho vault.

## Together with the Moonwell exit watcher

Both can redeem from Moonwell. The watcher polls every 2 seconds, so it nearly always gets there first; sends are
serialized by `data/wallet_send.lock`. In the worst case both aim at the same cash and one transaction moves nothing.

## Records

Each exit writes a `transactions` row and a `decisions` row (`liquidity_exit`), and sends a critical alert with the
transaction hash. Each check logs one `💧` line per held venue:

    journalctl -u mammon | grep 💧
