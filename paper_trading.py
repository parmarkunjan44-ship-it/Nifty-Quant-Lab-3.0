"""PDHL-to-Kite paper execution primitives.

This module is deliberately isolated from the existing PDHL signal engine and
contains NO live order-placement calls. It consumes confirmed spot signals and
market snapshots supplied by an adapter. All exits are triggered by NIFTY spot.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
from math import erf, exp, floor, log, sqrt
from pathlib import Path
import json
import sqlite3
from typing import Iterable, Optional

PDHL_SL_BUFFER_POINTS = 10.0
PDHL_REWARD_RISK = 5.0


@dataclass(frozen=True)
class OptionCandidate:
    tradingsymbol: str
    instrument_token: int
    expiry: date
    strike: float
    option_type: str  # CE or PE
    lot_size: int
    ltp: float
    delta: Optional[float] = None


@dataclass(frozen=True)
class ContractSelection:
    contract: OptionCandidate
    abs_delta: float
    estimated_loss_per_lot: float
    premium_cost_per_lot: float
    risk_budget: float
    lots: int


@dataclass(frozen=True)
class PaperTradePlan:
    trade_date: date
    direction: str  # LONG or SHORT, in NIFTY spot
    setup: str
    signal_time: datetime
    entry_time: datetime
    spot_entry: float
    spot_stop: float
    spot_target: float
    initial_risk_points: float
    risk_budget: float
    selection: ContractSelection


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + erf(x / sqrt(2.0)))


def black_scholes_delta(
    spot: float, strike: float, time_years: float, risk_free_rate: float,
    volatility: float, option_type: str
) -> float:
    """European index-option delta; no dividend-yield adjustment."""
    if min(spot, strike, time_years, volatility) <= 0:
        raise ValueError("spot, strike, time and volatility must be positive")
    t_sqrt = sqrt(time_years)
    d1 = (log(spot / strike) + (risk_free_rate + 0.5 * volatility**2) * time_years) / (volatility * t_sqrt)
    kind = option_type.upper()
    if kind == "CE":
        return _norm_cdf(d1)
    if kind == "PE":
        return _norm_cdf(d1) - 1.0
    raise ValueError("option_type must be CE or PE")


def black_scholes_price(
    spot: float, strike: float, time_years: float, risk_free_rate: float,
    volatility: float, option_type: str
) -> float:
    """European Black-Scholes price used only to infer IV from an observed LTP."""
    if time_years <= 0:
        return max(spot - strike, 0.0) if option_type.upper() == "CE" else max(strike - spot, 0.0)
    d1 = (log(spot / strike) + (risk_free_rate + 0.5 * volatility**2) * time_years) / (volatility * sqrt(time_years))
    d2 = d1 - volatility * sqrt(time_years)
    discounted_strike = strike * exp(-risk_free_rate * time_years)
    if option_type.upper() == "CE":
        return spot * _norm_cdf(d1) - discounted_strike * _norm_cdf(d2)
    if option_type.upper() == "PE":
        return discounted_strike * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
    raise ValueError("option_type must be CE or PE")


def implied_volatility_from_ltp(
    premium: float, spot: float, strike: float, time_years: float,
    risk_free_rate: float, option_type: str
) -> float:
    """Bisection IV estimate. Returns annualized volatility as a decimal."""
    if premium <= 0 or spot <= 0 or strike <= 0 or time_years <= 0:
        raise ValueError("premium, spot, strike and time must be positive")
    intrinsic = max(spot - strike, 0.0) if option_type.upper() == "CE" else max(strike - spot, 0.0)
    if premium < intrinsic:
        raise ValueError("Option LTP is below intrinsic value; cannot infer IV")
    lo, hi = 1e-4, 5.0
    p_hi = black_scholes_price(spot, strike, time_years, risk_free_rate, hi, option_type)
    if premium > p_hi:
        raise ValueError("Option LTP exceeds model price at 500% IV")
    for _ in range(100):
        mid = (lo + hi) / 2.0
        model = black_scholes_price(spot, strike, time_years, risk_free_rate, mid, option_type)
        if model < premium:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def estimate_delta(
    candidate: OptionCandidate, spot: float, now: datetime,
    risk_free_rate: float = 0.06
) -> float:
    """Use a supplied delta if present; otherwise infer IV from LTP and estimate BS delta."""
    if candidate.delta is not None:
        value = float(candidate.delta)
        if not 0.0 < abs(value) <= 1.0:
            raise ValueError(f"Invalid delta for {candidate.tradingsymbol}")
        return abs(value)
    expiry_at = datetime.combine(candidate.expiry, datetime.max.time()).replace(
        hour=15, minute=30, second=0, microsecond=0, tzinfo=now.tzinfo
    )
    seconds = (expiry_at - now).total_seconds()
    time_years = seconds / (365.0 * 24.0 * 60.0 * 60.0)
    if time_years <= 0:
        raise ValueError("Cannot estimate expiry-day delta after expiry session")
    iv = implied_volatility_from_ltp(
        candidate.ltp, spot, candidate.strike, time_years,
        risk_free_rate, candidate.option_type
    )
    return abs(black_scholes_delta(
        spot, candidate.strike, time_years, risk_free_rate, iv, candidate.option_type
    ))


def select_option_contract(
    candidates: Iterable[OptionCandidate], direction: str, trade_date: date,
    spot_sl_points: float, capital: float, risk_fraction: float = 0.02,
    now: Optional[datetime] = None, risk_free_rate: float = 0.06
) -> Optional[ContractSelection]:
    """Select the highest absolute-Delta contract that fits risk and capital.

    Expiry must be strictly after trade_date, so an expiry-day signal rolls to
    the next listed expiry. No liquidity/spread ranking is applied.
    """
    side = direction.upper()
    if side not in {"LONG", "SHORT"}:
        raise ValueError("direction must be LONG or SHORT")
    if capital <= 0 or spot_sl_points <= 0 or not 0 < risk_fraction <= 1:
        raise ValueError("capital, spot SL distance and risk_fraction must be positive")
    option_type = "CE" if side == "LONG" else "PE"
    budget = capital * risk_fraction
    current_time = now or datetime.now().astimezone()
    eligible: list[ContractSelection] = []
    for c in candidates:
        if c.option_type.upper() != option_type or c.expiry <= trade_date:
            continue
        if c.lot_size <= 0 or c.ltp <= 0:
            continue
        try:
            delta = estimate_delta(c, spot=float("nan"), now=current_time, risk_free_rate=risk_free_rate) if c.delta is not None else None
        except (ValueError, TypeError):
            continue
        # For candidates without a feed-supplied Delta, the caller should pass
        # a candidate with a precomputed Delta from estimate_delta using spot.
        if delta is None:
            continue
        loss_per_lot = delta * spot_sl_points * c.lot_size
        premium_per_lot = c.ltp * c.lot_size
        lots_by_risk = floor(budget / loss_per_lot) if loss_per_lot > 0 else 0
        lots_by_capital = floor(capital / premium_per_lot) if premium_per_lot > 0 else 0
        lots = min(lots_by_risk, lots_by_capital)
        if lots >= 1:
            eligible.append(ContractSelection(c, delta, loss_per_lot, premium_per_lot, budget, lots))
    if not eligible:
        return None
    eligible.sort(key=lambda x: (x.abs_delta, -x.contract.expiry.toordinal()), reverse=True)
    return eligible[0]


def select_option_contract_with_spot(
    candidates: Iterable[OptionCandidate], direction: str, trade_date: date,
    spot: float, spot_sl_points: float, capital: float,
    risk_fraction: float = 0.02, now: Optional[datetime] = None,
    risk_free_rate: float = 0.06
) -> Optional[ContractSelection]:
    """Spot-aware selector; computes model Delta when the quote lacks one."""
    prepared = []
    current_time = now or datetime.now().astimezone()
    for c in candidates:
        try:
            d = estimate_delta(c, spot, current_time, risk_free_rate)
        except (ValueError, TypeError, ZeroDivisionError):
            continue
        prepared.append(OptionCandidate(
            c.tradingsymbol, c.instrument_token, c.expiry, c.strike,
            c.option_type, c.lot_size, c.ltp, d
        ))
    return select_option_contract(
        prepared, direction, trade_date, spot_sl_points, capital,
        risk_fraction, current_time, risk_free_rate
    )


def build_trade_plan(
    signal: dict, next_candle: dict, candidates: Iterable[OptionCandidate],
    capital: float, risk_fraction: float = 0.02,
    now: Optional[datetime] = None
) -> Optional[PaperTradePlan]:
    """Convert a confirmed PDHL signal into a paper-trade plan.

    Signal fields: datetime, signal (LONG/SHORT), setup, low, high.
    Next candle fields: datetime, open. Spot SL uses the original signal candle
    extreme plus/minus the fixed 10-point buffer; target is fixed at 5R.
    """
    side = str(signal.get("signal", "")).upper()
    if side not in {"LONG", "SHORT"}:
        raise ValueError("signal must be LONG or SHORT")
    entry = float(next_candle["open"])
    stop = (float(signal["low"]) - PDHL_SL_BUFFER_POINTS if side == "LONG"
            else float(signal["high"]) + PDHL_SL_BUFFER_POINTS)
    risk_points = entry - stop if side == "LONG" else stop - entry
    if risk_points <= 0:
        return None
    target = (entry + PDHL_REWARD_RISK * risk_points if side == "LONG"
              else entry - PDHL_REWARD_RISK * risk_points)
    signal_time = pd_timestamp(signal["datetime"])
    entry_time = pd_timestamp(next_candle["datetime"])
    trade_day = entry_time.date()
    selection = select_option_contract_with_spot(
        candidates, side, trade_day, entry, risk_points, capital,
        risk_fraction, now or entry_time
    )
    if selection is None:
        return None
    return PaperTradePlan(
        trade_date=trade_day, direction=side, setup=str(signal.get("setup", "")),
        signal_time=signal_time, entry_time=entry_time, spot_entry=entry,
        spot_stop=stop, spot_target=target, initial_risk_points=risk_points,
        risk_budget=capital * risk_fraction, selection=selection
    )


def pd_timestamp(value) -> datetime:
    """Parse pandas/Python timestamps without introducing a pandas dependency."""
    if isinstance(value, datetime):
        return value
    if hasattr(value, "to_pydatetime"):
        return value.to_pydatetime()
    return datetime.fromisoformat(str(value))


class PaperTradeBook:
    """SQLite-backed paper position book. Never submits broker orders."""

    def __init__(self, db_path: str | Path = "nql_paper_trades.sqlite3"):
        self.db_path = str(db_path)
        self._init_db()

    def _connect(self):
        con = sqlite3.connect(self.db_path, timeout=20)
        con.row_factory = sqlite3.Row
        return con

    def _init_db(self):
        with self._connect() as con:
            con.execute("""
                CREATE TABLE IF NOT EXISTS paper_trades (
                    trade_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trade_date TEXT NOT NULL,
                    status TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    option_entry REAL NOT NULL,
                    option_exit REAL,
                    spot_exit REAL,
                    exit_reason TEXT,
                    pnl REAL,
                    created_at TEXT NOT NULL,
                    closed_at TEXT
                )
            """)
            con.execute("CREATE INDEX IF NOT EXISTS idx_paper_trades_day ON paper_trades(trade_date)")

    @staticmethod
    def _plan_json(plan: PaperTradePlan) -> str:
        payload = asdict(plan)
        payload["trade_date"] = plan.trade_date.isoformat()
        payload["signal_time"] = plan.signal_time.isoformat()
        payload["entry_time"] = plan.entry_time.isoformat()
        payload["selection"]["contract"]["expiry"] = plan.selection.contract.expiry.isoformat()
        return json.dumps(payload, default=str)

    def open_trade(self, plan: PaperTradePlan, option_entry_ltp: float) -> int:
        if option_entry_ltp <= 0:
            raise ValueError("option_entry_ltp must be positive")
        with self._connect() as con:
            existing = con.execute(
                "SELECT trade_id FROM paper_trades WHERE trade_date=? LIMIT 1",
                (plan.trade_date.isoformat(),)
            ).fetchone()
            if existing:
                raise ValueError("Daily trade limit reached: one trade per day")
            cur = con.execute(
                """INSERT INTO paper_trades
                (trade_date,status,plan_json,option_entry,created_at)
                VALUES (?,?,?,?,?)""",
                (plan.trade_date.isoformat(), "OPEN", self._plan_json(plan),
                 float(option_entry_ltp), datetime.now().astimezone().isoformat())
            )
            return int(cur.lastrowid)

    def process_spot_tick(
        self, trade_id: int, spot_price: float, option_ltp: float,
        timestamp: Optional[datetime] = None,
        force_exit_reason: Optional[str] = None
    ) -> Optional[dict]:
        """Close on spot SL/target, or a caller-authorized forced paper exit."""
        if spot_price <= 0 or option_ltp <= 0:
            raise ValueError("spot_price and option_ltp must be positive")
        ts = timestamp or datetime.now().astimezone()
        with self._connect() as con:
            row = con.execute(
                "SELECT * FROM paper_trades WHERE trade_id=? AND status='OPEN'",
                (int(trade_id),)
            ).fetchone()
            if row is None:
                return None
            plan = json.loads(row["plan_json"])
            side = plan["direction"]
            stop, target = float(plan["spot_stop"]), float(plan["spot_target"])
            reason = force_exit_reason
            if reason is None and side == "LONG":
                if spot_price <= stop:
                    reason = "SPOT_SL"
                elif spot_price >= target:
                    reason = "SPOT_TARGET"
            elif reason is None:
                if spot_price >= stop:
                    reason = "SPOT_SL"
                elif spot_price <= target:
                    reason = "SPOT_TARGET"
            if reason is None:
                return None
            qty = int(plan["selection"]["contract"]["lot_size"]) * int(plan["selection"]["lots"])
            pnl = (float(option_ltp) - float(row["option_entry"])) * qty
            con.execute(
                """UPDATE paper_trades SET status='CLOSED', option_exit=?, spot_exit=?,
                exit_reason=?, pnl=?, closed_at=? WHERE trade_id=? AND status='OPEN'""",
                (float(option_ltp), float(spot_price), reason, pnl, ts.isoformat(), int(trade_id))
            )
            return {
                "trade_id": int(trade_id), "exit_reason": reason,
                "spot_exit": float(spot_price), "option_exit": float(option_ltp),
                "quantity": qty, "gross_pnl": pnl, "closed_at": ts.isoformat()
            }

    def get_trades(self) -> list[dict]:
        with self._connect() as con:
            rows = con.execute("SELECT * FROM paper_trades ORDER BY trade_id DESC").fetchall()
            return [dict(r) for r in rows]

    def get_open_trades(self) -> list[dict]:
        with self._connect() as con:
            rows = con.execute("SELECT * FROM paper_trades WHERE status='OPEN' ORDER BY trade_id").fetchall()
            return [dict(r) for r in rows]
