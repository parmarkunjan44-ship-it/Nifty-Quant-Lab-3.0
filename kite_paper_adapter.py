"""Kite WebSocket adapter for isolated NIFTY PDHL paper trading.

This adapter reuses the existing NiftyLiveMonitor signal engine via inheritance.
It never calls Kite's order placement endpoints. Telegram is not required.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
import threading
import time

import pandas as pd

from paper_trading import (
    OptionCandidate, PaperTradeBook, build_trade_plan,
    PDHL_SL_BUFFER_POINTS, PDHL_REWARD_RISK,
)


class NiftyPDHLPaperMonitor:
    """Independent paper monitor; caller supplies existing signal builder and Kite helpers."""

    def __init__(self, *, api_key, access_token, instrument_token, history, params,
                 capital, option_master, signal_builder, kite_get, kite_headers,
                 ist_timezone, prepare_spot_fn, db_path=None):
        from kiteconnect import KiteTicker
        self.KiteTicker = KiteTicker
        self.api_key, self.access_token = api_key, access_token
        self.instrument_token = int(instrument_token)
        prepared = prepare_spot_fn(history).copy()
        prepared["datetime"] = pd.to_datetime(prepared["datetime"], errors="coerce")
        prepared = prepared.dropna(subset=["datetime"]).copy()
        today = datetime.now(ist_timezone).date()
        now_ist = datetime.now(ist_timezone)
        current_bucket = now_ist.replace(minute=(now_ist.minute // 5) * 5, second=0, microsecond=0)
        def as_ist(value):
            stamp = pd.Timestamp(value)
            return stamp.tz_localize(ist_timezone) if stamp.tzinfo is None else stamp.tz_convert(ist_timezone)
        today_rows = prepared[prepared["datetime"].apply(lambda x: as_ist(x).date() == today)].copy()
        today_rows = today_rows[today_rows["datetime"].apply(lambda x: as_ist(x).to_pydatetime() < current_bucket)].copy()
        self.history = prepared[prepared["datetime"].apply(lambda x: as_ist(x).date() < today)].copy()
        self.today_candles = []
        for record in today_rows.to_dict("records"):
            record["datetime"] = as_ist(record["datetime"]).to_pydatetime()
            self.today_candles.append(record)
        self.params = dict(params)
        self.capital = float(capital)
        if self.capital <= 0:
            raise ValueError("Capital must be greater than zero.")
        self.option_master = option_master.copy()
        self.signal_builder = signal_builder
        self.kite_get, self.kite_headers = kite_get, kite_headers
        self.IST = ist_timezone
        self.book = PaperTradeBook(db_path or os.environ.get("NQL_PAPER_DB", "nql_paper_trades.sqlite3"))
        self.lock = threading.RLock()
        self.ticker = None
        self.thread_started = False
        self.connected = False
        self.status = "Prepared"
        self.error = ""
        self.last_message = "Paper mode only. No broker orders."
        self.last_tick_time = None
        self.spot_tick_time = None
        self.last_price = None
        self.current = None
        self.today_candles = []
        self.trade_date = datetime.now(self.IST).date()
        self.pending_signal = None
        self.last_signal_key = None
        self.last_signal = None
        self.open_trade_id = None
        self.option_token = None
        self.option_symbol = None
        self.option_ltp = None
        self.option_tick_time = None
        self.pending_exit = None
        self._restore_open_trade()
        # If today's signal already appeared in historical completed candles,
        # mark it missed rather than entering late when the monitor starts.
        if self.today_candles and not self.history.empty:
            replay_df = pd.concat([self.history, pd.DataFrame(self.today_candles)], ignore_index=True, sort=False)
            replay = self.signal_builder(
                replay_df, gap_threshold=self.params["gap"], cutoff=self.params["cutoff"],
                min_entry_body=self.params["entry_body"], min_momentum_body=self.params["momentum_body"],
                breakout_confirm_candles=self.params.get("breakout_confirm_candles", 1)
            )
            hits = replay[(replay["trade_date"] == today) & (replay["signal"].astype(str).str.len() > 0)]
            if not hits.empty:
                hit = hits.iloc[0]
                self.last_signal_key = f"{today}|{hit.datetime}|{hit.signal}|{hit.setup}"
                self.last_message = "Today's PDHL signal already occurred before paper monitor start; late entry suppressed."

    def _restore_open_trade(self):
        rows = self.book.get_open_trades()
        if len(rows) > 1:
            raise RuntimeError("Paper journal has multiple open trades; manual reconciliation is required.")
        if not rows:
            return
        row = rows[0]
        plan = json.loads(row["plan_json"])
        contract = plan["selection"]["contract"]
        self.open_trade_id = int(row["trade_id"])
        self.option_token = int(contract["instrument_token"])
        self.option_symbol = str(contract["tradingsymbol"])
        self.last_message = (
            f"Recovered open paper trade #{self.open_trade_id} ({self.option_symbol}). "
            "Waiting for fresh option and NIFTY ticks before evaluating exits."
        )

    def _quote_candidates(self, direction, trade_day, spot, risk_points, now):
        side = "CE" if direction == "LONG" else "PE"
        eligible = self.option_master[
            (self.option_master["instrument_type"].astype(str).str.upper() == side)
            & (self.option_master["expiry"] > trade_day)
        ].copy()
        if eligible.empty:
            return None, None
        nearest = min(eligible["expiry"])
        eligible = eligible[eligible["expiry"] == nearest].copy()
        candidates = []
        symbols = ["NFO:" + str(s) for s in eligible["tradingsymbol"].tolist()]
        quotes = {}
        # Kite quote endpoint supports batched instrument requests. Keep each
        # batch conservative and fail closed if any candidate quote is absent.
        for start in range(0, len(symbols), 200):
            batch = symbols[start:start + 200]
            payload = self.kite_get(
                self.api_key, self.access_token, "/quote",
                params=[("i", item) for item in batch], timeout=20
            )
            if isinstance(payload, dict):
                quotes.update(payload)
        for _, row in eligible.iterrows():
            key = "NFO:" + str(row["tradingsymbol"])
            quote = quotes.get(key, {})
            ltp = quote.get("last_price")
            last_trade = quote.get("last_trade_time")
            if ltp is None or float(ltp) <= 0 or last_trade is None:
                continue
            trade_stamp = pd.Timestamp(last_trade)
            trade_stamp = trade_stamp.tz_localize(self.IST) if trade_stamp.tzinfo is None else trade_stamp.tz_convert(self.IST)
            quote_age = (now.astimezone(self.IST) - trade_stamp.to_pydatetime()).total_seconds()
            # Freshness guard only; no spread or liquidity ranking is applied.
            if quote_age < 0 or quote_age > 60:
                continue
            candidates.append(OptionCandidate(
                tradingsymbol=str(row["tradingsymbol"]),
                instrument_token=int(row["instrument_token"]),
                expiry=row["expiry"],
                strike=float(row["strike"]),
                option_type=side,
                lot_size=int(row["lot_size"]),
                ltp=float(ltp),
                delta=None,
            ))
        if not candidates:
            return None, None
        return candidates, {c.tradingsymbol: c.ltp for c in candidates}

    def _build_and_open(self, pending, spot_entry, entry_time):
        signal_row = dict(pending["row"])
        signal_row["signal"] = pending["signal"]
        signal_row["setup"] = pending["setup"]
        signal_row["datetime"] = pd.to_datetime(pending["signal_time"]).to_pydatetime()
        # The spot entry is the first observed tick in the next 5-minute bucket.
        risk_stop = (float(signal_row["low"]) - PDHL_SL_BUFFER_POINTS
                     if pending["signal"] == "LONG"
                     else float(signal_row["high"]) + PDHL_SL_BUFFER_POINTS)
        risk_points = (spot_entry - risk_stop if pending["signal"] == "LONG"
                       else risk_stop - spot_entry)
        if risk_points <= 0:
            self.last_message = "Paper trade skipped: next-candle entry was beyond the fixed candle-extreme stop."
            return
        candidates, ltp_map = self._quote_candidates(
            pending["signal"], entry_time.date(), spot_entry, risk_points, entry_time
        )
        if not candidates:
            self.last_message = "Paper trade skipped: no valid nearest-next-expiry option quotes were available."
            return
        next_candle = {"datetime": entry_time, "open": spot_entry}
        plan = build_trade_plan(
            signal_row, next_candle, candidates, self.capital,
            risk_fraction=0.02, now=entry_time
        )
        if plan is None:
            self.last_message = "Paper trade skipped: no option contract fit both 2% risk and premium affordability."
            return
        contract = plan.selection.contract
        option_entry = ltp_map.get(contract.tradingsymbol)
        if not option_entry or option_entry <= 0:
            self.last_message = "Paper trade skipped: selected option quote was missing."
            return
        trade_id = self.book.open_trade(plan, option_entry)
        self.open_trade_id = trade_id
        self.option_token = int(contract.instrument_token)
        self.option_symbol = contract.tradingsymbol
        self.option_ltp = float(option_entry)
        self.option_tick_time = entry_time
        self.ticker.subscribe([self.option_token])
        self.ticker.set_mode(self.ticker.MODE_FULL, [self.option_token])
        self.last_signal = {
            "trade_id": trade_id, "direction": plan.direction,
            "setup": plan.setup, "option": self.option_symbol,
            "expiry": contract.expiry.isoformat(), "delta_estimate": plan.selection.abs_delta,
            "lots": plan.selection.lots, "quantity": contract.lot_size * plan.selection.lots,
            "spot_entry": plan.spot_entry, "spot_stop": plan.spot_stop,
            "spot_target": plan.spot_target, "risk_points": plan.initial_risk_points,
            "option_entry_ltp": option_entry, "status": "OPEN — PAPER ONLY",
        }
        self.last_message = (
            f"Paper trade #{trade_id} opened: {self.option_symbol}, "
            f"{plan.selection.lots} lot(s). Spot SL {plan.spot_stop:.2f}; "
            f"spot target {plan.spot_target:.2f} (fixed 5R)."
        )

    def _close_pending_exit(self, ts):
        if self.open_trade_id is None or self.pending_exit is None:
            return
        if self.option_ltp is None or self.option_tick_time is None:
            return
        age = (ts - self.option_tick_time).total_seconds()
        if age < 0 or age > 5:
            return
        trigger = self.pending_exit
        closed = self.book.process_spot_tick(
            self.open_trade_id, trigger["spot"], self.option_ltp, timestamp=ts,
            force_exit_reason=trigger["reason"] if trigger["reason"] == "EOD_1525" else None
        )
        if closed:
            self.last_message = (
                f"Paper trade #{closed['trade_id']} closed: {closed['exit_reason']}; "
                f"gross option P&L ₹{closed['gross_pnl']:.2f} (charges/slippage excluded)."
            )
            self.open_trade_id = None
            self.option_token = None
            self.option_symbol = None
            self.option_ltp = None
            self.option_tick_time = None
            self.pending_exit = None
            self.last_signal = {**(self.last_signal or {}), "status": "CLOSED", **closed}

    def _process_option_tick(self, tick, ts):
        if int(tick.get("instrument_token", -1)) != self.option_token:
            return
        price = float(tick.get("last_price", 0) or 0)
        if price > 0:
            self.option_ltp = price
            self.option_tick_time = ts
            self._close_pending_exit(ts)

    def _process_spot_exit(self, spot, ts):
        if self.open_trade_id is None:
            return
        if self.pending_exit is None:
            rows = self.book.get_open_trades()
            if not rows:
                return
            plan = json.loads(rows[0]["plan_json"])
            side = plan["direction"]
            stop, target = float(plan["spot_stop"]), float(plan["spot_target"])
            reason = None
            if side == "LONG":
                if spot <= stop:
                    reason = "SPOT_SL"
                elif spot >= target:
                    reason = "SPOT_TARGET"
            else:
                if spot >= stop:
                    reason = "SPOT_SL"
                elif spot <= target:
                    reason = "SPOT_TARGET"
            if reason is None and ts.time() >= datetime.strptime("15:25", "%H:%M").time():
                reason = "EOD_1525"
            if reason:
                self.pending_exit = {"reason": reason, "spot": float(spot), "trigger_time": ts.isoformat()}
        if self.pending_exit is not None:
            self._close_pending_exit(ts)
            if self.open_trade_id is not None:
                self.last_message = "Spot exit triggered; waiting for a fresh option tick to record the paper exit price."

    def _evaluate_closed_candle(self, candle):
        day = candle["datetime"].date()
        if self.trade_date != day:
            self.trade_date = day
            self.today_candles = []
            self.pending_signal = None
            self.last_signal_key = None
        self.today_candles.append(candle)
        if self.open_trade_id is not None or self.pending_signal is not None or self.last_signal_key is not None:
            return
        if self.history.empty:
            self.last_message = "Waiting for prior-session candles for PDH/PDL."
            return
        combined = pd.concat([self.history, pd.DataFrame(self.today_candles)], ignore_index=True, sort=False)
        try:
            sig = self.signal_builder(
                combined, gap_threshold=self.params["gap"], cutoff=self.params["cutoff"],
                min_entry_body=self.params["entry_body"],
                min_momentum_body=self.params["momentum_body"],
                breakout_confirm_candles=self.params.get("breakout_confirm_candles", 1)
            )
            rows = sig[sig["trade_date"] == day]
            hits = rows[rows["signal"].astype(str).str.len() > 0]
            if hits.empty:
                return
            row = hits.iloc[0]
            key = f"{day}|{row.datetime}|{row.signal}|{row.setup}"
            self.last_signal_key = key
            self.pending_signal = {
                "signal": str(row.signal), "setup": str(row.setup),
                "signal_time": str(row.datetime), "row": row.to_dict()
            }
            self.last_message = f"{row.signal} {row.setup} confirmed; waiting for next 5-minute candle first tick."
        except Exception as exc:
            self.error = f"PDHL signal evaluation failed: {exc}"

    def _on_ticks(self, ws, ticks):
        for tick in ticks:
            raw_ts = tick.get("exchange_timestamp") or tick.get("last_trade_time") or datetime.now(self.IST)
            ts = raw_ts.astimezone(self.IST) if raw_ts.tzinfo else datetime.fromtimestamp(raw_ts.timestamp(), self.IST)
            self._process_option_tick(tick, ts)
            # If the first post-15:25 tick is the option tick, use the most
            # recent NIFTY spot only when it is also fresh; otherwise wait.
            if (self.open_trade_id is not None and self.pending_exit is None
                    and ts.time() >= datetime.strptime("15:25", "%H:%M").time()
                    and self.last_price is not None and self.spot_tick_time is not None
                    and 0 <= (ts - self.spot_tick_time).total_seconds() <= 5):
                self.pending_exit = {"reason": "EOD_1525", "spot": float(self.last_price), "trigger_time": ts.isoformat()}
                self._close_pending_exit(ts)
            token = int(tick.get("instrument_token", -1))
            if token != self.instrument_token:
                continue
            price = float(tick.get("last_price", 0) or 0)
            if price <= 0 or not (ts.hour > 9 or (ts.hour == 9 and ts.minute >= 15)) or ts.time() > datetime.strptime("15:30", "%H:%M").time():
                continue
            bucket = ts.replace(minute=(ts.minute // 5) * 5, second=0, microsecond=0)
            with self.lock:
                self.last_tick_time, self.last_price = ts.isoformat(), price
                self.spot_tick_time = ts
                if self.current is None:
                    self.current = {"datetime": bucket, "open": price, "high": price, "low": price, "close": price, "volume": 0, "oi": 0}
                    self._process_spot_exit(price, ts)
                    continue
                if bucket > self.current["datetime"]:
                    completed = dict(self.current)
                    self._evaluate_closed_candle(completed)
                    self.current = {"datetime": bucket, "open": price, "high": price, "low": price, "close": price, "volume": 0, "oi": 0}
                    if self.pending_signal is not None:
                        pending, self.pending_signal = self.pending_signal, None
                        if pd.to_datetime(pending["signal_time"]).date() == ts.date():
                            try:
                                self._build_and_open(pending, price, ts)
                            except Exception as exc:
                                self.error = f"Paper entry failed: {type(exc).__name__}: {exc}"
                                self.last_message = "Signal found but paper entry failed; no trade was opened."
                    self._process_spot_exit(price, ts)
                elif bucket == self.current["datetime"]:
                    self.current["high"] = max(self.current["high"], price)
                    self.current["low"] = min(self.current["low"], price)
                    self.current["close"] = price
                    self._process_spot_exit(price, ts)

    def _on_connect(self, ws, response):
        self.connected = True
        self.status = "Connected — NIFTY spot paper feed"
        tokens = [self.instrument_token]
        if self.option_token:
            tokens.append(self.option_token)
        ws.subscribe(tokens)
        ws.set_mode(ws.MODE_FULL, tokens)

    def _on_close(self, ws, code, reason):
        self.connected = False
        self.status = f"Disconnected ({code}): {reason}"

    def _on_error(self, ws, code, reason):
        self.error = f"KiteTicker error ({code}): {reason}"

    def start(self):
        if self.thread_started:
            return
        self.ticker = self.KiteTicker(self.api_key, self.access_token)
        self.ticker.on_ticks = self._on_ticks
        self.ticker.on_connect = self._on_connect
        self.ticker.on_close = self._on_close
        self.ticker.on_error = self._on_error
        self.status = "Connecting to Kite paper feed..."
        self.thread_started = True
        self.ticker.connect(threaded=True)

    def stop(self):
        try:
            if self.ticker:
                self.ticker.close()
        finally:
            self.connected = False
            self.status = "Stopped"
            self.thread_started = False

    def snapshot(self):
        with self.lock:
            return {
                "connected": self.connected, "status": self.status, "error": self.error,
                "last_price": self.last_price, "last_tick_time": self.last_tick_time,
                "last_message": self.last_message, "last_signal": dict(self.last_signal) if self.last_signal else None,
                "open_trade_id": self.open_trade_id, "option_symbol": self.option_symbol,
                "trades": self.book.get_trades()[:30],
            }
