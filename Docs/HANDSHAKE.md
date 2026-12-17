# Sleeves-On Handshake (v2.0): how the engine and the sleeves connect

**Repo:** Laurier-Fintech/Regime-Multi-Strat-Model. **Owners:** Armaan (platform: engine, Portfolio, SimBroker, Risk, option pricing) and Jacob (sleeves + their adapters).
**Goal:** `sleeves_on: true` in `Config/backtest.yaml` runs vol, equity (wheel), reserve and spread sleeves through the full daily loop, from 2008 to today.
**Ground rules:** Python 3.14, numpy/pandas. Every tunable number lives in `Config/*.yaml`, read via `Config/settings.py` (`load(file, section)`). All data reads respect `as_of` (no look-ahead). Jacob's unittest suite (`python -m unittest discover -s tests -p "test_*.py"`) must keep passing.

## 1. The daily loop (sleeves on)
One decision per trading day `D`, made at the close. Fills happen at D's close, the same as v1.0.
1. **Start of day:** `Portfolio/lifecycle.py` settles expiries and assignments from the previous session, then splits, dividends and T-bill interest are applied.
2. **Regime:** 4 mood probabilities. If the regime is still warming up (None), no sleeve is called and nothing trades.
3. **Allocator + VIX breaker:** a weight per sleeve: `vol`, `equity`, `spread`, `reserve`.
4. **Per sleeve:** `capital_budget = weight × total NAV`. Build a `SleeveContext` and call `sleeve.generate_targets(context)`.
5. **Risk:** RiskManagement checks the **whole book** (all sleeves' targets + current holdings).
6. **Portfolio:** targets minus held, per slice, gives orders. These go to SimBroker, fills come back, then positions, ledger and valuation update.
7. Everything is saved to `trading.duckdb`.

## 2. What the engine hands each sleeve
Jacob's existing `Sleeves/base_sleeve.SleeveContext`, unchanged:
```python
SleeveContext(
    as_of=datetime.combine(D, DECISION_TIME, tzinfo=ZoneInfo("America/New_York")),  # DECISION_TIME from config, e.g. 16:15
    capital_budget=weight[sleeve_id] * nav_total,       # base currency USD, >= 0
    regime_probabilities={"calm-bull": p1, "calm-bear": p2, "stressed-bull": p3, "stressed-bear": p4},
)
```
- The sleeve IDs are exactly `vol`, `equity`, `spread`, `reserve`.
- A budget of 0 means "flatten this sleeve". The sleeve is still called.
- `DECISION_TIME` and the timezone go in `Config/backtest.yaml` under `run:`. Jacob's adapters must use the same values, e.g. `VolDataConfig.available_time` ≤ `DECISION_TIME`.

## 3. What each sleeve hands back
A `list[TargetPosition]`: the **complete** desired holdings for that sleeve. Omitted means target 0.
- **Change requested (Jacob):** add `strategy_id: str` to `TargetPosition`, with the default = `sleeve_id`. Portfolio needs it to keep `wheel` and `stress_put_spread` apart in positions, orders and fills. The schema already has `strategy_id`.
- `group_id=None` is stored as `''` in the database. Portfolio keeps slices keyed by `(sleeve, instrument_id, strategy_id, group_id)`.
- Orders stay per slice, so every fill carries its sleeve, strategy and group.
- Sleeves never send orders, cancel orders or apply assignment.

## 4. Instrument IDs + contract master
**One canonical ID format**, used everywhere: sleeves, Portfolio, SimBroker and the database.
- **Shares/ETFs/indexes:** the `meta.series` id, e.g. `tqqq`, `spy`, `gld`.
- **Options:** `{underlying}_{YYYYMMDD}_{C|P}_{strike}`, e.g. `tqqq_20270115_P_50`, `spx_20270115_C_6100`. The strike is written without trailing zeros (`52.5`, `50`).
- **`series_id`** (settlement family): `{underlying}:std`, meaning standard listed terms (100-share deliverable for ETFs, cash-settled for `spx`/`ndx`).
- **Multipliers:** 100 for all v2.0 options. Currency: USD only.
- **Exercise style:** `spx`/`ndx` are European and cash-settled; ETF options (`tqqq`, `tlt`, `gld`, `spy`, `qqq`) are American with physical delivery.

**Contract master: Jacob builds `Common/instruments.py`**, shared by sleeves and Portfolio:
- Implements `EquityInstruments` (`resolve_option`, `get_instrument`) and the vol sleeve's `OptionContractRef` resolution.
- Plus plain helpers Armaan's code will call: `option_id(underlying, expiry, call_put, strike)`, `parse(instrument_id) -> terms`, `multiplier(instrument_id)`, `is_option(instrument_id)`.
- No database needed: everything is derived from the ID plus a small table of per-underlying rules in config.

## 5. Option prices in a backtest (model-priced)
`raw.option_quotes` is empty, so every historical option price is **model-priced from the Bloomberg IV grid** (`raw.option_iv`: spx, ndx, tlt, gld, tqqq; 30–180 days × 90–110% moneyness).

**Armaan builds:**
- **`Common/iv_surface.py`:** `IVSurface(underlyings, start, end).iv(underlying, expiry, strike, as_of, spot) -> float` (strike can be an array; spot = the caller's price on `as_of`, which sets the moneyness). It uses the newest grid known at `as_of`, interpolates linearly in moneyness and in total variance over time, and stays flat beyond the grid edges (including under 30 days, for held options near expiry).
  - It is the **single IV source** for the chain, valuation, delta and Risk Greeks.
- **`Backtesting/option_history.py` → `ModelChain`** with the same method the sleeves already use:
  ```python
  get_option_chain(underlying, *, as_of) -> pd.DataFrame
  # columns: underlying, obs_date, known_at (both = D), source="model_iv_grid", contract_id (= canonical ID),
  #          expiry, strike, call_put, bid, ask   (+ extra: mid, iv, iv_obs_date)
  ```
  - **Expiries:** standard monthly (3rd Friday), from 7 to 180 days out.
  - **Strikes:** a per-underlying grid step from config, covering roughly 80–120% of spot.
  - **Pricing:** Common pricer. Black-Scholes-Merton for spx/ndx (European), CRR for ETFs (American). Rate = `tbill_3m`, dividend yield from config.
  - **Bid/ask** = model mid ± a configured half-spread (% of mid, with a minimum tick). Every row is tagged model-priced.
- **Built 2026-12-17** (`Backtesting/option_history.py`). Also: `quote(instrument_id, as_of)` prices one held contract
  off the strike grid; American calls with zero dividend yield are priced with BSM (identical, never exercised early),
  American puts with CRR (`crr_tree_steps`); `backtest_calendar(trading_days)` builds the `SessionCalendar` the engine
  hands to the chain and the sleeves (real sessions + weekdays past the data end). Good-Friday expiries move to Thursday.
- **SimBroker:** option buys fill at that chain's ask, sells at its bid, using the **same quotes the sleeve saw**. Fills get `is_model_priced=True`, multiplier 100, plus `costs.option_fee_per_contract`.
- **Valuation:** held options are valued at model mid every day.
- **One fee number:** `SelectionPolicy.fee_per_contract` and SimBroker both read `costs.option_fee_per_contract`, so sizing and fills agree.

**Jacob changes:** his market-data adapters (`DatabaseVolMarketData`, the equity one) take an injected **chain source**: any object with `get_option_chain(underlying, *, as_of)`. In a backtest that's `ModelChain`; live it's real quotes. The current "IV grids never manufacture a chain" stays true inside his adapter; the model chain comes in from outside, clearly tagged.

## 6. Holdings view for the sleeves
**Armaan builds `Portfolio/snapshots.py` → `PortfolioView`**, which implements Jacob's `EquityPortfolio` protocol:
```python
get_snapshot(*, sleeve_id, as_of) -> EquityPortfolioSnapshot
```
- **holdings:** our live slices for that sleeve, as `EquityHolding(instrument_id, quantity, strategy_id, group_id)`.
- **open_orders:** from `broker.open_orders()`. Always empty in a backtest, because SimBroker fills or rejects the same day. So `PendingOrdersError` only matters live.
- **lifecycle_events:** the events lifecycle applied up to `as_of` (see §7).
- **available_cash:** shared-pool cash minus the cash already locked as collateral for every open short put in the book. It can be negative.
- `as_of` is exactly the context's `as_of`, and the base currency is USD.
- One `PortfolioView` is built per run and always reads the live book.

## 7. Expiry and assignment
**Armaan builds `Portfolio/lifecycle.py`.** Every event becomes a `Fill` (`order_id=None`) and goes through positions + ledger like any trade.
- **Runs at the start of the first session after expiry day,** using expiry-day close for the in/out-of-the-money test. ITM by ≥ $0.01 is exercised or assigned automatically. No early assignment in v2.0.
- **OTM:** option closes at 0, `fill_type="expiry"`.
- **ITM, physical (ETFs):** the option closes at 0 (`"assignment"` if short, `"exercise"` if long), plus a share fill at the strike × 100 per contract. The share fill gets the **same strategy_id/group_id**, so the wheel knows the shares are its own.
- **ITM, cash-settled (spx/ndx):** the option closes at intrinsic value, `fill_type` as above.
- **Splits:** held options are carried as adjusted contracts (§13.2).
- Each event is also an `EquityLifecycleEvent`:
  - `event_id = fill_id`
  - `event_type` ∈ {`expiry`, `assignment`, `exercise`}
  - `occurred_at` = expiry day at the close
  - `known_at` = the next session's open (both before the next decision)

## 8. Adapters: who, where, interface
| Adapter | Owner | Lives in | Interface |
|---|---|---|---|
| Contract master | Jacob | `Common/instruments.py` | §4 |
| IV surface | Armaan | `Common/iv_surface.py` | `iv(underlying, expiry, strike, as_of, spot)` |
| Model option chain | Armaan | `Backtesting/option_history.py` | `get_option_chain(underlying, *, as_of)` |
| Spot (`market_lookup`) | Jacob | `Sleeves/adapters/spot.py` | `(underlying, as_of) -> MarketSnapshot`, close of D |
| Funding (`CapitalModel` lookup) | Jacob | `Sleeves/adapters/funding.py` | `(instrument_id, as_of) -> CapitalSnapshot`, gross rules from `Config/sleeves.yaml` |
| Delta | Jacob | `Sleeves/adapters/delta.py` | `DeltaSnapshot` via `Common/greeks` + `iv_surface` |
| Holdings view | Armaan | `Portfolio/snapshots.py` | §6 |
| Fast data reader | Armaan | `Data/DataBase/market_book.py` | same signatures as `access.py` (`get_features`, `get_option_iv`, prices), in memory |
| **Sleeve factory** | Jacob | `Sleeves/build.py` | `build_sleeves(settings, reader, chain, portfolio_view, calendar) -> {"vol": ..., "equity": ..., "reserve": ..., "spread": ...}` |

- **Speed:** a full run is ~4,700 days. Adapters must take an **injected reader** (Jacob's `DatabaseVolMarketData` already does) and never call `access.py` per day directly. The engine injects the in-memory MarketBook reader.
- **Calendar:** the engine builds `SessionCalendar` from the run's trading days and passes it in.
- **The engine calls `build_sleeves` once per run.** It's the only place the engine touches sleeve constructors, so Jacob can change wiring without editing the engine.

## 9. Risk
- **v2.0 first pass:** pass-through, with every target logged to `target_positions` (wanted vs approved).
- **After that:** exposure caps (net delta, net vega, short-vol total) across the whole book.
- **How Risk cuts:** it lowers that sleeve's `capital_budget` and **calls `generate_targets` again**. It never edits option quantities itself, so spread ratios and delta hedges stay consistent because the sleeve rebuilds them.
- The VIX breaker stays on the allocator weights, as in v1.0.

## 10. Sleeve notes
- **Vol:** markets and hedges from config, e.g. `spx` hedged with `spy`, `ndx` hedged with `qqq`. The hedge ETFs must be in MarketBook's price list (engine loads every instrument named in `Config/sleeves.yaml`).
- **Equity:** stress on `spx`, premium/wheel on `tqqq`. TQQQ only exists from 2010, so the wheel starts there.
- **Reserve:** the T-bill part is **cash left unspent**, because the ledger already pays `tbill_3m` on the cash pool. The reserve targets only `gld` shares plus the small tail-hedge `spx` puts from `ModelChain`.
- **Spread:** only instruments already in `market_data.duckdb` (ETFs) can be backtested now. Futures/FX need data loaded first, so tell Armaan which series.

## 11. Config
- **`Config/sleeves.yaml`** (Jacob, new): one section per sleeve, plus `selection_policy`, `funding`, `hedges` and the underlying rules for the contract master. Read with `load("sleeves", "<section>")`.
- **`Config/backtest.yaml`** (Armaan): `run.decision_time`, `run.market_timezone`, `costs.option_fee_per_contract`, `option_pricing:` (half-spread, min tick, strike steps, expiry window, dividend yields).

## 12. Errors
- A sleeve that raises (missing data, unfitted model) **stops the run**, with the day and sleeve in the message. It is never treated as "flatten".
- If no model chain exists for an underlying on a day (before its IV history starts), the sleeve raises. Jacob: decide per sleeve whether to skip that market instead (configurable start dates).

## 13. Decisions (agreed 2026-12-07)
1. **Vol horizon snaps to the option.** The sleeve picks the next monthly expiry inside its DTE window first, then sets the forecast horizon to end on that expiry (`horizon_end` = that expiry). Forecast and IV are then for the same window. The model chain lists monthlies only. Done in the vol sleeve 2026-12-07 (Armaan, for Jacob): `forecasters` is now `{market: {horizon: model}}` and `VolSleeve` takes `calendar=`. **Jacob:** fit one HAR per horizon the DTE window produces, and set `min_dte_calendar_days` >= 30 (the IV adapter won't go below the 30-day tenor).
2. **TQQQ splits: carry adjusted contracts.** On a whole-number split (2:1, 3:1) `lifecycle.py` rescales held options the way OCC does: contracts × ratio, strike ÷ ratio, deliverable stays 100 shares, `series_id` stays `tqqq:std`, same strategy/group. Fractional or reverse splits on a held option raise (none expected).
3. **Short ETF hedge funding: 50% of price** (Reg T initial margin), on top of the short-sale proceeds the ledger already credits. Placeholder in `Config/sleeves.yaml` under `funding`.
4. **Risk limits (moderate placeholders, whole book, all sleeves added up)** in `Config/risk.yaml`: |net delta| ≤ 30% of NAV, |net vega| ≤ 0.5% of NAV per vol point, short-vol vega ≤ 0.4% of NAV per vol point. To be tuned, not fitted to 2008 / 2020 / 2022.

## 14. Build order
1. Agree this doc. **Done 2026-12-07.**
2. **In parallel:**
   - Armaan: `iv_surface` + `ModelChain` + MarketBook reader
   - Jacob: `Common/instruments.py` + the `strategy_id` field + the chain-source hook
3. **In parallel:**
   - Armaan: SimBroker options + valuation + `lifecycle` + `snapshots`
   - Jacob: spot, funding and delta adapters + `build_sleeves`
4. Armaan: engine sleeves-on with **vol only**, then equity, then reserve, then spread.
5. Risk caps → full v2.0 backtest (`tests/run_v2_test.py`) → Jacob's historical validation per sleeve.
