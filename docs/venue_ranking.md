# How MAMMON picks a lending venue

Two steps, in this order. Code: `src/strategies/liquidity_policy.py`, then `src/strategies/net_yield.py`.

1. **Gate.** A venue that could not pay us back is not ranked at all (`LIQUIDITY_ENTER_*`). No yield buys its way past.
2. **Score.** The venues that pass are ranked by

   ```
   expected APY = min(spot APY, 72h realized APY) + 50% of reward APY
   score        = expected APY - utilization penalty
   ```

   The penalty is 0 up to 85% utilization and 3 points at 92%, on a straight line that keeps going.

A move has to win on both numbers. The score must beat the current venue's by `MIN_APY_IMPROVEMENT`. The **expected APY**
must pay for the gas through the usual profit gates; the penalty is a preference, not income, so it never pays for a move
by itself.

## Realized APY

What the venue really paid over the last 72 hours, from its own on-chain index: Aave's `getReserveNormalizedIncome`,
Moonwell's `exchangeRateCurrent`, the Morpho vault's `convertToAssets`. The past block is found by timestamp
(`src/protocols/realized_yield.py`), because Base's block time changed on 2026-11-05.

Taking the lower of spot and realized means a rate spike, which is often a market in trouble, does not attract money. If
the history cannot be read the venue is not ranked: no deposits into it, and a position already there is held.

## Rewards

Half of a venue's `reward_apy` would count, but no adapter reports one today, so the term is zero. Aave's USDC reward
ended in 2024. Moonwell still pays WELL, which MAMMON cannot claim or sell.

## Backtest

`scripts/backtest_liquidity_policy.py` replays July to December 2026 through the production rules:

```bash
python scripts/backtest_liquidity_policy.py fetch --data /tmp/history.json   # BACKTEST_RPC_URL = an archive node
```

```bash
python scripts/backtest_liquidity_policy.py replay --data /tmp/history.json
```
