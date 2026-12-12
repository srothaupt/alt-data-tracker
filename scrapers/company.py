"""Turn a ticker into a company name, plus basic stock info from Yahoo Finance."""
import re

import pandas as pd

from .common import get_with_retry, make_session

# The SEC asks automated tools to identify themselves in the User-Agent.
SEC_UA = "AltDataTracker/1.0 (student stock-pitch research tool) admin@example.com"

_SUFFIXES = r"\b(incorporated|inc|corp|corporation|co|company|holdings?|group|plc|ltd|limited|llc|lp|sa|nv|ag|se|the|class [a-z]|/[a-z]{2}/?)\b"


def clean_company_name(name: str) -> str:
    """'MICROSOFT CORP' -> 'Microsoft', 'Mobility Global Inc.' -> 'Mobility Global'."""
    n = re.sub(r"[.,]", " ", name)
    n = re.sub(_SUFFIXES, " ", n, flags=re.I)
    n = re.sub(r"\s+", " ", n).strip(" &-")
    if n.isupper() and len(n) > 4:
        n = n.title()
    return n or name


def sec_lookup(ticker: str):
    """Return {'ticker', 'cik', 'name'} from the SEC's public ticker list, or None."""
    s = make_session(SEC_UA)
    r = get_with_retry(s, "https://www.sec.gov/files/company_tickers.json")
    if not r.ok:
        return None
    for row in r.json().values():
        if row["ticker"].upper() == ticker.upper():
            return {"ticker": row["ticker"], "cik": row["cik_str"], "name": row["title"]}
    return None


def company_profile(ticker: str) -> dict:
    """Company name, sector, website, etc. Works even if one of the sources is down."""
    profile = {"Ticker": ticker.upper()}
    sec = None
    try:
        sec = sec_lookup(ticker)
    except Exception:
        pass
    if sec:
        profile["Legal name (SEC)"] = sec["name"]
        profile["SEC CIK"] = sec["cik"]
    try:
        import yfinance as yf

        info = yf.Ticker(ticker).info or {}
        for label, key in [
            ("Name", "longName"),
            ("Sector", "sector"),
            ("Industry", "industry"),
            ("Website", "website"),
            ("Headquarters", "city"),
            ("Full-time employees", "fullTimeEmployees"),
            ("Market cap", "marketCap"),
            ("Exchange", "exchange"),
        ]:
            if info.get(key) not in (None, ""):
                profile[label] = info[key]
        if info.get("city") and info.get("state"):
            profile["Headquarters"] = f"{info['city']}, {info['state']}"
        if info.get("longBusinessSummary"):
            profile["Business summary"] = info["longBusinessSummary"]
    except Exception:
        pass
    raw_name = profile.get("Name") or profile.get("Legal name (SEC)") or ticker.upper()
    profile["Short name"] = clean_company_name(raw_name)
    return profile


def price_history(ticker: str, years: int = 5) -> pd.DataFrame:
    """Monthly closing price for the last few years (empty table if unavailable)."""
    try:
        import yfinance as yf

        h = yf.Ticker(ticker).history(period=f"{years}y", interval="1mo", auto_adjust=True)
    except Exception:
        return pd.DataFrame()
    if h is None or h.empty:
        return pd.DataFrame()
    out = h[["Close", "Volume"]].copy()
    out.index = pd.to_datetime(out.index).tz_localize(None).to_period("M").astype(str)
    out.index.name = "Month"
    out = out.groupby(level=0).last().reset_index()
    out["Close"] = out["Close"].round(2)
    return out
