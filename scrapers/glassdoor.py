"""Glassdoor employee reviews: count, ratings, CEO approval, recent trend and
the most common pros and complaints.

Glassdoor blocks most automated visitors. The scraper tries the public pages
politely; if it gets blocked, you can open the pages in your browser, save
them (Ctrl+S / Cmd+S, 'Webpage, HTML only') and upload the files to the app.
Both paths go through the same parser.

The numbers come from the data Glassdoor embeds in each reviews page, which we
search for by key name (ratingOverall, overallRating, ceoRating, ...) so small
layout changes don't break it.
"""
import json
import re
import time
from urllib.parse import quote

import pandas as pd

from .common import get_with_retry, make_session

BASE = "https://www.glassdoor.com"

CATEGORY_KEYS = {
    "cultureAndValuesRating": "Culture & values",
    "diversityAndInclusionRating": "Diversity & inclusion",
    "workLifeBalanceRating": "Work/life balance",
    "seniorManagementRating": "Senior management",
    "compensationAndBenefitsRating": "Compensation & benefits",
    "careerOpportunitiesRating": "Career opportunities",
}

# Theme -> words that signal it in a pro or a con. A review counts once per theme.
THEMES = {
    "Work/life balance": ["work life", "work-life", "worklife", "balance", "hours", "overtime", "burnout", "weekend"],
    "Pay & compensation": ["pay", "salary", "salaries", "compensation", "bonus", "raise", "underpaid", "wage", "equity", "stock", "rsu"],
    "Benefits & perks": ["benefit", "pto", "vacation", "insurance", "401k", "401(k)", "perks", "parental", "health"],
    "Management": ["manager", "management", "boss", "supervisor", "micromanag"],
    "Senior leadership": ["leadership", "executive", "ceo", "c-suite", "upper management", "senior management", "direction", "strategy"],
    "Culture": ["culture", "environment", "atmosphere", "toxic", "values", "inclusive", "diversity"],
    "Coworkers & team": ["coworker", "co-worker", "colleague", "team", "people", "peers"],
    "Career growth": ["growth", "career", "promotion", "promoted", "advance", "learning", "develop", "opportunit"],
    "Remote & flexibility": ["remote", "flexib", "hybrid", "work from home", "wfh", "return to office", "rto"],
    "Job security & layoffs": ["layoff", "laid off", "job security", "restructur", "reorg", "turnover", "churn", "fired"],
    "Workload & pressure": ["workload", "pressure", "stress", "understaffed", "quota", "metrics", "fast paced", "fast-paced"],
    "Communication": ["communication", "transparen", "silo", "information"],
    "Training & onboarding": ["training", "onboarding", "mentor"],
    "Mission & product": ["mission", "product", "impact", "meaningful", "brand", "customers"],
}


class GlassdoorBlocked(Exception):
    pass


# ------------------------------------------------------------------ embedded JSON
def _objects_with_key(text, key, limit=200):
    """Every JSON object in `text` that has `key` (found by walking back from each "key": to a '{')."""
    dec = json.JSONDecoder()
    out, seen = [], set()
    for m in re.finditer(r'"%s"\s*:' % re.escape(key), text):
        start = m.start()
        depth_tries = 0
        pos = start
        while depth_tries < 12:
            pos = text.rfind("{", 0, pos)
            if pos < 0 or start - pos > 60000:
                break
            depth_tries += 1
            try:
                obj, _ = dec.raw_decode(text, pos)
            except ValueError:
                continue
            if isinstance(obj, dict) and key in obj:
                if pos not in seen:
                    seen.add(pos)
                    out.append(obj)
                break
        if len(out) >= limit:
            break
    return out


def _page_text(html):
    """The page HTML plus the decoded Next.js data chunks (which hold escaped JSON)."""
    chunks = []
    for m in re.finditer(r'self\.__next_f\.push\(\[\d+,\s*("(?:[^"\\]|\\.)*")\]\)', html):
        try:
            chunks.append(json.loads(m.group(1)))
        except ValueError:
            pass
    return html + "\n" + "\n".join(chunks)


def parse_page(html):
    """{'reviews': [...], 'ratings': {...}, 'review count', 'pages', 'employer'} from one reviews page."""
    text = _page_text(html)
    reviews = {}
    for o in _objects_with_key(text, "ratingOverall"):
        if not ("pros" in o or "cons" in o):
            continue
        rid = o.get("reviewId") or (o.get("reviewDateTime"), o.get("summary"), o.get("pros"))
        reviews[rid] = {
            "Date": str(o.get("reviewDateTime") or "")[:10],
            "Rating": o.get("ratingOverall"),
            "Title": o.get("summary") or "",
            "Job title": (o.get("jobTitle") or {}).get("text", "") if isinstance(o.get("jobTitle"), dict) else "",
            "Current employee": o.get("isCurrentJob"),
            "Recommends": o.get("ratingRecommendToFriend"),
            "CEO opinion": o.get("ratingCeo"),
            "Pros": o.get("pros") or "",
            "Cons": o.get("cons") or "",
        }
    ratings = {}
    for o in _objects_with_key(text, "overallRating", limit=20):
        if isinstance(o.get("overallRating"), (int, float)) and o.get("overallRating"):
            ratings = o
            break
    count = None
    for k in ("allReviewsCount", "reviewCount", "filteredReviewsCount", "numberOfReviews"):
        m = re.search(r'"%s"\s*:\s*(\d+)' % k, text)
        if m:
            count = int(m.group(1))
            break
    if count is None:
        m = re.search(r"([\d,]+)\s+(?:employee\s+)?reviews", html, re.I)
        count = int(m.group(1).replace(",", "")) if m else None
    pages = re.search(r'"numberOfPages"\s*:\s*(\d+)', text)
    emp = re.search(r'"shortName"\s*:\s*"([^"]+)"', text)
    return {"reviews": list(reviews.values()), "ratings": ratings, "review count": count,
            "pages": int(pages.group(1)) if pages else None, "employer": emp.group(1) if emp else ""}


def _blocked(r):
    t = r.text[:5000].lower()
    return r.status_code in (403, 429) or "cf-chl" in t or "just a moment" in t or "captcha" in t or "px-captcha" in t


# ------------------------------------------------------------------ live scrape
def find_employer(name, s):
    """(employer id, display name) from Glassdoor's search suggestions."""
    for url, params in [
        (f"{BASE}/api-web/employer/find.htm", {"autocomplete": "true", "maxEmployersForAutocomplete": 5, "term": name}),
        (f"{BASE}/searchsuggest/typeahead", {"numSuggestions": 8, "source": "GD_V2", "version": "NEW", "rf": "full",
                                             "fallback": "token", "input": name}),
    ]:
        r = get_with_retry(s, url, params=params, tries=2)
        if _blocked(r):
            raise GlassdoorBlocked(f"Glassdoor blocked the request (HTTP {r.status_code})")
        if not r.ok:
            continue
        try:
            items = r.json()
        except ValueError:
            continue
        for it in items if isinstance(items, list) else []:
            eid = it.get("id") or it.get("employerId")
            label = it.get("label") or it.get("suggestion") or it.get("employerName") or name
            if eid and (it.get("category", "company") in ("company", "") or "employerId" in it):
                return int(eid), label
    return None, None


def employer_from_url(url):
    m = re.search(r"-E(\d+)", url or "")
    return int(m.group(1)) if m else None


def reviews_url(eid, name="Company", page=1):
    slug = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-") or "Company"
    suffix = f"_P{page}" if page > 1 else ""
    return f"{BASE}/Reviews/{quote(slug)}-Reviews-E{eid}{suffix}.htm?sort.sortType=RD&sort.ascending=false"


def scrape(name, url="", pages=5, session=None):
    """Live scrape of up to `pages` pages of most-recent reviews. Raises GlassdoorBlocked."""
    s = session or make_session()
    s.headers.update({"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                      "Referer": BASE + "/"})
    eid = employer_from_url(url)
    label = name
    if not eid:
        eid, label = find_employer(name, s)
        if not eid:
            raise GlassdoorBlocked(f"Couldn't find '{name}' on Glassdoor. Paste its Glassdoor reviews link instead.")
    parsed = []
    for p in range(1, pages + 1):
        r = get_with_retry(s, reviews_url(eid, label, p), tries=2)
        if _blocked(r):
            if not parsed:
                raise GlassdoorBlocked(f"Glassdoor blocked the request (HTTP {r.status_code})")
            break
        if not r.ok:
            break
        res = parse_page(r.text)
        if not res["reviews"] and not res["ratings"]:
            if not parsed:
                raise GlassdoorBlocked("Glassdoor returned a page without review data (probably a sign-in wall)")
            break
        parsed.append(res)
        time.sleep(1.5)
    out = combine(parsed)
    out["url"] = reviews_url(eid, label)
    out["employer"] = out.get("employer") or label
    return out


def combine(parsed):
    """Merge several parsed pages (live or uploaded) into one result."""
    reviews, ratings, count, emp = [], {}, None, ""
    seen = set()
    for res in parsed:
        for rv in res["reviews"]:
            k = (rv["Date"], rv["Title"], rv["Pros"][:80])
            if k not in seen:
                seen.add(k)
                reviews.append(rv)
        ratings = ratings or res["ratings"]
        count = count or res["review count"]
        emp = emp or res["employer"]
    df = pd.DataFrame(reviews, columns=["Date", "Rating", "Title", "Job title", "Current employee", "Recommends",
                                        "CEO opinion", "Pros", "Cons"])
    if len(df):
        df["Rating"] = pd.to_numeric(df["Rating"], errors="coerce")
        df = df.sort_values("Date", ascending=False)
    return {"reviews": df, "ratings": ratings, "review count": count, "pages read": len(parsed), "employer": emp}


def from_uploads(files):
    """files: list of (filename, bytes) saved from Glassdoor reviews pages."""
    parsed = [parse_page(b.decode("utf-8", errors="ignore")) for _, b in files]
    return combine([p for p in parsed if p["reviews"] or p["ratings"]])


# ------------------------------------------------------------------ summaries
def _pct(v):
    """Glassdoor stores approval as 0-1 (sometimes 0-100)."""
    if not isinstance(v, (int, float)):
        return None
    return v / 100 if v > 1 else v


def headline(res):
    """Metric -> value table, with where each number came from."""
    rt, rv = res.get("ratings") or {}, res.get("reviews")
    n = len(rv) if rv is not None else 0
    ceo = rt.get("ceo") if isinstance(rt.get("ceo"), dict) else {}
    rows = [
        ("Total reviews on Glassdoor", res.get("review count"), "Glassdoor page"),
        ("Overall rating (all time, out of 5)", rt.get("overallRating"), "Glassdoor page"),
        (f"Avg rating, last {res.get('pages read', 0)} pages ({n} most recent reviews)",
         round(rv["Rating"].mean(), 2) if n else None,
         f"Calculated from reviews dated {rv['Date'].min()} to {rv['Date'].max()}" if n else "No reviews read"),
        ("CEO", ceo.get("name"), "Glassdoor page"),
        ("CEO approval %", _pct(rt.get("ceoRating")), f"{rt.get('ceoRatingsCount'):,} ratings" if isinstance(rt.get("ceoRatingsCount"), int) else "Glassdoor page"),
        ("Recommend to a friend %", _pct(rt.get("recommendToFriendRating")), "Glassdoor page"),
        ("Business outlook positive %", _pct(rt.get("businessOutlookRating")), "Glassdoor page"),
    ]
    rows += [(label, rt.get(k), "Glassdoor page") for k, label in CATEGORY_KEYS.items()]
    if n:
        rows += [("% of recent reviews 1-2 stars", (rv["Rating"] <= 2).mean(), "Calculated from recent reviews"),
                 ("% of recent reviews 4-5 stars", (rv["Rating"] >= 4).mean(), "Calculated from recent reviews")]
    df = pd.DataFrame(rows, columns=["Metric", "Value", "Source"])
    df["Source"] = [src if v is not None and not (isinstance(v, float) and pd.isna(v)) else "Not available"
                    for v, src in zip(df["Value"], df["Source"])]
    return df


def themes(reviews, column, top=3):
    """Most common themes in the Pros or Cons column, with share of reviews and an example quote."""
    if reviews is None or reviews.empty:
        return pd.DataFrame(columns=["Theme", "Reviews mentioning", "% of reviews", "Example"])
    texts = reviews[column].fillna("").astype(str)
    rows = []
    for theme, words in THEMES.items():
        pat = re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + ")", re.I)
        hits = texts[texts.apply(lambda t: bool(pat.search(t)))]
        if len(hits):
            example = min(hits, key=lambda t: abs(len(t) - 120))
            rows.append((theme, len(hits), len(hits) / len(texts), example[:240]))
    df = pd.DataFrame(rows, columns=["Theme", "Reviews mentioning", "% of reviews", "Example"])
    return df.sort_values("Reviews mentioning", ascending=False).head(top).reset_index(drop=True)


def monthly(reviews):
    if reviews is None or reviews.empty:
        return pd.DataFrame()
    d = reviews.assign(Month=pd.to_datetime(reviews["Date"], errors="coerce").dt.strftime("%Y-%m")).dropna(subset=["Month"])
    g = d.groupby("Month")["Rating"]
    return pd.DataFrame({"Reviews": g.size(), "Avg rating": g.mean().round(2)}).reset_index()


def claude_themes(reviews, company, api_key=""):
    """Top 3 pros and complaints written by Claude from the recent reviews."""
    import anthropic
    from pydantic import BaseModel, Field

    class Theme(BaseModel):
        theme: str = Field(description="A few words")
        detail: str = Field(description="One sentence with specifics from the reviews")
        reviews_mentioning: int

    class Summary(BaseModel):
        pros: list[Theme] = Field(description="Top 3 most common pros")
        complaints: list[Theme] = Field(description="Top 3 most common complaints")

    sample = "\n".join(f"[{r.Rating}*] PRO: {r.Pros[:300]} | CON: {r.Cons[:300]}" for r in reviews.head(100).itertuples())
    client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
    resp = client.beta.messages.parse(
        model="claude-opus-5-5", max_tokens=3000, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        output_config={"effort": "low"},
        messages=[{"role": "user", "content": f"Recent Glassdoor reviews of {company}. Find the 3 most common pros "
                                              f"and the 3 most common complaints, counting how many reviews "
                                              f"mention each.\n\n{sample}"}],
        output_format=Summary,
    )
    out = resp.parsed_output
    to_df = lambda items: pd.DataFrame([(t.theme, t.reviews_mentioning, t.detail) for t in items[:3]],
                                       columns=["Theme", "Reviews mentioning", "Detail"])
    return to_df(out.pros), to_df(out.complaints)


def compare_row(name, res):
    rt, rv = res.get("ratings") or {}, res.get("reviews")
    n = len(rv) if rv is not None else 0
    return {"Company": name, "Reviews": res.get("review count"), "Overall rating": rt.get("overallRating"),
            "Recent avg rating": round(rv["Rating"].mean(), 2) if n else None, "Recent reviews read": n,
            "CEO approval %": _pct(rt.get("ceoRating")), "Recommend %": _pct(rt.get("recommendToFriendRating")),
            "Status": "Scraped"}
