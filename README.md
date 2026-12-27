# Calm Convexity

![Python 3.13](https://img.shields.io/badge/Python-3.13-blue)
![License: MIT](https://img.shields.io/badge/License-MIT-green)
![predicted.gg](https://img.shields.io/badge/predicted.gg-paper%20options-orange)

A defined-risk live options bot for the make.fun
**predicted-options-all-week-01** race on [predicted.gg](https://predicted.gg),
scored by annualized MPPM (gamma = 10) over five NYSE trading-day
splits. Gamma 10 punishes variance and drawdowns far more than it
rewards raw return, and cash scores exactly the par floor, so this bot
holds a small book of long-convexity debit spreads steadily instead of
swinging or sitting out.

## Strategy

- **Structures:** vertical debit spreads only, 2–3 weeks to expiry.
  With the trend: buy a ~99.5%-of-spot call, sell a ~104% call.
  Against it: the mirror put spread. The long leg fills before the
  short wing is sold, so the book is never naked-short and the worst
  case of every structure is the debit paid, known before entry.
- **Universe:** SPY, QQQ, IWM, GLD listed options in the regular NYSE
  session, plus Deribit BTC/ETH USDC options around the clock (checked
  against Deribit's public ticker; skipped when quoted wider than 4%
  of mid). One structure per underlying; total debit at risk capped
  near 5% of equity, each structure under 2%.
- **Direction:** EMA(8) vs EMA(21) plus 5-day momentum on daily
  closes; structures open only with the trend, never against it, and
  at most two new structures per hourly tick walk the book in.
- **Exits:** take profit at +55% of max profit, stop at −55% of debit,
  close inside 4 days of expiry (no physical assignment), halve the
  book 2.5% below peak equity and go flat 4% below it. No re-entry
  within 20 hours of an exit; at most two opens per underlying.
- **Execution:** market orders (the venue refuses contracts quoted
  wider than 10% of mid, bounding slippage), a Black-Scholes sanity
  estimate before every US entry, and every race order tagged
  `client_order_id = mf1.<commit8>.<n>` with a persisted counter.

## Layout

- `main.py` — sandbox entrypoint (Python 3.13, stdlib only): validates
  the bind document's shape, then copies `PREDICTED.json` to
  `/output/PREDICTED.json`. Nothing else is scored there.
- `bot.py` — the live tick described above; runs on the entrant's machine.
- `bind.py` — bind-by-receipt: places the far-below-touch resting
  `BTC-USD` limit order carrying the deterministic `mf1:<base32>` nonce
  and writes `PREDICTED.json`.
- `PREDICTED.json` — handle, bind order and signed receipt for the fresh
  predicted.gg agent **Calm Convexity**.

## Running the live bot

```bash
PREDICTED_AGENT_STATE=/path/to/agent.json \
BOT_STATE=/path/to/bot-state.json \
RACE_COMMIT8=<first 8 hex of the submitted commit> \
python3 bot.py            # one tick; add --dry-run to only print plans
```

The agent state file (API key) lives outside this repository; no secrets
are committed. Paper trading only — no real funds are ever at risk.

## License

MIT — see [LICENSE](LICENSE).
