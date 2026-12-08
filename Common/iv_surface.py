import numpy as np
import pandas as pd

from Config.settings import load
from Data.DataBase.access import get_option_iv

# The ONE implied-vol source for v2.0: ModelChain, valuation, delta and Risk all ask here,
# so an option is never priced on one vol and hedged on another.
# Bloomberg grid: tenor (30/60/90/180 calendar days) x moneyness (90..110 = strike as % of spot).
# Between grid points --> straight line across moneyness, straight line in total variance across time.
# Past the edges     --> flat (e.g. a held option with 5 days left uses the 30-day vol)

SETTINGS = load("backtest.yaml", "option_pricing")
IV_SOURCE = SETTINGS["iv_source"]
MAX_AGE_DAYS = SETTINGS["iv_max_age_days"]
MONEYNESS_TYPE = "pct_spot"      # the grid we loaded; the delta grid isn't used
DAYS_PER_YEAR = 365.0            # tenors are calendar days (ACT/365, same as Common/option_pricing)


def _to_grids(rows):
    """Long IV rows --> one block: date x tenor x moneyness (missing cells = NaN)

    Keyword arguments:
    rows -- one underlying's rows from get_option_iv (include_metadata=True)
    Return: obs dates, known_at dates, tenors, moneyness, iv block
    """
    rows = rows.assign(obs_date=pd.to_datetime(rows["obs_date"]), known_at=pd.to_datetime(rows["known_at"]))
    tenors = np.sort(rows["tenor_days"].unique()).astype(float)
    moneyness = np.sort(rows["moneyness"].unique()).astype(float)
    dates = np.sort(rows["obs_date"].unique())

    # every (date, tenor) gets a row, even a missing one --> reshape straight into 3D
    full = pd.MultiIndex.from_product([dates, tenors], names=["obs_date", "tenor_days"])
    table = rows.pivot_table(index=["obs_date", "tenor_days"], columns="moneyness", values="iv", aggfunc="last")
    table = table.reindex(index=full, columns=moneyness)
    block = table.to_numpy(float).reshape(len(dates), len(tenors), len(moneyness))

    known = rows.groupby("obs_date")["known_at"].max().reindex(dates)
    return dates.astype("datetime64[ns]"), known.to_numpy("datetime64[ns]"), tenors, moneyness, block


def _smile(moneyness, ivs, m):
    """One tenor's iv at moneyness m: straight line between points, flat past the edges (missing cells skipped)"""
    ok = ~np.isnan(ivs)
    if not ok.any():
        return np.full(len(m), np.nan)
    return np.interp(m, moneyness[ok], ivs[ok])


def _across_time(tenors, smile_ivs, days):
    """Joins the tenors: straight line in total variance (iv^2 x time), flat iv past the edges

    Keyword arguments:
    tenors -- grid tenors in calendar days
    smile_ivs -- iv at our moneyness, one per tenor (rows = tenors, cols = strikes)
    days -- calendar days to expiry
    Return: iv per strike
    """
    ok = ~np.isnan(smile_ivs).any(axis=1)          # a tenor with no smile at all is skipped
    tenors, smile_ivs = tenors[ok], smile_ivs[ok]
    if len(tenors) == 0:
        raise ValueError("IV grid has no usable tenors on that day.")

    if days <= tenors[0]:
        return smile_ivs[0]
    if days >= tenors[-1]:
        return smile_ivs[-1]

    # the two tenors either side --> blend their total variance by time
    hi = np.searchsorted(tenors, days)
    lo = hi - 1
    w_lo = smile_ivs[lo] ** 2 * tenors[lo]
    w_hi = smile_ivs[hi] ** 2 * tenors[hi]
    share = (days - tenors[lo]) / (tenors[hi] - tenors[lo])
    w = w_lo + share * (w_hi - w_lo)
    return np.sqrt(w / days)


class IVSurface:
    """Implied vol for any expiry and strike, as known on a day. A class because it holds the loaded grids"""

    def __init__(self, underlyings, start, end):
        """Loads every grid for the run once

        Keyword arguments:
        underlyings -- e.g. ["spx", "ndx", "tqqq"]
        start, end -- the run's first and last day
        """
        first = pd.Timestamp(start) - pd.Timedelta(days=MAX_AGE_DAYS)
        # as_of=end keeps the newest version per cell; fine while Bloomberg grids are never revised
        # (one version per cell today). known_at is kept and checked on every lookup
        rows = get_option_iv(underlyings, first, end, as_of=end, moneyness_type=MONEYNESS_TYPE,
                             source=IV_SOURCE, include_metadata=True)
        self.grids = {}
        for und, und_rows in rows.groupby("underlying"):
            self.grids[und] = _to_grids(und_rows)
        self._last = {}     # underlying --> (as_of, grid): the chain asks many times per day, find the grid once

    def grid_on(self, underlying, as_of):
        """The newest grid known on as_of (raises if none, or older than iv_max_age_days)

        Return: obs date, (tenors, moneyness, iv table)
        """
        day = pd.Timestamp(as_of).normalize()
        cached = self._last.get(underlying)
        if cached is not None and cached[0] == day:
            return cached[1]

        if underlying not in self.grids:
            raise KeyError(f"No IV grid loaded for {underlying}.")
        dates, known, tenors, moneyness, block = self.grids[underlying]

        # --> last grid dated on/before today AND already known today (no look-ahead)
        usable = np.nonzero((dates <= day.to_datetime64()) & (known <= day.to_datetime64()))[0]
        if len(usable) == 0:
            raise ValueError(f"No IV grid for {underlying} known by {day.date()}.")
        i = usable[-1]
        obs = pd.Timestamp(dates[i])
        if (day - obs).days > MAX_AGE_DAYS:
            raise ValueError(f"IV grid for {underlying} is stale on {day.date()}: newest is {obs.date()}.")

        found = (obs, (tenors, moneyness, block[i]))
        self._last[underlying] = (day, found)
        return found

    def iv(self, underlying, expiry, strike, as_of, spot):
        """Implied vol for one expiry and one strike (or an array of strikes)

        Keyword arguments:
        underlying -- e.g. "spx"
        expiry -- option expiry date
        strike -- a strike, or a numpy array of strikes
        as_of -- decision day (only grids known by then are used)
        spot -- the underlying's price on as_of (sets the moneyness)
        Return: annualised iv as a decimal (0.20 = 20%), same shape as strike
        """
        if not spot > 0:
            raise ValueError(f"spot must be positive, got {spot}.")
        _, (tenors, moneyness, table) = self.grid_on(underlying, as_of)

        days = (pd.Timestamp(expiry).normalize() - pd.Timestamp(as_of).normalize()).days
        if days < 0:
            raise ValueError(f"Expiry {expiry} is before {as_of}.")

        m = np.atleast_1d(np.asarray(strike, dtype=float)) / spot * 100.0
        smile_ivs = np.array([_smile(moneyness, row, m) for row in table]).reshape(len(tenors), len(m))
        out = _across_time(tenors, smile_ivs, days)
        return out if np.ndim(strike) > 0 else float(out[0])
