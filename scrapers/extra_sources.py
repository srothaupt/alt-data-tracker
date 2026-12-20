"""Extra alternative-data sources the app can suggest and run on demand.

Every source here is free and needs no API key. Each one is described by a
`Source` (name, what it collects, why it matters for a pitch, and which
industries it suits) and has a `run(names, profile)` function that returns:

    {
        "tables": {"Table title": DataFrame, ...},   # shown in the app and in Excel
        "chart": ("Chart title", DataFrame),         # optional: index = month, columns = series
        "note": "short caveat shown under the results",
    }

To add your own source: write a run function and add a Source to SOURCES.
"""
import re
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from email.utils import parsedate_to_datetime
from typing import Callable
from urllib.parse import quote_plus
from xml.etree import ElementTree

import pandas as pd

from .common import BROWSER_UA, SourceUnavailable, get_with_retry, make_session
from .company import SEC_UA
from .market_apis import run_crypto, run_fx


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _monthly_counts(dates, label="Count") -> pd.DataFrame:
    s = pd.to_datetime(pd.Series(list(dates)), errors="coerce", utc=True).dropna()
    if s.empty:
        return pd.DataFrame(columns=[label])
    m = s.dt.tz_localize(None).dt.to_period("M").value_counts().sort_index()
    full = pd.period_range(m.index.min(), m.index.max(), freq="M")
    m = m.reindex(full, fill_value=0)
    out = pd.DataFrame({label: m.values}, index=full.astype(str))
    out.index.name = "Month"
    return out


# ---------------------------------------------------------------- 1. News
def run_news(names, profile):
    """Google News RSS: up to ~100 recent headlines per name."""
    s = make_session()
    rows = []
    for n in names[:3]:
        q = quote_plus(f'"{n}" when:1y')
        r = get_with_retry(s, f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en")
        if not r.ok:
            continue
        root = ElementTree.fromstring(r.content)
        for it in root.iter("item"):
            pub = it.findtext("pubDate") or ""
            try:
                when = parsedate_to_datetime(pub).date().isoformat()
            except Exception:
                when = ""
            src = it.find("source")
            rows.append({
                "Date": when,
                "Headline": (it.findtext("title") or "").rsplit(" - ", 1)[0],
                "Outlet": src.text if src is not None else "",
                "Search term": n,
                "URL": it.findtext("link") or "",
            })
        time.sleep(0.5)
    if not rows:
        raise SourceUnavailable("Google News returned no headlines.")
    df = pd.DataFrame(rows).drop_duplicates("Headline").sort_values("Date", ascending=False)
    outlets = df["Outlet"].value_counts().rename_axis("Outlet").reset_index(name="Articles").head(20)
    return {
        "tables": {"Recent headlines": df, "Top outlets": outlets},
        "chart": ("Articles per month", _monthly_counts(df["Date"], "Articles")),
        "note": "Google News shows about the 100 most relevant recent stories per search, so treat "
                "monthly counts as a rough measure of news flow.",
    }


# ---------------------------------------------------------------- 2. App Store
def run_app_store(names, profile):
    """Apple App Store: the company's apps, star ratings, rating counts and recent reviews."""
    s = make_session()
    apps = []
    for n in names[:3]:
        r = get_with_retry(s, "https://itunes.apple.com/search",
                           params={"term": n, "entity": "software", "country": "us", "limit": 25})
        if not r.ok:
            continue
        for a in r.json().get("results", []):
            seller = a.get("sellerName", "") + " " + a.get("artistName", "")
            # keep apps made by the company (seller name matches one of the names)
            if any(_norm(x) and _norm(x) in _norm(seller) for x in names):
                apps.append({
                    "App": a.get("trackName"),
                    "Developer": a.get("sellerName"),
                    "Avg rating": a.get("averageUserRating"),
                    "Ratings count": a.get("userRatingCount"),
                    "Category": a.get("primaryGenreName"),
                    "Current version": a.get("version"),
                    "Last updated": (a.get("currentVersionReleaseDate") or "")[:10],
                    "Price": a.get("formattedPrice"),
                    "App ID": a.get("trackId"),
                    "URL": a.get("trackViewUrl"),
                })
    if not apps:
        raise SourceUnavailable("No App Store apps found published by this company.")
    apps = pd.DataFrame(apps).drop_duplicates("App ID").sort_values("Ratings count", ascending=False)

    # Recent reviews for the most-rated app (Apple's public RSS: up to 500 reviews)
    top = apps.iloc[0]
    reviews = []
    for page in range(1, 11):
        r = get_with_retry(
            s, f"https://itunes.apple.com/us/rss/customerreviews/page={page}/id={top['App ID']}/sortby=mostrecent/json",
            tries=2)
        if not r.ok:
            break
        entries = r.json().get("feed", {}).get("entry", [])
        if isinstance(entries, dict):
            entries = [entries]
        entries = [e for e in entries if "im:rating" in e]
        if not entries:
            break
        for e in entries:
            reviews.append({
                "Date": (e.get("updated", {}).get("label") or "")[:10],
                "Rating": int(e["im:rating"]["label"]),
                "Title": e.get("title", {}).get("label", ""),
                "Review": e.get("content", {}).get("label", "")[:500],
                "App version": e.get("im:version", {}).get("label", ""),
            })
        time.sleep(0.3)
    out = {"tables": {"Apps": apps.drop(columns=["App ID"])},
           "note": f"Reviews are the most recent (up to 500) for '{top['App']}'. Apple doesn't publish "
                   "rating history, so save the Excel over time to track rating counts."}
    if reviews:
        rv = pd.DataFrame(reviews)
        out["tables"][f"Recent reviews: {top['App']}"] = rv
        monthly = rv.assign(Month=pd.to_datetime(rv["Date"]).dt.strftime("%Y-%m")).groupby("Month")
        out["chart"] = ("Average star rating of recent reviews, by month",
                        monthly["Rating"].mean().round(2).to_frame("Avg rating"))
        out["tables"]["Reviews by month"] = pd.DataFrame({
            "Reviews": monthly.size(), "Avg rating": monthly["Rating"].mean().round(2),
            "% 1-2 stars": monthly["Rating"].apply(lambda x: (x <= 2).mean()),
        }).reset_index()
    return out


# ---------------------------------------------------------------- 3. SEC filings
def run_sec(names, profile):
    """SEC EDGAR: every recent filing, with insider (Form 4) and 8-K activity by month."""
    cik = profile.get("SEC CIK")
    if not cik:
        raise SourceUnavailable("No SEC CIK for this ticker (it may not file with the SEC).")
    s = make_session(SEC_UA)
    r = get_with_retry(s, f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json")
    if not r.ok:
        raise SourceUnavailable(f"SEC EDGAR returned HTTP {r.status_code}.")
    rec = r.json().get("filings", {}).get("recent", {})
    df = pd.DataFrame({
        "Filed": rec.get("filingDate", []),
        "Form": rec.get("form", []),
        "Description": rec.get("primaryDocDescription", []),
        "Period": rec.get("reportDate", []),
        "Accession": rec.get("accessionNumber", []),
        "Document": rec.get("primaryDocument", []),
    })
    if df.empty:
        raise SourceUnavailable("No recent SEC filings found.")
    df["URL"] = [
        f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{a.replace('-', '')}/{d}"
        for a, d in zip(df["Accession"], df["Document"])
    ]
    df = df.drop(columns=["Accession", "Document"])
    cutoff = (date.today() - timedelta(days=3 * 365)).isoformat()
    df = df[df["Filed"] >= cutoff]
    forms = df["Form"].value_counts().rename_axis("Form").reset_index(name="Filings")
    month = pd.to_datetime(df["Filed"]).dt.strftime("%Y-%m")
    by_month = pd.crosstab(month, df["Form"].where(df["Form"].isin(["4", "8-K", "144", "SC 13G", "SC 13D"]), "Other"))
    by_month.index.name = "Month"
    chart_cols = [c for c in ["4", "8-K", "144"] if c in by_month.columns]
    return {
        "tables": {"Filings by form (last 3 years)": forms, "Filings by month": by_month.reset_index(),
                   "All filings": df},
        "chart": ("Insider (Form 4), 8-K and Form 144 filings per month",
                  by_month[chart_cols].rename(columns={"4": "Form 4 (insider trades)", "144": "Form 144 (planned insider sales)"}))
        if chart_cols else None,
        "note": "Form 4 = insider bought/sold shares. Form 144 = insider plans to sell. 8-K = material "
                "event. Spikes are worth reading in the filing itself.",
    }


# ---------------------------------------------------------------- 4. Government contracts
def run_usaspending(names, profile):
    """USAspending.gov: federal contracts awarded to the company."""
    s = make_session()
    start = f"{date.today().year - 5}-10-01"
    filters = {
        "recipient_search_text": names[:3],
        "award_type_codes": ["A", "B", "C", "D"],
        "time_period": [{"start_date": start, "end_date": date.today().isoformat()}],
    }
    r = s.post("https://api.usaspending.gov/api/v2/search/spending_over_time/",
               json={"group": "quarter", "filters": filters}, timeout=60)
    if not r.ok:
        raise SourceUnavailable(f"USAspending returned HTTP {r.status_code}.")
    q = pd.DataFrame([
        {"Fiscal quarter": f"FY{x['time_period']['fiscal_year']} Q{x['time_period']['quarter']}",
         "Obligated ($)": x.get("aggregated_amount") or 0}
        for x in r.json().get("results", [])
    ])
    r = s.post("https://api.usaspending.gov/api/v2/search/spending_by_award/", json={
        "filters": filters,
        "fields": ["Award ID", "Recipient Name", "Award Amount", "Awarding Agency", "Awarding Sub Agency",
                   "Start Date", "End Date", "Description"],
        "limit": 100, "page": 1, "sort": "Award Amount", "order": "desc",
    }, timeout=60)
    awards = pd.DataFrame(r.json().get("results", [])) if r.ok else pd.DataFrame()
    if (q.empty or q["Obligated ($)"].sum() == 0) and awards.empty:
        raise SourceUnavailable("No federal contracts found for this name.")
    out = {"tables": {"Contract dollars by fiscal quarter": q},
           "chart": ("Federal contract dollars obligated per fiscal quarter ($)", q.set_index("Fiscal quarter")),
           "note": "Matches by recipient name, so check the 'Recipient Name' column for look-alike companies. "
                   "Government fiscal years start in October."}
    if not awards.empty:
        awards = awards.drop(columns=[c for c in ["internal_id", "generated_internal_id", "awarding_agency_id",
                                                  "agency_slug"] if c in awards.columns])
        out["tables"]["Largest awards (last 5 years)"] = awards
        if "Awarding Agency" in awards:
            out["tables"]["By agency (top 100 awards)"] = (
                awards.groupby("Awarding Agency")["Award Amount"].sum().sort_values(ascending=False)
                .rename("Award $").reset_index())
    return out


# ---------------------------------------------------------------- 5. Lobbying
def run_lobbying(names, profile):
    """U.S. Senate Lobbying Disclosure: what the company spends on lobbying, and on what issues."""
    s = make_session()
    rows, issues = [], []
    for n in names[:2]:
        url = "https://lda.senate.gov/api/v1/filings/"
        params = {"client_name": n, "filing_year__gte": date.today().year - 4, "page_size": 100}
        for _ in range(10):  # up to 10 pages
            r = get_with_retry(s, url, params=params, tries=2, backoff=5)
            if not r.ok:
                break
            d = r.json()
            for f in d.get("results", []):
                amount = f.get("expenses") or f.get("income")
                rows.append({
                    "Year": f.get("filing_year"),
                    "Period": f.get("filing_period_display") or f.get("filing_period"),
                    "Client": (f.get("client") or {}).get("name"),
                    "Lobbying firm": (f.get("registrant") or {}).get("name"),
                    "Amount ($)": float(amount) if amount else 0.0,
                    "Filing type": f.get("filing_type_display") or f.get("filing_type"),
                    "URL": f.get("filing_document_url"),
                })
                for a in f.get("lobbying_activities") or []:
                    issues.append({"Year": f.get("filing_year"),
                                   "Issue": a.get("general_issue_code_display") or a.get("general_issue_code")})
            url, params = d.get("next"), None
            if not url:
                break
            time.sleep(1)
    if not rows:
        raise SourceUnavailable("No lobbying filings found for this name.")
    df = pd.DataFrame(rows).drop_duplicates()
    df = df[df["Client"].map(lambda c: any(_norm(n) in _norm(c) for n in names))]
    by_year = df.groupby("Year")["Amount ($)"].sum().reset_index()
    out = {"tables": {"Lobbying spend by year": by_year, "Filings": df},
           "chart": ("Reported lobbying spend per year ($)", by_year.set_index("Year").astype(float)),
           "note": "Amounts are what each quarterly report discloses (rounded by the filer). Rising "
                   "spend often signals regulatory risk or a policy push."}
    if issues:
        out["tables"]["Issues lobbied on"] = (pd.DataFrame(issues)["Issue"].value_counts()
                                              .rename_axis("Issue").reset_index(name="Mentions"))
    return out


# ---------------------------------------------------------------- 6. CFPB complaints
CFPB = "https://www.consumerfinance.gov/data-research/consumer-complaints/search/api/v1/"


def run_cfpb(names, profile):
    """CFPB consumer complaints (banks, lenders, card issuers, fintechs, credit bureaus)."""
    s = make_session()
    company = None
    for n in names[:3]:
        r = get_with_retry(s, CFPB + "_suggest_company", params={"text": n}, tries=2)
        if r.ok and r.json():
            company = r.json()[0]
            break
    if not company:
        raise SourceUnavailable("This company doesn't appear in the CFPB complaint database.")
    start = (date.today().replace(day=1) - pd.DateOffset(months=36)).date()
    r = get_with_retry(s, CFPB, params={
        "company": company, "date_received_min": start.isoformat(), "size": 1000,
        "sort": "created_date_desc", "no_aggs": "true", "format": "json"}, tries=2)
    if not r.ok:
        raise SourceUnavailable(f"CFPB returned HTTP {r.status_code}.")
    data = r.json()
    hits = data if isinstance(data, list) else data.get("hits", {}).get("hits", [])
    rows = [h.get("_source", h) for h in hits]
    if not rows:
        raise SourceUnavailable(f"No complaints about {company} in the last 3 years.")
    df = pd.DataFrame(rows)
    keep = [c for c in ["date_received", "product", "sub_product", "issue", "state", "company_response",
                        "timely", "complaint_id"] if c in df.columns]
    df = df[keep].rename(columns=lambda c: c.replace("_", " ").capitalize())
    df["Date received"] = df["Date received"].str[:10]
    # Monthly totals: one quick count per month (size=0 just returns the total)
    months = pd.period_range(pd.Period(start, "M"), pd.Period(date.today(), "M") - 1, freq="M")
    counts = []
    for m in months:
        r = get_with_retry(s, CFPB, params={
            "company": company, "date_received_min": m.start_time.date().isoformat(),
            "date_received_max": (m.end_time.date() + timedelta(days=1)).isoformat(), "size": 0}, tries=2)
        total = None
        if r.ok:
            t = r.json().get("hits", {}).get("total")
            total = t.get("value") if isinstance(t, dict) else t
        counts.append({"Month": str(m), "Complaints": total})
    monthly = pd.DataFrame(counts).set_index("Month")
    return {
        "tables": {"Complaints per month": monthly.reset_index(),
                   "By product (latest 1,000)": df["Product"].value_counts().rename_axis("Product").reset_index(name="Complaints"),
                   "By issue (latest 1,000)": df["Issue"].value_counts().rename_axis("Issue").reset_index(name="Complaints").head(25),
                   "Latest complaints": df},
        "chart": (f"CFPB complaints per month: {company}", monthly.astype(float)),
        "note": f"Matched CFPB company name: {company}. Complaints aren't verified, but rising counts "
                "vs. peers can flag service or compliance problems.",
    }


# ---------------------------------------------------------------- 7. FDA
def run_fda(names, profile):
    """openFDA: product recalls and adverse-event reports for drugs and devices."""
    s = make_session()
    recalls, events = [], {}
    for n in names[:2]:
        term = quote_plus(f'"{n}"')
        for kind in ("drug", "device", "food"):
            r = get_with_retry(s, f"https://api.fda.gov/{kind}/enforcement.json?search=recalling_firm:{term}&limit=100", tries=2)
            if r.ok:
                for x in r.json().get("results", []):
                    recalls.append({
                        "Started": pd.to_datetime(x.get("recall_initiation_date"), format="%Y%m%d", errors="coerce"),
                        "Type": kind.title(), "Class": x.get("classification"), "Status": x.get("status"),
                        "Firm": x.get("recalling_firm"),
                        "Product": (x.get("product_description") or "")[:200],
                        "Reason": (x.get("reason_for_recall") or "")[:300],
                    })
        for kind, fieldname in (("drug", "patient.drug.openfda.manufacturer_name"),
                                ("device", "device.manufacturer_d_name")):
            r = get_with_retry(s, f"https://api.fda.gov/{kind}/event.json?search={fieldname}:{term}&count=receivedate"
                               if kind == "drug" else
                               f"https://api.fda.gov/{kind}/event.json?search={fieldname}:{term}&count=date_received",
                               tries=2)
            if r.ok:
                ser = pd.Series({pd.to_datetime(x["time"], format="%Y%m%d"): x["count"] for x in r.json().get("results", [])})
                if len(ser):
                    m = ser.resample("MS").sum()
                    m = m[m.index >= pd.Timestamp(date.today()) - pd.DateOffset(years=5)]
                    m.index = m.index.strftime("%Y-%m")
                    label = f"{kind.title()} adverse events"
                    events[label] = events[label].add(m, fill_value=0) if label in events else m
    if not recalls and not events:
        raise SourceUnavailable("No FDA recalls or adverse-event reports found for this name.")
    out = {"tables": {}, "note": "Adverse-event reports aren't proof a product caused harm, and counts "
                                 "lag by a few months. Class I recalls are the most serious."}
    if events:
        ev = pd.DataFrame(events).fillna(0)
        ev.index.name = "Month"
        out["tables"]["Adverse-event reports per month"] = ev.reset_index()
        out["chart"] = ("FDA adverse-event reports per month", ev)
    if recalls:
        rc = pd.DataFrame(recalls).drop_duplicates().sort_values("Started", ascending=False)
        rc["Started"] = rc["Started"].dt.strftime("%Y-%m-%d")
        out["tables"]["Recalls"] = rc
        out["tables"]["Recalls by year and class"] = pd.crosstab(rc["Started"].str[:4], rc["Class"]).reset_index().rename(columns={"Started": "Year"})
    return out


# ---------------------------------------------------------------- 8. Reddit
def run_reddit(names, profile):
    """Reddit: recent posts mentioning the company, which communities talk about it."""
    s = make_session(BROWSER_UA)
    rows = []
    for n in names[:3]:
        after = None
        for _ in range(3):  # up to 300 posts per name
            r = get_with_retry(s, "https://www.reddit.com/search.json", tries=2, params={
                "q": f'"{n}"', "sort": "new", "t": "year", "limit": 100, "after": after})
            if not r.ok:
                if not rows:
                    raise SourceUnavailable(f"Reddit refused the request (HTTP {r.status_code}). It often blocks "
                                            "cloud servers; it usually works when you run the app on your laptop.")
                break
            d = r.json().get("data", {})
            for p in d.get("children", []):
                p = p["data"]
                rows.append({
                    "Date": pd.to_datetime(p["created_utc"], unit="s").strftime("%Y-%m-%d"),
                    "Subreddit": p.get("subreddit_name_prefixed"),
                    "Title": p.get("title"), "Upvotes": p.get("score"), "Comments": p.get("num_comments"),
                    "URL": "https://www.reddit.com" + p.get("permalink", ""),
                })
            after = d.get("after")
            if not after:
                break
            time.sleep(1)
    if not rows:
        raise SourceUnavailable("No Reddit posts found.")
    df = pd.DataFrame(rows).drop_duplicates("URL").sort_values("Date", ascending=False)
    subs = df.groupby("Subreddit").agg(Posts=("URL", "size"), Comments=("Comments", "sum")).sort_values(
        "Posts", ascending=False).reset_index().head(25)
    return {"tables": {"Top communities": subs, "Posts": df},
            "chart": ("Reddit posts per month", _monthly_counts(df["Date"], "Posts")),
            "note": "Reddit search returns up to a few hundred of the newest posts, so very popular names "
                    "only cover the last few weeks."}


# ---------------------------------------------------------------- 9. Hacker News
def run_hackernews(names, profile):
    """Hacker News (tech community): stories and comments mentioning the company."""
    s = make_session()
    since = int(pd.Timestamp(date.today() - timedelta(days=730)).timestamp())
    stories = []
    for n in names[:2]:
        r = get_with_retry(s, "https://hn.algolia.com/api/v1/search_by_date", params={
            "query": f'"{n}"', "tags": "story", "numericFilters": f"created_at_i>{since}", "hitsPerPage": 200})
        if not r.ok:
            continue
        for h in r.json().get("hits", []):
            stories.append({"Date": h.get("created_at", "")[:10], "Title": h.get("title"),
                            "Points": h.get("points"), "Comments": h.get("num_comments"),
                            "URL": f"https://news.ycombinator.com/item?id={h.get('objectID')}"})
    if not stories:
        raise SourceUnavailable("No Hacker News stories found.")
    df = pd.DataFrame(stories).drop_duplicates("URL").sort_values("Date", ascending=False)
    return {"tables": {"Stories": df},
            "chart": ("Hacker News stories per month", _monthly_counts(df["Date"], "Stories")),
            "note": "Useful for developer tools, cloud and AI companies: developer buzz often leads adoption."}


# ---------------------------------------------------------------- registry
@dataclass
class Source:
    key: str
    name: str
    what: str
    why: str
    run: Callable
    # sector/industry words that make this source especially relevant
    strong_for: list = field(default_factory=list)
    always_useful: bool = False
    # words in the business description that make this source a strong fit on their own
    strong_in_summary: list = field(default_factory=list)


SOURCES = [
    Source("news", "News headlines", "Headlines from the past year (Google News) and which outlets cover the company.",
           "Shows the story the market is hearing and how much press the company gets.", run_news,
           always_useful=True),
    Source("sec", "SEC filings & insider activity", "Every filing in the last 3 years, with insider trades (Form 4/144) and 8-Ks by month.",
           "Insider selling clusters and unusual 8-K activity are classic pitch evidence.", run_sec,
           always_useful=True),
    Source("appstore", "App Store ratings & reviews", "The company's iPhone apps, star ratings, rating counts and the latest 500 reviews.",
           "Ratings and review complaints are a direct read on customer experience.", run_app_store,
           strong_for=["technology", "communication", "consumer", "financial", "software", "internet", "entertainment",
                       "travel", "restaurants", "retail", "insurance", "banks", "credit services", "auto"]),
    Source("reddit", "Reddit mentions", "Recent Reddit posts mentioning the company and the communities discussing it.",
           "Unfiltered customer and investor chatter, often ahead of the news.", run_reddit,
           strong_for=["consumer", "communication", "technology", "retail", "gaming", "entertainment", "auto",
                       "restaurants", "apparel", "travel"]),
    Source("cfpb", "CFPB consumer complaints", "Complaints filed with the Consumer Financial Protection Bureau, by month, product and issue.",
           "Rising complaints can flag compliance risk or deteriorating service at financial companies.", run_cfpb,
           strong_for=["financial", "bank", "credit", "mortgage", "insurance", "capital markets", "consumer lending",
                       "auto", "information services", "data"]),
    Source("fda", "FDA recalls & adverse events", "Drug, device and food recalls plus adverse-event report counts (openFDA).",
           "Safety signals and recalls can hit revenue and trigger regulatory action.", run_fda,
           strong_for=["healthcare", "pharma", "drug", "biotech", "medical", "diagnostics", "food", "beverage",
                       "packaged foods", "household"]),
    Source("contracts", "Federal contracts", "Contract dollars the U.S. government awarded the company, by quarter and agency.",
           "Shows government revenue momentum, key agencies and backlog for contractors.", run_usaspending,
           strong_for=["aerospace", "defense", "information technology services", "engineering",
                       "construction", "consulting", "security", "government"]),
    Source("lobbying", "Lobbying spend", "Lobbying dollars reported to the U.S. Senate and the policy issues involved.",
           "Spending jumps point to regulatory threats or opportunities the company cares about.", run_lobbying,
           strong_for=["healthcare", "drug", "financial", "bank", "energy", "oil", "utilities", "telecom",
                       "tobacco", "aerospace", "defense", "insurance"]),
    Source("hackernews", "Hacker News buzz", "Tech-community stories mentioning the company over the past 2 years.",
           "Developer interest is a leading indicator for software, cloud and AI products.", run_hackernews,
           strong_for=["software", "technology", "semiconductor", "internet", "communication"]),
    Source("crypto", "Crypto prices & activity", "Bitcoin and Ether prices (Coinbase), crypto Fear & Greed sentiment, Bitcoin hashrate "
           "and DeFi value locked by month, plus the stock's correlation and beta to Bitcoin.",
           "For crypto-exposed stocks (exchanges, brokers, miners, bitcoin treasuries) crypto prices and activity "
           "drive revenue, so show how tightly the stock tracks them.", run_crypto,
           strong_in_summary=["bitcoin", "crypto", "cryptocurrency", "cryptocurrencies", "blockchain",
                              "digital asset", "digital assets", "stablecoin", "ethereum"]),
    Source("fx", "Currency moves (FX)", "Monthly dollar value of the euro, pound, yen, yuan, peso and 6 other currencies "
           "(European Central Bank), with 1- and 3-year changes.",
           "A stronger dollar shrinks reported overseas sales; quantify the FX headwind or tailwind for the pitch.",
           run_fx,
           strong_for=["travel", "lodging", "airlines", "luxury", "apparel", "semiconductor", "auto parts",
                       "farm", "chemicals", "beverages", "household", "medical devices"],
           strong_in_summary=["international", "europe", "european", "worldwide", "countries",
                              "internationally", "foreign"]),
]
SOURCE_BY_KEY = {s.key: s for s in SOURCES}


def _has(word, text):
    """Whole-word(ish) match, so 'car' doesn't match 'healthcare'."""
    return word == "" or re.search(r"\b" + re.escape(word), text) is not None


def suggest(profile: dict):
    """Rank sources for this company. Returns DataFrame: key, Source, Fit, What it collects, Why it matters."""
    text = " ".join(str(profile.get(k, "")) for k in ("Sector", "Industry", "Business summary")).lower()
    head = " ".join(str(profile.get(k, "")) for k in ("Sector", "Industry")).lower()
    rows = []
    for src in SOURCES:
        hits = [w for w in src.strong_for if _has(w, head)]
        body_hits = [w for w in src.strong_for if _has(w, text)]
        summary_hits = [w for w in src.strong_in_summary if _has(w, text)]
        if src.always_useful:
            fit, reason = "High", "Useful for every company."
        elif summary_hits:
            fit, reason = "High", f"Its business description mentions '{summary_hits[0]}'."
        elif hits:
            fit, reason = "High", f"Fits its industry ({profile.get('Industry') or profile.get('Sector')})."
        elif body_hits:
            fit, reason = "Medium", f"Its business description mentions '{body_hits[0]}'."
        else:
            fit, reason = "Low", "Less typical for this industry, but cheap to try."
        rows.append({"key": src.key, "Source": src.name, "Fit": fit, "Why suggested": reason,
                     "What it collects": src.what, "Why it matters": src.why})
    order = {"High": 0, "Medium": 1, "Low": 2}
    return pd.DataFrame(rows).sort_values("Fit", key=lambda c: c.map(order), kind="stable").reset_index(drop=True)


# Ideas that need a custom scraper for one specific website (shown as inspiration).
CUSTOM_IDEAS = [
    (["auto", "vehicle", "car"], "Marketplace listings (like the Autotrader scrape in the MBGL file): count listings, prices and dealer adoption by metro."),
    (["auto", "vehicle"], "NHTSA complaints and recalls for the company's top models (api.nhtsa.gov)."),
    (["retail", "restaurant", "apparel", "grocery", "store", "discount"], "Store counts from the company's store locator, tracked monthly to see openings and closures."),
    (["retail", "apparel", "consumer", "e-commerce", "internet"], "Product prices and discount depth on the company's website, scraped weekly."),
    (["travel", "lodging", "hotel", "airline", "leisure"], "Hotel or flight prices and availability for set dates, compared with competitors."),
    (["software", "technology", "internet"], "Customer logos and case-study counts on the company's website, and G2/Capterra review counts."),
    (["software", "technology", "semiconductor"], "GitHub stars, forks and contributors for the company's open-source projects."),
    (["real estate", "reit"], "Rental listings and asking rents for the company's properties on listing sites."),
    (["energy", "oil", "gas", "utilities"], "Rig counts, permits and production data from state regulators (e.g. Texas RRC)."),
    (["healthcare", "pharma", "biotech", "drug"], "Clinical trials started and completed (ClinicalTrials.gov) and prescription trends."),
    ([""], "Employee reviews and CEO approval (Glassdoor/Indeed) to gauge morale. These sites block bots, so collect them by hand."),
    ([""], "Web traffic estimates (Similarweb free tier) for the company's site vs. competitors."),
]


def custom_ideas(profile: dict):
    text = " ".join(str(profile.get(k, "")) for k in ("Sector", "Industry", "Business summary")).lower()
    return [idea for words, idea in CUSTOM_IDEAS if any(_has(w, text) for w in words)]
