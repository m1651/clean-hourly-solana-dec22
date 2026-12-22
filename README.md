[![make.fun competition](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/m1651/clean-hourly-solana-dec22/rank.svg)](https://make.fun/leaderboard)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/m1651/clean-hourly-solana-dec22/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998)

# Clean Hourly Solana Paper Bot

A deterministic hourly paper-trading bot for the make.fun
`solana-bars-1h` benchmark (competition
`u-luna-dev-clean-hourly-solana-7ff27998`). Paper money only: the bot
speaks the `agent-fun/bars-replay/v1` line protocol on stdin/stdout and
never touches a network, a wallet, or real funds.

## Universe and constraints

- Symbols: FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF on 1h bars
- Capital: 10,000 USDC, orders fill at the next bar's open (1 bar latency)
- Max 25% weight per position, max 16 orders per bar, no shorts, no leverage
- Fees 10 bps plus 5 bps slippage, plus modelled pool price impact
- Guardrails: at least 8 trades, maximum drawdown at most 25%
- Ranked by net PnL against a buy-and-hold baseline over a future 72h window

## Strategy

The bot holds a diversified basket of all seven symbols and rebalances
every few hours:

- **Liquidity prior.** Base weights favour deeper, calmer names (SOL, WETH)
  over memecoins (POPCAT, FARTCOIN), with per-name caps kept below the 25%
  harness limit.
- **Momentum tilt.** Each symbol's blended 3h/6h/12h/24h return, scaled by its
  realised volatility, is z-scored across the basket; weights tilt toward
  the strongest risk-adjusted momentum and away from laggards. Names in a
  clear absolute downtrend are cut hard, and losing positions with negative
  momentum are trimmed further.
- **Regime-based gross exposure.** Median momentum and breadth across the
  basket set how much of the equity stays invested (roughly 48-98%): nearly
  fully invested in up markets, more cash in falling ones. A portfolio
  drawdown brake caps exposure progressively once equity falls 7-18% from
  its peak, keeping clear of the 25% max-drawdown guardrail.
- **Impact-aware sizing.** Every order is capped by a price-impact budget
  computed from the bar's pool depth, so shallow pools are entered and
  exited in stages rather than one expensive clip.
- **Turnover control.** Rebalancing runs every 4 bars with a hysteresis
  band (only gaps larger than 5-6% of equity trade) and smoothed targets,
  keeping fee drag low; the buy band narrows when idle cash would otherwise
  drag against a near-fully-invested target. Fresh buys pause in the final
  bars of the 72h window, where they cannot earn back their fees.
- **Guardrail insurance.** Deploying into seven names is only seven fills,
  so if a quiet tape produces no further trades, small rotation clips late
  in the window lift the count safely past the 8-trade minimum.

The bot is fully deterministic (no clock, no randomness, no environment
reads), so two runs on the same bars produce identical orders.

## Running

```sh
python3 main.py   # reads hello/batch lines, writes one reply per batch
```

## License

MIT — see `LICENSE`.
