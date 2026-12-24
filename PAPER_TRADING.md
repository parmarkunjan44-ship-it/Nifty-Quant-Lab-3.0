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
- Spot SL uses the signal candle low/high plus/minus the existing configured
  buffer. The target defaults to fixed 5R.
- Paper positions close only when NIFTY spot reaches the original SL or target.
  The option LTP is used to calculate simulated option P&L at that moment.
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

The module currently exposes pure selection/planning functions and a
SQLite-backed paper trade book. It is not yet wired into the Streamlit page or
the existing NIFTY WebSocket monitor. That integration requires a tested
adapter that:
1. reuses the existing completed-candle PDHL signal output without changing it;
2. fetches current NIFTY option quotes and derives Delta for eligible contracts;
3. subscribes to the chosen option and NIFTY spot;
4. persists/reconciles open paper positions after app restart; and
5. simulates option exits only when the NIFTY spot SL/target is reached.

No live-order API calls are present in this module. Do not enable live orders
until paper-mode parity, restart recovery, quote freshness, duplicate prevention,
and current broker/exchange algo compliance have been verified.
