"""Channel checks: alternative data about a company's customers, suppliers and
partners, compared with its competitors (like the MBGL file's Autotrader scrape,
which measured how many dealers pay for CARFAX vs. AutoCheck in each metro).

Three parts:
  1. Competitors: Yahoo's "similar tickers" as hints, or Claude's suggestions.
  2. Ideas: a built-in playbook (free), or tailored ideas from Claude (needs an
     Anthropic API key).
  3. Head-to-head checks you can run right now for the company AND each
     competitor, so every number has a comparison.
"""
import re
import time
from datetime import date
from typing import List, Literal, Optional
from urllib.parse import quote_plus
from xml.etree import ElementTree

import pandas as pd
from pydantic import BaseModel, Field

from . import job_postings as jp
from . import search_interest as si
from .common import get_with_retry, make_session
from .extra_sources import CFPB, SourceUnavailable, _norm


# ------------------------------------------------------------ competitors
def similar_tickers(ticker):
    """Yahoo Finance's 'people also watch' list. Handy hints, but not always true competitors."""
    s = make_session()
    r = get_with_retry(s, f"https://query2.finance.yahoo.com/v6/finance/recommendationsbysymbol/{ticker}", tries=2)
    if not r.ok:
        return []
    try:
        recs = r.json()["finance"]["result"][0]["recommendedSymbols"]
    except (KeyError, IndexError, TypeError):
        return []
    return [x["symbol"] for x in recs]


# ------------------------------------------------------------ built-in playbook
# Each idea: (relationship, title, template). {co} = company/brand, {comps} = competitors,
# {cust} = who the customers are (typed by the user, or "its customers").
PLAYBOOK = [
    ("Customers", "Adoption share on a marketplace (MBGL-style)",
     "Find a public marketplace or directory where {cust} list what they sell or use (e.g. car listings, "
     "app/plugin stores, menu sites, real-estate listings). In 10 large metros, sample ~200 listings each and "
     "count how many show {co} vs. {comps}. Report % of sellers and % of listings per metro, like the "
     "Autotrader sheet."),
    ("Customers", "'Powered by' / integration badges",
     "Search customer websites for '{co}' widgets, logos or 'powered by' text vs. {comps} (Google: "
     "site-search for the badge text, or sample a list of customer sites). Count adopters and track monthly."),
    ("Customers", "Job postings that require the product",
     "Count job postings at OTHER companies that mention {co} as a required skill or tool vs. {comps}. "
     "Rising mentions mean more customers rely on it. (Runnable below: 'Customer hiring mentions'.)"),
    ("Customers", "Reviews head-to-head",
     "Compare star ratings and review volume for {co} vs. {comps} on the App Store, G2/Capterra (software), "
     "Trustpilot or Google Maps (locations). (App Store is runnable below.)"),
    ("Customers", "Customer complaints head-to-head",
     "For financial or consumer companies: CFPB complaints per month for {co} vs. {comps}, and what they're "
     "about. (Runnable below.)"),
    ("Suppliers", "Supplier read-through",
     "List {co}'s key suppliers (10-K 'concentration' and 'suppliers' sections, import records on "
     "ImportYeti for physical goods). Track suppliers' job postings, news and earnings commentary for "
     "volume signals before {co} reports."),
    ("Partners", "Partner and integration directories",
     "Count {co}'s listed partners/integrations (its partner page, Salesforce AppExchange, Shopify app store, "
     "AWS Marketplace) vs. {comps}. Scrape monthly to see the ecosystem grow or shrink."),
    ("Competitors", "Share of search",
     "Google Trends for {co} vs. {comps}: whose share of search is rising? (Runnable below.)"),
    ("Competitors", "Share of news voice",
     "Count news articles about {co} vs. {comps} over the last 30 days. (Runnable below.)"),
    ("Competitors", "Hiring momentum",
     "Open job postings at {co} vs. {comps}, by category: who is investing in sales or engineering? "
     "(Runnable below.)"),
    ("Competitors", "Pricing and promotions",
     "Scrape list prices, plan tiers and discounts on {co}'s and competitors' websites weekly. Price cuts "
     "or new tiers often show up before earnings."),
]


def playbook_ideas(company, competitors, customers=""):
    comps = ", ".join(competitors) if competitors else "its main competitors"
    cust = customers or f"{company}'s customers"
    return pd.DataFrame([
        {"Relationship": rel, "Idea": title,
         "How to do it": tpl.format(co=company, comps=comps, cust=cust)}
        for rel, title, tpl in PLAYBOOK
    ])


# ------------------------------------------------------------ Claude-generated ideas
class ChannelCheck(BaseModel):
    title: str = Field(description="Short name for the check")
    relationship: Literal["Customers", "Suppliers", "Partners", "Competitors", "End users"]
    question: str = Field(description="The investment question this answers, in one sentence")
    data_source: str = Field(description="Specific public websites or datasets to scrape, by name")
    method: str = Field(description="How to sample and what to count, concretely (e.g. metros, sample sizes)")
    comparison: str = Field(description="What it compares the company against (named competitors) and the key % metric")
    why_it_matters: str = Field(description="How the result would support or hurt a long or short thesis")
    difficulty: Literal["Easy", "Medium", "Hard"]
    builtin_check: Optional[Literal["search", "news", "hiring", "customer_mentions", "appstore", "cfpb"]] = Field(
        default=None, description="If one of the app's built-in head-to-head checks covers this idea, its key")


class ChannelPlan(BaseModel):
    customers: str = Field(description="Who the company's paying customers are, in a few words")
    competitors: List[str] = Field(description="3-5 main direct competitors (brand names people search for)")
    ideas: List[ChannelCheck]


EXAMPLE = (
    "Example of the kind of idea wanted (from a pitch on Mobility Global, owner of CARFAX): the analyst "
    "scraped Autotrader.com used-car search results (first 200 listings per metro, 25-mile radius) in 10 "
    "U.S. metros, then for each dealer counted whether the listing showed a free AutoCheck report (dealer "
    "pays the competitor), a paid AutoCheck link, or mentioned CARFAX in the headline. The output was a "
    "table by metro: dealers, listings, % of dealers paying for AutoCheck, % of listings mentioning CARFAX. "
    "That measures competitor adoption among the company's customers (car dealers) where nobody else is looking."
)


def ai_ideas(profile: dict, competitors: list, api_key: str = "", n_ideas: int = 8) -> ChannelPlan:
    """Ask Claude for tailored channel-check ideas. Needs an Anthropic API key
    (or `ant auth login` on your own computer)."""
    import anthropic

    client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
    facts = "\n".join(f"{k}: {v}" for k, v in profile.items() if k in (
        "Ticker", "Name", "Short name", "Sector", "Industry", "Business summary", "Website"))
    prompt = (
        f"You are helping a student build a stock pitch with alternative data.\n\nCompany:\n{facts}\n\n"
        f"Brands / competitors the student already listed: {', '.join(competitors) or 'none'}\n\n"
        f"{EXAMPLE}\n\n"
        f"Suggest {n_ideas} specific channel checks for THIS company that look at its customers, suppliers, "
        "partners and end users, and compare it with named competitors. Each must use free public web data "
        "a student can scrape or count (name the exact websites), give a concrete sampling method, and a "
        "metric that compares the company with competitors (usually a % share). Prefer checks no sell-side "
        "analyst would think of. Mark builtin_check only when one of these app features covers it exactly: "
        "search (Google Trends share of search), news (news article counts), hiring (open job postings), "
        "customer_mentions (job postings at other companies naming the product), appstore (App Store "
        "ratings), cfpb (CFPB complaints)."
    )
    response = client.beta.messages.parse(
        model="claude-opus-5-5",
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "medium"},
        messages=[{"role": "user", "content": prompt}],
        output_format=ChannelPlan,
    )
    if response.stop_reason == "refusal" or response.parsed_output is None:
        raise SourceUnavailable("Claude couldn't generate ideas for this company. Try again or use the built-in playbook.")
    return response.parsed_output


# ------------------------------------------------------------ head-to-head checks
# Each takes the list of names (company first) and returns a DataFrame indexed by name.
def h2h_search(names, geo="US"):
    raw = si.google_trends(names[:5], geo=geo, timeframe="today 12-m")  # may raise TrendsBlocked
    m = si.to_monthly(raw)
    last3 = m.tail(3).mean()
    prior = m.iloc[-6:-3].mean() if len(m) >= 6 else pd.Series(dtype=float)
    out = pd.DataFrame({"Search index (last 3 mo)": last3.round(1),
                        "Search index (prior 3 mo)": prior.round(1)})
    out["Share of search"] = out["Search index (last 3 mo)"] / out["Search index (last 3 mo)"].sum()
    out["Search change"] = (out["Search index (last 3 mo)"] / out["Search index (prior 3 mo)"] - 1)
    return out


def h2h_news(names, days=30):
    s = make_session()
    counts = {}
    for n in names:
        q = quote_plus(f'"{n}" when:{days}d')
        r = get_with_retry(s, f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en")
        counts[n] = len(list(ElementTree.fromstring(r.content).iter("item"))) if r.ok else None
        time.sleep(0.5)
    out = pd.DataFrame({f"News articles (last {days} days)": pd.Series(counts, dtype=float)})
    out["Share of news"] = out.iloc[:, 0] / out.iloc[:, 0].sum()
    out.attrs["note"] = "Google News returns at most 100 articles per search, so 100 means '100 or more'."
    return out


def h2h_hiring(names):
    s = make_session()
    rows = {}
    for n in names:
        ats, _ = jp.find_ats_jobs([n], s)
        li = jp.linkedin(n, max_pages=5, session=s)
        allj = jp.dedupe(pd.concat([ats, li], ignore_index=True))
        top = allj["Category"].value_counts()
        rows[n] = {"Open postings found": len(allj),
                   "Career-site postings": len(ats), "LinkedIn postings (sample)": len(li),
                   "Top hiring category": top.index[0] if len(top) else ""}
    return pd.DataFrame(rows).T


def h2h_customer_mentions(names, location="United States", max_pages=5):
    """Job postings at OTHER companies that mention each name (e.g. 'experience with Salesforce').
    A proxy for how many customers use the product day to day."""
    s = make_session()
    from bs4 import BeautifulSoup

    rows = {}
    for n in names:
        total, other_cos = 0, set()
        for page in range(max_pages):
            r = get_with_retry(s, "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search",
                               params={"keywords": f'"{n}"', "location": location, "start": page * 10},
                               tries=3, backoff=3)
            if not r.ok or not r.text.strip():
                break
            cards = BeautifulSoup(r.text, "html.parser").select("li")
            if not cards:
                break
            for c in cards:
                comp = c.select_one(".base-search-card__subtitle")
                cname = comp.get_text(strip=True) if comp else ""
                if _norm(n) in _norm(cname):
                    continue  # the company's own jobs don't count
                total += 1
                other_cos.add(cname)
            time.sleep(0.8)
        rows[n] = {"Postings at other companies mentioning it": total, "Distinct hiring companies": len(other_cos)}
    out = pd.DataFrame(rows).T
    out.attrs["note"] = (f"From the first {max_pages * 10} LinkedIn results per name, so it's a sample. "
                         "Best for products people list as a skill (software, tools, data services).")
    return out


def h2h_appstore(names):
    s = make_session()
    rows = {}
    for n in names:
        r = get_with_retry(s, "https://itunes.apple.com/search",
                           params={"term": n, "entity": "software", "country": "us", "limit": 15})
        best = None
        if r.ok:
            for a in r.json().get("results", []):
                if _norm(n) in _norm(a.get("sellerName", "") + a.get("artistName", "") + a.get("trackName", "")):
                    if best is None or (a.get("userRatingCount") or 0) > (best.get("userRatingCount") or 0):
                        best = a
        rows[n] = {"Top app": best.get("trackName") if best else "(none found)",
                   "Avg rating": best.get("averageUserRating") if best else None,
                   "Ratings count": best.get("userRatingCount") if best else None,
                   "Last updated": (best.get("currentVersionReleaseDate") or "")[:10] if best else ""}
    out = pd.DataFrame(rows).T
    out["Share of ratings"] = pd.to_numeric(out["Ratings count"]) / pd.to_numeric(out["Ratings count"]).sum()
    return out


def h2h_cfpb(names, months=12):
    s = make_session()
    start = (pd.Timestamp(date.today()) - pd.DateOffset(months=months)).date().isoformat()
    rows = {}
    for n in names:
        r = get_with_retry(s, CFPB + "_suggest_company", params={"text": n}, tries=2)
        company = r.json()[0] if r.ok and r.json() else None
        total = None
        if company:
            r = get_with_retry(s, CFPB, params={"company": company, "date_received_min": start, "size": 0}, tries=2)
            if r.ok:
                t = r.json().get("hits", {}).get("total")
                total = t.get("value") if isinstance(t, dict) else t
        rows[n] = {"CFPB company name": company or "(not in database)", f"Complaints (last {months} mo)": total}
    return pd.DataFrame(rows).T


H2H = {
    "search": ("Share of search", "Google Trends interest, last 3 months vs. the 3 before.", h2h_search),
    "news": ("Share of news voice", "News articles in the last 30 days (Google News).", h2h_news),
    "hiring": ("Hiring momentum", "Open roles on career sites plus a LinkedIn sample.", h2h_hiring),
    "customer_mentions": ("Customer hiring mentions",
                          "Job postings at other companies that name the product (a customer-adoption proxy).",
                          h2h_customer_mentions),
    "appstore": ("App Store head-to-head", "Each name's most-rated iPhone app.", h2h_appstore),
    "cfpb": ("CFPB complaints head-to-head", "Consumer complaints in the last 12 months.", h2h_cfpb),
}


def clean_names(text):
    return [x.strip() for x in re.split(r"[,\n]", text or "") if x.strip()]
