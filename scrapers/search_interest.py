"""Search interest: Google Trends (plus Wikipedia page views as a backup signal).

Google has no free official Trends API, so this talks to the same endpoints the
trends.google.com website uses. Google sometimes blocks cloud servers with a
"429 Too Many Requests" error. When that happens the app lets you upload the
CSV you can download by hand from trends.google.com instead.
"""
import io
import json
import re
import time
from datetime import date

import pandas as pd

from .common import get_with_retry, make_session


class TrendsBlocked(Exception):
    """Google refused the request (usually a 429 rate limit)."""


def _strip_json(text: str):
    # Google prefixes its JSON with junk like ")]}'," to stop hijacking.
    return json.loads(text[text.find("{"):])


def google_trends(terms, geo="US", timeframe="today 5-y") -> pd.DataFrame:
    """Return weekly interest (0-100) for up to 5 terms, one column per term."""
    terms = [t.strip() for t in terms if t and t.strip()][:5]
    if not terms:
        return pd.DataFrame()
    s = make_session()
    # Visit the site first so Google gives us a cookie.
    get_with_retry(s, "https://trends.google.com/trends/explore", params={"geo": geo}, tries=1)
    req = {
        "comparisonItem": [{"keyword": t, "geo": geo, "time": timeframe} for t in terms],
        "category": 0,
        "property": "",
    }
    r = get_with_retry(
        s,
        "https://trends.google.com/trends/api/explore",
        params={"hl": "en-US", "tz": "0", "req": json.dumps(req)},
        tries=2,
        backoff=3,
    )
    if r.status_code == 429:
        raise TrendsBlocked("Google Trends returned 429 (too many requests).")
    r.raise_for_status()
    widgets = _strip_json(r.text)["widgets"]
    ts = next(w for w in widgets if w["id"] == "TIMESERIES")
    time.sleep(1)
    r = get_with_retry(
        s,
        "https://trends.google.com/trends/api/widgetdata/multiline",
        params={"hl": "en-US", "tz": "0", "req": json.dumps(ts["request"]), "token": ts["token"]},
        tries=3,
        backoff=3,
    )
    if r.status_code == 429:
        raise TrendsBlocked("Google Trends returned 429 (too many requests).")
    r.raise_for_status()
    rows = _strip_json(r.text)["default"]["timelineData"]
    data = {
        pd.to_datetime(int(p["time"]), unit="s"): p["value"]
        for p in rows
        if not p.get("isPartial")
    }
    df = pd.DataFrame.from_dict(data, orient="index", columns=terms)
    df.index.name = "Date"
    return df.sort_index()


def parse_trends_csv(file_bytes: bytes) -> pd.DataFrame:
    """Read the 'multiTimeline.csv' you download from trends.google.com."""
    text = file_bytes.decode("utf-8-sig", errors="replace")
    lines = text.splitlines()
    start = next(
        (i for i, ln in enumerate(lines) if re.match(r'^"?(Week|Month|Day|Time)"?,', ln)), 0
    )
    df = pd.read_csv(io.StringIO("\n".join(lines[start:])))
    df = df.rename(columns={df.columns[0]: "Date"})
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
    df = df.dropna(subset=["Date"]).set_index("Date")
    # Column names look like "carfax: (United States)" -> "carfax"
    df.columns = [re.sub(r":\s*\(.*\)$", "", str(c)).strip() for c in df.columns]
    df = df.replace("<1", 0.5).apply(pd.to_numeric, errors="coerce")
    return df.sort_index()


def to_monthly(df: pd.DataFrame) -> pd.DataFrame:
    """Average weekly/daily values into calendar months (drops the unfinished month)."""
    if df.empty:
        return df
    m = df.resample("MS").mean().round(1)
    this_month = pd.Timestamp(date.today()).to_period("M").to_timestamp()
    m = m[m.index < this_month]
    m.index = m.index.strftime("%Y-%m")
    m.index.name = "Month"
    return m


def _label(months) -> str:
    a, b = pd.Period(months[0], "M"), pd.Period(months[-1], "M")
    if a.year == b.year:
        return f"{a.strftime('%b')}-{b.strftime('%b %Y')}" if a != b else b.strftime("%b %Y")
    return f"{a.strftime('%b %Y')}-{b.strftime('%b %Y')}"


def period_comparison(monthly: pd.DataFrame) -> pd.DataFrame:
    """Year-over-year comparisons like the MBGL example:
    last 3 months, year-to-date and trailing 12 months vs the same months a year earlier."""
    if monthly.empty:
        return pd.DataFrame()
    months = list(monthly.index)
    last = pd.Period(months[-1], "M")
    windows = {
        "Last 3 months": [str(last - i) for i in range(2, -1, -1)],
        "Year to date": [str(pd.Period(f"{last.year}-{m:02d}", "M")) for m in range(1, last.month + 1)],
        "Last 12 months": [str(last - i) for i in range(11, -1, -1)],
    }
    out = pd.DataFrame(index=monthly.columns)
    out.index.name = "Term"
    for name, cur in windows.items():
        prev = [str(pd.Period(m, "M") - 12) for m in cur]
        if not set(prev).issubset(months):
            continue
        c = monthly.loc[cur].mean()
        p = monthly.loc[prev].mean()
        out[f"{name}: {_label(cur)}"] = c.round(1)
        out[f"{name}: {_label(prev)}"] = p.round(1)
        out[f"{name}: Y/Y change"] = ((c / p) - 1).where(p > 0)
    return out.reset_index()


# ---------------------------------------------------------------- Wikipedia
WIKI_UA = "AltDataTracker/1.0 (student stock-pitch research tool; python-requests)"


def wikipedia_article(query: str):
    """Best-matching English Wikipedia article title for a company/brand name."""
    s = make_session(WIKI_UA)
    r = get_with_retry(
        s,
        "https://en.wikipedia.org/w/api.php",
        params={"action": "query", "list": "search", "srsearch": query, "srlimit": 1, "format": "json"},
    )
    if not r.ok:
        return None
    hits = r.json().get("query", {}).get("search", [])
    return hits[0]["title"] if hits else None


def wikipedia_pageviews(article: str, years: int = 5) -> pd.Series:
    """Monthly page views (humans only) for one Wikipedia article."""
    s = make_session(WIKI_UA)
    end = pd.Timestamp(date.today()).to_period("M").to_timestamp() - pd.Timedelta(days=1)
    start = (end - pd.DateOffset(years=years)).replace(day=1)
    url = (
        "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/"
        f"all-access/user/{article.replace(' ', '_')}/monthly/"
        f"{start:%Y%m%d}00/{end:%Y%m%d}00"
    )
    r = get_with_retry(s, url, tries=2)
    r.raise_for_status()
    items = r.json().get("items", [])
    ser = pd.Series(
        {f"{it['timestamp'][:4]}-{it['timestamp'][4:6]}": it["views"] for it in items},
        name=article,
        dtype="float",
    )
    ser.index.name = "Month"
    return ser
