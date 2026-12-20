"""Free market-data APIs (from the github.com/nekt0/free-trading-apis catalog).

That catalog is mostly crypto exchanges. The parts that matter for a stock pitch are:

* Crypto exposure: Bitcoin / Ether prices (Coinbase), Bitcoin network hashrate
  (mempool.space), crypto Fear & Greed sentiment (alternative.me) and DeFi total
  value locked (DefiLlama). Useful for Coinbase, Robinhood, MicroStrategy, bitcoin
  miners, payment companies and anything else that moves with crypto.
* Currency exposure: monthly exchange rates from the European Central Bank. Useful
  for any company with meaningful revenue outside the U.S.

None of these need an API key. Each run function follows the contract in
extra_sources.py and returns {"tables", "chart", "note"}.
"""
import io
import time
from datetime import datetime, timedelta, timezone

import pandas as pd

from .common import SourceUnavailable, get_with_retry, make_session
from . import company

YEARS = 5


def _months_back(years=YEARS):
    return (pd.Timestamp.today().normalize() - pd.DateOffset(years=years)).to_period("M")


def _stock_monthly(profile) -> pd.Series:
    """Month -> closing price for the pitched stock (empty if Yahoo has nothing)."""
    ticker = profile.get("Ticker")
    if not ticker:
        return pd.Series(dtype=float)
    ph = company.price_history(ticker, years=YEARS)
    if ph.empty:
        return pd.Series(dtype=float)
    return ph.set_index("Month")["Close"].astype(float)


# ---------------------------------------------------------------- crypto
def _coinbase_daily(s, product, years=YEARS) -> pd.Series:
    """Daily closes from Coinbase Exchange (300 candles per request, so page backwards)."""
    end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    stop = end - timedelta(days=365 * years + 31)
    closes = {}
    while end > stop:
        start = max(stop, end - timedelta(days=299))
        r = get_with_retry(s, f"https://api.exchange.coinbase.com/products/{product}/candles", params={
            "granularity": 86400, "start": start.isoformat(), "end": end.isoformat()}, tries=2)
        if not r.ok:
            break
        rows = r.json()
        if not isinstance(rows, list) or not rows:
            break
        for t, _low, _high, _open, close, *_ in rows:  # [time, low, high, open, close, volume]
            closes[pd.Timestamp(t, unit="s")] = float(close)
        end = start
        time.sleep(0.25)
    return pd.Series(closes).sort_index()


def _to_monthly_last(daily: pd.Series) -> pd.Series:
    if daily.empty:
        return daily
    m = daily.groupby(daily.index.to_period("M")).last()
    m.index = m.index.astype(str)
    return m


def _fear_greed(s) -> pd.DataFrame:
    r = get_with_retry(s, "https://api.alternative.me/fng/", params={"limit": 0, "format": "json"}, tries=2)
    if not r.ok:
        return pd.DataFrame()
    d = pd.DataFrame(r.json().get("data", []))
    if d.empty:
        return d
    d["Date"] = pd.to_datetime(d["timestamp"].astype(int), unit="s")
    d["value"] = d["value"].astype(float)
    return d[["Date", "value", "value_classification"]]


def _hashrate(s) -> pd.Series:
    r = get_with_retry(s, f"https://mempool.space/api/v1/mining/hashrate/{min(YEARS, 3)}y", tries=2)
    if not r.ok:
        return pd.Series(dtype=float)
    pts = r.json().get("hashrates", [])
    ser = pd.Series({pd.Timestamp(p["timestamp"], unit="s"): p["avgHashrate"] / 1e18 for p in pts})
    if ser.empty:
        return ser
    m = ser.sort_index().groupby(ser.sort_index().index.to_period("M")).mean()
    m.index = m.index.astype(str)
    return m.round(1)


def _defi_tvl(s) -> pd.Series:
    r = get_with_retry(s, "https://api.llama.fi/v2/historicalChainTvl", tries=2)
    if not r.ok:
        return pd.Series(dtype=float)
    ser = pd.Series({pd.Timestamp(int(p["date"]), unit="s"): p["tvl"] / 1e9 for p in r.json()})
    return _to_monthly_last(ser.sort_index()).round(1)


def _return_stats(stock: pd.Series, other: pd.Series, label: str) -> list:
    df = pd.concat({"stock": stock, "other": other}, axis=1).dropna().pct_change().dropna()
    rows = []
    for months in (12, 36, 60):
        d = df.tail(months)
        if len(d) < 6:
            continue
        var = d["other"].var()
        rows.append({
            "Compared with": label,
            "Window": f"Last {len(d)} months",
            "Correlation of monthly returns": round(d["stock"].corr(d["other"]), 2),
            "Beta (stock move per 1% move)": round(d["stock"].cov(d["other"]) / var, 2) if var else None,
        })
    return rows


def run_crypto(names, profile):
    """Crypto prices, sentiment, Bitcoin hashrate and DeFi activity, vs. the stock."""
    s = make_session()
    since = str(_months_back())
    btc = _to_monthly_last(_coinbase_daily(s, "BTC-USD"))
    eth = _to_monthly_last(_coinbase_daily(s, "ETH-USD"))
    fng = _fear_greed(s)
    hashrate = _hashrate(s)
    tvl = _defi_tvl(s)
    if btc.empty and fng.empty and hashrate.empty and tvl.empty:
        raise SourceUnavailable("Coinbase, alternative.me, mempool.space and DefiLlama all failed to respond.")

    cols = {"BTC price ($)": btc.round(0), "ETH price ($)": eth.round(0)}
    if not fng.empty:
        f = fng.set_index("Date")["value"]
        f = f.groupby(f.index.to_period("M")).mean().round(0)
        f.index = f.index.astype(str)
        cols["Crypto Fear & Greed (avg, 0-100)"] = f
    if not hashrate.empty:
        cols["Bitcoin hashrate (EH/s, avg)"] = hashrate
    if not tvl.empty:
        cols["DeFi total value locked ($bn)"] = tvl
    stock = _stock_monthly(profile)
    ticker = profile.get("Ticker", "Stock")
    if not stock.empty:
        cols[f"{ticker} price ($)"] = stock.round(2)
    monthly = pd.DataFrame(cols)
    monthly = monthly[monthly.index >= since]
    monthly.index.name = "Month"

    out = {"tables": {"Crypto data by month": monthly.reset_index()},
           "note": "Prices are Coinbase month-end closes. Fear & Greed is alternative.me's daily crypto "
                   "sentiment score (0 = extreme fear, 100 = extreme greed), averaged per month. Hashrate is the "
                   "computing power securing Bitcoin, a demand driver for miners and mining-rig makers. "
                   "Correlation and beta use monthly returns."}

    stats = []
    if not stock.empty:
        stats += _return_stats(stock, btc, "Bitcoin") if not btc.empty else []
        stats += _return_stats(stock, eth, "Ether") if not eth.empty else []
    if stats:
        out["tables"]["How the stock moves with crypto"] = pd.DataFrame(stats)

    # Chart: stock vs. BTC and ETH, each rebased to 100 at the first month they share
    chart_cols = [c for c in ["BTC price ($)", "ETH price ($)", f"{ticker} price ($)"] if c in monthly]
    base = monthly[chart_cols].dropna()
    if not base.empty:
        rebased = (monthly[chart_cols] / base.iloc[0] * 100).round(1)
        rebased.columns = [c.replace(" price ($)", "") for c in chart_cols]
        out["chart"] = (f"{ticker} vs. Bitcoin and Ether (rebased to 100 in {base.index[0]})", rebased.dropna(how="all"))

    if not fng.empty:
        latest = fng.sort_values("Date", ascending=False).head(30).copy()
        latest["Date"] = latest["Date"].dt.strftime("%Y-%m-%d")
        out["tables"]["Fear & Greed, last 30 days"] = latest.rename(
            columns={"value": "Score", "value_classification": "Reading"})
    return out


# ---------------------------------------------------------------- currencies
FX_CURRENCIES = {
    "EUR": "Euro", "GBP": "British pound", "JPY": "Japanese yen", "CNY": "Chinese yuan",
    "CAD": "Canadian dollar", "MXN": "Mexican peso", "CHF": "Swiss franc", "AUD": "Australian dollar",
    "INR": "Indian rupee", "BRL": "Brazilian real", "KRW": "South Korean won",
}


def run_fx(names, profile):
    """ECB monthly exchange rates, turned into 'U.S. dollars per unit of each currency'."""
    s = make_session()
    others = [c for c in FX_CURRENCIES if c != "EUR"]
    key = "M." + "+".join(["USD"] + others) + ".EUR.SP00.A"
    r = get_with_retry(s, f"https://data-api.ecb.europa.eu/service/data/EXR/{key}", params={
        "startPeriod": str(_months_back() - 12), "format": "csvdata"}, tries=2, timeout=40)
    if not r.ok or not r.text.strip():
        raise SourceUnavailable(f"The European Central Bank returned HTTP {r.status_code}.")
    raw = pd.read_csv(io.StringIO(r.text))
    per_eur = raw.pivot_table(index="TIME_PERIOD", columns="CURRENCY", values="OBS_VALUE")  # units per 1 EUR
    if "USD" not in per_eur:
        raise SourceUnavailable("The ECB response had no U.S. dollar rate.")
    usd_per = pd.DataFrame({"EUR": per_eur["USD"]})
    for c in others:
        if c in per_eur:
            usd_per[c] = per_eur["USD"] / per_eur[c]
    usd_per = usd_per.sort_index()
    usd_per.index.name = "Month"

    yoy = usd_per.pct_change(12)
    latest = usd_per.index[-1]
    summary = pd.DataFrame({
        "Currency": [f"{FX_CURRENCIES[c]} ({c})" for c in usd_per.columns],
        f"USD per unit, {latest}": usd_per.iloc[-1].round(6).values,
        "Change vs. 1 year earlier": yoy.iloc[-1].round(4).values,
        "Change vs. 3 years earlier": (usd_per.iloc[-1] / usd_per.shift(36).iloc[-1] - 1).round(4).values,
    })
    shown = usd_per[usd_per.index >= str(_months_back())]
    rebased = (shown / shown.iloc[0] * 100).round(1)
    main = [c for c in ["EUR", "GBP", "JPY", "CNY", "CAD", "MXN"] if c in rebased]
    table = shown.round(6).rename(columns=lambda c: f"{c} (USD per unit)")
    return {
        "tables": {"Currency moves vs. the dollar": summary, "USD per unit, by month": table.reset_index()},
        "chart": (f"Value of each currency in dollars (rebased to 100 in {shown.index[0]})", rebased[main]),
        "note": "Monthly averages of the European Central Bank's daily reference rates, converted to dollars "
                "per unit. A falling line means the dollar got stronger, which shrinks the dollar value of "
                "sales made in that currency (a headwind for U.S. companies with overseas revenue). "
                "Check the 10-K's revenue-by-geography table to see which currencies matter.",
    }
