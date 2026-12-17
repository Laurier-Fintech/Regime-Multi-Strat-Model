from datetime import date, timedelta
from math import log

import numpy as np
import pandas as pd

from Common.calendar import SessionCalendar
from Common.option_pricing import ExerciseStyle, OptionInputs, OptionType, PricingModel, price_option
from Config.settings import load

# raw.option_quotes is empty, so in a backtest every option price is MODEL-PRICED:
# IV surface (Common/iv_surface.py) + spot (close of the day) + T-bill rate --> shared pricer --> mid,
# then bid/ask = mid -/+ a half-spread. Every row says so: source = "model_iv_grid".
# Jacob's sleeves read get_option_chain(); SimBroker and valuation read quote() for one held contract.
# Expiries: monthly (3rd Friday, or the session before if that Friday is a holiday)

SETTINGS = load("backtest.yaml", "option_pricing")
SOURCE = SETTINGS["source_tag"]
MIN_DAYS, MAX_DAYS = SETTINGS["expiry_days"]
LOW_PCT, HIGH_PCT = SETTINGS["strike_range_pct"]
STEPS = SETTINGS["strike_steps"]
HALF_SPREAD_PCT = SETTINGS["half_spread_pct"]
MIN_HALF_SPREAD = SETTINGS["min_half_spread"]
TREE_STEPS = SETTINGS["crr_tree_steps"]
EXTEND_DAYS = SETTINGS["calendar_extend_days"]
UNDERLYINGS = SETTINGS["underlyings"]
DAYS_PER_YEAR = 365.0     # ACT/365, same as the IV grid tenors and Common/option_pricing


def backtest_calendar(trading_days):
    """Real trading days, then plain weekdays after the data ends (expiries can be 180 days past it)

    Keyword arguments:
    trading_days -- the run's days (dates the market was open)
    Return: SessionCalendar for the sleeves and the chain
    """
    days = sorted({pd.Timestamp(d).date() for d in trading_days})
    extra = [days[-1] + timedelta(days=i) for i in range(1, EXTEND_DAYS + 1)]
    extra = [d for d in extra if d.weekday() < 5]     # no holidays known past the data (Sprint 4: holiday-aware)
    return SessionCalendar(tuple(days + extra))


def option_id(underlying, expiry, call_put, strike):
    """Canonical ID (HANDSHAKE.md section 4): tqqq_20270115_P_50, spx_20270115_C_6100, x_..._52.5"""
    k = f"{strike:.6f}".rstrip("0").rstrip(".")
    return f"{underlying}_{expiry:%Y%m%d}_{call_put}_{k}"


def parse_id(instrument_id):
    """Canonical option ID --> (underlying, expiry, call_put, strike)"""
    underlying, ymd, call_put, k = instrument_id.rsplit("_", 3)
    return underlying, date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:])), call_put, float(k)


def _third_friday(year, month):
    """The 3rd Friday of a month (standard monthly expiry)"""
    first = date(year, month, 1)
    return first + timedelta(days=(4 - first.weekday()) % 7 + 14)


def _strike_step(spot):
    """Strike spacing for this spot price (Config strike_steps)"""
    for band in STEPS:
        if band["below"] is None or spot < band["below"]:
            return band["step"]
    raise ValueError("strike_steps needs a last band with below: null.")


def _strikes(spot):
    """Every strike on the step grid from LOW_PCT to HIGH_PCT of spot (same grid day to day)"""
    step = _strike_step(spot)
    lo = np.ceil(spot * LOW_PCT / 100 / step) * step
    hi = np.floor(spot * HIGH_PCT / 100 / step) * step
    return np.round(np.arange(lo, hi + step / 2, step), 6)


def _bid_ask(mid):
    """mid -/+ half-spread, bid never below 0 (Jacob's spread filter then drops near-zero quotes)"""
    half = max(HALF_SPREAD_PCT * mid, MIN_HALF_SPREAD)
    return max(mid - half, 0.0), mid + half


class ModelChain:
    """Model-priced option chains for a backtest. A class because it holds the surface, book and today's chains"""

    def __init__(self, surface, book, calendar):
        """
        Keyword arguments:
        surface -- IVSurface for the run
        book -- MarketBook with the underlyings' prices and "tbill_3m"
        calendar -- SessionCalendar from backtest_calendar()
        """
        self.surface = surface
        self.book = book
        self.calendar = calendar
        self._chains = {}      # (underlying, day) --> chain, built once per day

    def _inputs(self, underlying, day):
        """Spot (today's close only), rate and dividend yield for one underlying on one day"""
        if underlying not in UNDERLYINGS:
            raise KeyError(f"{underlying} has no option_pricing.underlyings entry.")
        closes = self.book.last_prices([underlying], day)
        if underlying not in closes or closes[underlying][1] != pd.Timestamp(day):
            raise ValueError(f"No close for {underlying} on {day}: can't price its options.")
        rate = self.book.series("tbill_3m", day)
        if len(rate) == 0:
            raise ValueError(f"No T-bill rate known on {day}.")
        r = log(1 + rate.iloc[-1] / 100)                 # percent --> continuous rate
        return closes[underlying][0], r, UNDERLYINGS[underlying]["dividend_yield"]

    def _expiries(self, day):
        """Monthly expiries MIN_DAYS..MAX_DAYS out (holiday Friday --> the session before)"""
        out = []
        month = date(day.year, day.month, 1)
        while (month - day).days <= MAX_DAYS:
            expiry = _third_friday(month.year, month.month)
            while not self.calendar.is_session(expiry):
                expiry -= timedelta(days=1)
            if MIN_DAYS <= (expiry - day).days <= MAX_DAYS:
                out.append(expiry)
            month = (month + timedelta(days=32)).replace(day=1)
        return out

    def _price(self, underlying, expiry, call_put, strike, iv, spot, r, q, day):
        """One model mid from the shared pricer (BSM for European, CRR for American)"""
        american = UNDERLYINGS[underlying]["exercise"] == "american"
        # an American call with no dividend is never exercised early --> same price as European, and BSM is ~100x faster
        if american and call_put == "C" and q == 0:
            american = False
        inputs = OptionInputs(
            OptionType(call_put), ExerciseStyle.AMERICAN if american else ExerciseStyle.EUROPEAN,
            spot, strike, (expiry - day).days / DAYS_PER_YEAR, iv, r, q)
        if american:
            return price_option(inputs, model=PricingModel.CRR, tree_steps=TREE_STEPS)
        return price_option(inputs, model=PricingModel.BLACK_SCHOLES)

    def get_option_chain(self, underlying, *, as_of):
        """Today's model-priced chain, in the shape Jacob's chain_rows() checks

        Keyword arguments:
        underlying -- e.g. "spx"
        as_of -- the decision time (datetime) or day
        Return: DataFrame: underlying, obs_date, known_at, source, contract_id, expiry, strike, call_put,
                bid, ask (+ mid, iv, iv_obs_date)
        """
        day = pd.Timestamp(as_of).date()
        key = (underlying, day)
        if key in self._chains:
            return self._chains[key]

        spot, r, q = self._inputs(underlying, day)
        strikes = _strikes(spot)
        iv_date, _ = self.surface.grid_on(underlying, day)
        rows = []
        for expiry in self._expiries(day):
            ivs = self.surface.iv(underlying, expiry, strikes, day, spot)
            for strike, iv in zip(strikes, ivs):
                for call_put in ("C", "P"):
                    mid = self._price(underlying, expiry, call_put, float(strike), float(iv), spot, r, q, day)
                    bid, ask = _bid_ask(mid)
                    rows.append({"underlying": underlying, "obs_date": day, "known_at": day, "source": SOURCE,
                                 "contract_id": option_id(underlying, expiry, call_put, strike),
                                 "expiry": expiry, "strike": float(strike), "call_put": call_put,
                                 "bid": bid, "ask": ask, "mid": mid, "iv": float(iv),
                                 "iv_obs_date": iv_date.date()})

        chain = pd.DataFrame(rows)
        self._chains = {k: v for k, v in self._chains.items() if k[1] == day}   # keep today's only
        self._chains[key] = chain
        return chain

    def quote(self, instrument_id, as_of):
        """One held contract's quote, even off today's strike grid (for SimBroker fills and valuation)

        Return: dict with bid, ask, mid, iv (expiry day --> intrinsic value, no spread)
        """
        underlying, expiry, call_put, strike = parse_id(instrument_id)
        day = pd.Timestamp(as_of).date()
        if expiry < day:
            raise ValueError(f"{instrument_id} expired before {day}; lifecycle should have closed it.")
        spot, r, q = self._inputs(underlying, day)
        if expiry == day:
            mid = max(spot - strike, 0.0) if call_put == "C" else max(strike - spot, 0.0)
            return {"bid": mid, "ask": mid, "mid": mid, "iv": float("nan")}
        iv = self.surface.iv(underlying, expiry, strike, day, spot)
        mid = self._price(underlying, expiry, call_put, strike, iv, spot, r, q, day)
        bid, ask = _bid_ask(mid)
        return {"bid": bid, "ask": ask, "mid": mid, "iv": iv}
