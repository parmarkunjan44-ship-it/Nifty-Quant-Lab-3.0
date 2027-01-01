"""Unit tests for the isolated paper-trading primitives."""
from datetime import date, datetime, timezone
import tempfile
import unittest

from paper_trading import (
    OptionCandidate, PaperTradeBook, build_trade_plan,
    select_option_contract_with_spot,
)


class PaperTradingTests(unittest.TestCase):
    def setUp(self):
        self.day = date(2026, 12, 24)
        self.now = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)

    def candidate(self, symbol, expiry, kind="CE", delta=0.25, ltp=100.0):
        return OptionCandidate(
            tradingsymbol=symbol, instrument_token=123,
            expiry=expiry, strike=25000, option_type=kind,
            lot_size=75, ltp=ltp, delta=delta
        )

    def test_expiry_day_skips_same_day_expiry(self):
        candidates = [
            self.candidate("TODAY", self.day, delta=0.90),
            self.candidate("NEXT", date(2026, 12, 31), delta=0.25),
        ]
        selected = select_option_contract_with_spot(
            candidates, "LONG", self.day, 25000, 20, 50000,
            now=self.now
        )
        self.assertIsNotNone(selected)
        self.assertEqual(selected.contract.tradingsymbol, "NEXT")

    def test_highest_delta_that_fits_risk_is_selected(self):
        # Risk budget = 2% of 50,000 = 1,000.
        # At 50 spot points and lot size 75, delta .26 costs 975/lot;
        # delta .30 costs 1,125/lot and must be rejected.
        candidates = [
            self.candidate("LOWER", date(2026, 12, 31), delta=0.20),
            self.candidate("BEST_ELIGIBLE", date(2026, 12, 31), delta=0.26),
            self.candidate("TOO_HIGH", date(2026, 12, 31), delta=0.30),
        ]
        selected = select_option_contract_with_spot(
            candidates, "LONG", self.day, 25000, 50, 50000,
            now=self.now
        )
        self.assertEqual(selected.contract.tradingsymbol, "BEST_ELIGIBLE")
        self.assertEqual(selected.lots, 1)

    def test_direction_maps_long_to_ce_and_short_to_pe(self):
        candidates = [
            self.candidate("CALL", date(2026, 12, 31), "CE", 0.25),
            self.candidate("PUT", date(2026, 12, 31), "PE", 0.25),
        ]
        call = select_option_contract_with_spot(candidates, "LONG", self.day, 25000, 20, 50000, now=self.now)
        put = select_option_contract_with_spot(candidates, "SHORT", self.day, 25000, 20, 50000, now=self.now)
        self.assertEqual(call.contract.option_type, "CE")
        self.assertEqual(put.contract.option_type, "PE")

    def test_spot_target_closes_paper_position(self):
        signal = {
            "datetime": datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
            "signal": "LONG", "setup": "PDH momentum",
            "low": 24980, "high": 25020,
        }
        next_candle = {
            "datetime": datetime(2026, 12, 24, 10, 5, tzinfo=timezone.utc),
            "open": 25000,
        }
        candidate = self.candidate("NIFTY_CALL", date(2026, 12, 31), delta=0.25)
        plan = build_trade_plan(signal, next_candle, [candidate], capital=50000, now=self.now)
        self.assertIsNotNone(plan)
        self.assertEqual(plan.spot_stop, 24970)
        self.assertEqual(plan.spot_target, 25150)  # 5R x 30 points

        with tempfile.TemporaryDirectory() as tmp:
            book = PaperTradeBook(f"{tmp}/paper.sqlite")
            trade_id = book.open_trade(plan, option_entry_ltp=100)
            self.assertIsNone(book.process_spot_tick(trade_id, 25149, 120, self.now))
            closed = book.process_spot_tick(trade_id, 25150, 130, self.now)
            self.assertEqual(closed["exit_reason"], "SPOT_TARGET")
            self.assertEqual(closed["gross_pnl"], 2250.0)


    def test_multiple_lots_allowed_when_risk_budget_supports_them(self):
        signal = {
            "datetime": datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
            "signal": "LONG", "setup": "PDH momentum",
            "low": 24980, "high": 25020,
        }
        next_candle = {
            "datetime": datetime(2026, 12, 24, 10, 5, tzinfo=timezone.utc),
            "open": 25000,
        }
        candidate = self.candidate("MULTI_LOT", date(2026, 12, 31), delta=0.25, ltp=100)
        plan = build_trade_plan(signal, next_candle, [candidate], capital=100000, now=self.now)
        self.assertEqual(plan.selection.lots, 3)
        self.assertEqual(plan.spot_stop, 24970)
        self.assertEqual(plan.spot_target, 25150)

    def test_short_stop_is_signal_high_plus_fixed_ten_points(self):
        signal = {
            "datetime": datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
            "signal": "SHORT", "setup": "PDL trap",
            "low": 24980, "high": 25020,
        }
        next_candle = {
            "datetime": datetime(2026, 12, 24, 10, 5, tzinfo=timezone.utc),
            "open": 25000,
        }
        candidate = self.candidate("NIFTY_PUT", date(2026, 12, 31), "PE", 0.25)
        plan = build_trade_plan(signal, next_candle, [candidate], capital=50000, now=self.now)
        self.assertEqual(plan.spot_stop, 25030)
        self.assertEqual(plan.spot_target, 24850)


    def test_forced_end_of_day_exit_closes_even_before_sl_or_target(self):
        signal = {
            "datetime": datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
            "signal": "LONG", "setup": "PDH momentum",
            "low": 24980, "high": 25020,
        }
        next_candle = {
            "datetime": datetime(2026, 12, 24, 10, 5, tzinfo=timezone.utc),
            "open": 25000,
        }
        candidate = self.candidate("NIFTY_CALL", date(2026, 12, 31), delta=0.25)
        plan = build_trade_plan(signal, next_candle, [candidate], capital=50000, now=self.now)
        with tempfile.TemporaryDirectory() as tmp:
            book = PaperTradeBook(f"{tmp}/paper.sqlite")
            trade_id = book.open_trade(plan, option_entry_ltp=100)
            closed = book.process_spot_tick(
                trade_id, 25020, 110,
                datetime(2026, 12, 24, 15, 25, tzinfo=timezone.utc),
                force_exit_reason="EOD_1525",
            )
            self.assertEqual(closed["exit_reason"], "EOD_1525")
            self.assertEqual(closed["gross_pnl"], 750.0)

    def test_one_trade_per_day_is_enforced(self):
        signal = {
            "datetime": datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
            "signal": "SHORT", "setup": "PDL trap",
            "low": 24980, "high": 25020,
        }
        next_candle = {
            "datetime": datetime(2026, 12, 24, 10, 5, tzinfo=timezone.utc),
            "open": 25000,
        }
        candidate = self.candidate("NIFTY_PUT", date(2026, 12, 31), "PE", 0.25)
        plan = build_trade_plan(signal, next_candle, [candidate], capital=50000, now=self.now)
        with tempfile.TemporaryDirectory() as tmp:
            book = PaperTradeBook(f"{tmp}/paper.sqlite")
            book.open_trade(plan, 100)
            with self.assertRaisesRegex(ValueError, "one trade per day"):
                book.open_trade(plan, 100)


if __name__ == "__main__":
    unittest.main()
