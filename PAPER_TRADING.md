# PDHL Kite paper-trading module

This branch adds an isolated paper-execution foundation. It does not change
`app.py`, `build_signals()`, the backtest engine, Telegram alerts, or live
broker order behavior.

## Rules implemented in the module

- Confirmed spot direction LONG maps to CE; SHORT maps to PE.
- The expiry filter is strict: expiry must be later than the trade date. An
  expiry-day signal therefore skips contracts expiring that day.
- Contract ranking is by highest absolute Delta among candidates that fit both
  the configured risk budget and premium affordability.
- Risk budget defaults to 2% of entered capital.
- First-order estimated option loss per lot is
  `abs(Delta) * NIFTY spot SL distance * lot_size`.
- Multiple lots are allowed; quantity is the maximum whole-lot count that fits both estimated risk and premium affordability.
- Fixed spot SL is signal candle low minus 10 points for LONG, or signal candle
  high plus 10 points for SHORT. There is no 50-point cap.
- Target is fixed at 5R. No partial booking or trailing stop is used.
- Paper positions close when NIFTY spot reaches the original SL or 5R target,
  or at/after 15:25 IST on the same trading day, whichever occurs first.
  For the 15:25 exit, the monitor latches the latest NIFTY spot and waits for a
  fresh selected-option tick (no older than 5 seconds) before recording the
  simulated exit price. If either quote is not fresh, it waits for fresh ticks;
  it does not invent or reuse a stale option exit price.
- SQLite persistence records open/closed paper trades and enforces one trade
  per calendar day.

## Delta source and limitations

Kite's NFO instrument master supplies contract metadata, not a Delta field.
The module accepts a supplied Delta when an adapter has a trusted value.
Otherwise it estimates implied volatility from the option LTP using European
Black-Scholes, then estimates Delta. This model assumes no dividend yield and
uses a configurable risk-free rate (default 6%). It is an estimate, not an
exchange-provided Greek. Near expiry, with stale quotes, wide spreads, jumps,
or changing volatility, the estimate can be materially wrong.

The risk formula is a first-order approximation. Gamma, volatility changes,
Theta, bid/ask spread, slippage, brokerage, taxes, and execution gaps can make
actual loss differ from the estimate. Premium affordability is checked
separately. This paper module does not place broker orders.

## Current integration boundary

The Streamlit page now has an independent "PDHL Option Paper Trading — Kite"
control, separate from Telegram. It starts a dedicated KiteTicker monitor that
reuses the existing PDHL signal builder without changing its rules, selects a
nearest-next-expiry CE/PE, and subscribes to the selected option plus NIFTY
spot. The monitor stores paper trades in SQLite and restores an open trade's
contract subscription after a process restart.

Entry candidate quotes are fetched from Kite's full quote endpoint and must
have a last-trade timestamp no older than 60 seconds. This is a quote-freshness
guard, not a spread/liquidity ranking. The selected option's WebSocket quote
must also be fresh (within 5 seconds) to record a simulated exit. If the spot
exit level is crossed while the option quote is stale, the exit trigger is
latched and the monitor waits for the next fresh option tick.

The paper monitor has no broker order placement calls and does not require
Telegram. A forced same-day exit is configured at/after 15:25 IST.
The exit is recorded only after a fresh option tick (within 5 seconds) and a
fresh NIFTY spot tick are available; otherwise the pending EOD exit remains
latched until fresh ticks arrive. This is paper-only behavior and is not a
guarantee of an executable live-market fill. It is an initial integration that still needs end-to-end
validation against a live market feed, including Kite quote payload behavior,
websocket reconnects, app-host persistence, and spot/option tick timing. Keep it
in paper mode until those checks pass.
