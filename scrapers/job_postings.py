"""Job postings: pulled from company career sites (applicant tracking systems)
and from LinkedIn's public job search.

Career sites ("ATS" = applicant tracking system) supported:
  Greenhouse, Lever, Ashby, SmartRecruiters (found automatically by name)
  Workday (paste the company's careers URL, e.g. https://acme.wd5.myworkdayjobs.com/External)
"""
import re
import time
from urllib.parse import urlparse

import pandas as pd
from bs4 import BeautifulSoup

from .common import get_with_retry, make_session

COLUMNS = ["Category", "Title", "Department (as listed)", "Location", "Posted", "Source", "URL"]

# ------------------------------------------------------------ categories
# Very simple keyword rules so every job gets a department-style label,
# even when the source doesn't provide one. First match wins.
_CATEGORY_RULES = [
    ("Product", r"product manager|product owner|product lead|\bpm\b|product management"),
    ("Account Management", r"account manager|account management|customer success|client success|relationship manager"),
    ("Sales", r"\bsales\b|account executive|business development|\bbdr\b|\bsdr\b|partnerships?"),
    ("Marketing", r"marketing|brand|growth|seo|content|communications|\bpr\b|social media|demand gen"),
    ("Design", r"designer|\bux\b|\bui\b|design"),
    ("Data & Analytics", r"data scien|data analyst|analytics|machine learning|\bml\b|\bai\b|data engineer|business intelligence|\bbi\b"),
    ("Engineering & Technology", r"engineer|developer|software|devops|\bsre\b|architect|\bit\b|security|infrastructure|technical|qa\b|cloud"),
    ("Finance & Accounting", r"financ|accountant|accounting|fp&a|controller|tax|treasury|audit|payroll|revenue analyst"),
    ("Legal & Compliance", r"legal|counsel|attorney|paralegal|compliance|regulatory|privacy"),
    ("People & HR", r"recruit|talent|human resources|\bhr\b|people|benefits"),
    ("Customer Support", r"support|customer service|call center|contact center|customer care|\bcs\b|claims|soutien"),
    ("Operations", r"operations|\bops\b|quality|logistics|supply chain|warehouse|driver|technician|facilities|procurement|project manager|program manager"),
    ("Regional / Market Management", r"market manager|market associate|market coordinator|country lead|country manager|category lead|general manager|regional lead|\bgeos?\b|supply"),
    ("Executive & Strategy", r"chief|vice president|\bvp\b|head of|strategy|director"),
]


def categorize(title: str, department: str = "") -> str:
    """Standard category from the job title; falls back to the company's own department name."""
    for text in (title, department):
        t = (text or "").lower()
        for name, pattern in _CATEGORY_RULES:
            if re.search(pattern, t):
                return name
    return "Other"


def slug_candidates(names):
    """'CARFAX', 'Mobility Global' -> ['carfax', 'mobilityglobal', 'mobility-global', ...]."""
    out = []
    for n in names:
        if not n:
            continue
        words = re.findall(r"[a-z0-9]+", n.lower())
        for c in ("".join(words), "-".join(words), words[0] if words else ""):
            if c and c not in out:
                out.append(c)
    return out


def _rows(items):
    return pd.DataFrame(items, columns=COLUMNS)


# ------------------------------------------------------------ ATS sources
def greenhouse(slug, session):
    r = get_with_retry(session, f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", params={"content": "true"}, tries=1)
    if r.status_code != 200:
        return None
    jobs = r.json().get("jobs", [])
    return _rows([
        {
            "Category": categorize(j["title"], (j.get("departments") or [{}])[0].get("name", "")),
            "Title": j["title"].strip(),
            "Department (as listed)": (j.get("departments") or [{}])[0].get("name", ""),
            "Location": ((j.get("location") or {}).get("name") or "").strip(),
            "Posted": (j.get("first_published") or j.get("updated_at") or "")[:10],
            "Source": f"Greenhouse ({slug})",
            "URL": j.get("absolute_url", ""),
        }
        for j in jobs
    ])


def lever(slug, session):
    r = get_with_retry(session, f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}, tries=1)
    if r.status_code != 200 or not isinstance(r.json(), list):
        return None
    rows = []
    for j in r.json():
        cat = j.get("categories") or {}
        rows.append({
            "Category": categorize(j.get("text", ""), cat.get("department") or cat.get("team") or ""),
            "Title": j.get("text", "").strip(),
            "Department (as listed)": cat.get("department") or cat.get("team") or "",
            "Location": cat.get("location", ""),
            "Posted": pd.to_datetime(j["createdAt"], unit="ms").strftime("%Y-%m-%d") if j.get("createdAt") else "",
            "Source": f"Lever ({slug})",
            "URL": j.get("hostedUrl", ""),
        })
    return _rows(rows)


def ashby(slug, session):
    r = get_with_retry(session, f"https://api.ashbyhq.com/posting-api/job-board/{slug}", tries=1)
    if r.status_code != 200:
        return None
    jobs = [j for j in r.json().get("jobs", []) if j.get("isListed", True)]
    return _rows([
        {
            "Category": categorize(j.get("title", ""), j.get("department", "")),
            "Title": j.get("title", "").strip(),
            "Department (as listed)": j.get("department", ""),
            "Location": j.get("location", ""),
            "Posted": (j.get("publishedAt") or "")[:10],
            "Source": f"Ashby ({slug})",
            "URL": j.get("jobUrl", ""),
        }
        for j in jobs
    ])


def smartrecruiters(slug, session, max_jobs=1000):
    rows, offset = [], 0
    while offset < max_jobs:
        r = get_with_retry(session, f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                           params={"limit": 100, "offset": offset}, tries=1)
        if r.status_code != 200:
            break
        d = r.json()
        for j in d.get("content", []):
            loc = j.get("location") or {}
            rows.append({
                "Category": categorize(j.get("name", ""), (j.get("department") or {}).get("label", "")),
                "Title": j.get("name", "").strip(),
                "Department (as listed)": (j.get("department") or {}).get("label", ""),
                "Location": ", ".join(x for x in [loc.get("city"), loc.get("region"), loc.get("country", "").upper()] if x),
                "Posted": (j.get("releasedDate") or "")[:10],
                "Source": f"SmartRecruiters ({slug})",
                "URL": f"https://jobs.smartrecruiters.com/{slug}/{j.get('id', '')}",
            })
        offset += 100
        if offset >= d.get("totalFound", 0):
            break
    return _rows(rows) if rows else None


def workday(careers_url, session, max_jobs=2000):
    """Workday career sites look like https://<company>.wd5.myworkdayjobs.com/<Site>."""
    u = urlparse(careers_url)
    tenant = u.netloc.split(".")[0]
    parts = [p for p in u.path.split("/") if p and not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", p)]
    if not parts:
        raise ValueError("Workday URL needs the site name, e.g. https://acme.wd5.myworkdayjobs.com/External")
    site = parts[0]
    api = f"https://{u.netloc}/wday/cxs/{tenant}/{site}/jobs"
    rows, offset, total = [], 0, None
    while offset < max_jobs:
        r = session.post(api, json={"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": ""}, timeout=20)
        if r.status_code != 200:
            break
        d = r.json()
        if total is None:
            total = d.get("total", 0)
        for j in d.get("jobPostings", []):
            rows.append({
                "Category": categorize(j.get("title", "")),
                "Title": j.get("title", "").strip(),
                "Location": j.get("locationsText", ""),
                "Posted": j.get("postedOn", ""),
                "Source": f"Workday ({tenant})",
                "URL": f"https://{u.netloc}/{site}{j.get('externalPath', '')}",
            })
        offset += 20
        if offset >= (total or 0) or not d.get("jobPostings"):
            break
        time.sleep(0.3)
    return _rows(rows) if rows else None


def from_careers_url(url, session):
    """Use a careers page URL the user pasted to pick the right source."""
    u = urlparse(url if "://" in url else "https://" + url)
    host, path = u.netloc.lower(), [p for p in u.path.split("/") if p]
    if "myworkdayjobs.com" in host:
        return workday(u.geturl(), session)
    if "greenhouse.io" in host and path:
        return greenhouse(path[0] if path[0] not in ("embed",) else path[-1], session)
    if "lever.co" in host and path:
        return lever(path[0], session)
    if "ashbyhq.com" in host and path:
        return ashby(path[0], session)
    if "smartrecruiters.com" in host and path:
        return smartrecruiters(path[0], session)
    raise ValueError(
        "Couldn't recognize that careers site. Supported: Workday (myworkdayjobs.com), "
        "Greenhouse, Lever, Ashby, SmartRecruiters."
    )


def find_ats_jobs(names, session=None):
    """Try each name as a company 'slug' on each ATS. Returns (DataFrame, log)."""
    session = session or make_session()
    found, log = [], []
    for slug in slug_candidates(names):
        for fn in (greenhouse, lever, ashby, smartrecruiters):
            try:
                df = fn(slug, session)
            except Exception as e:  # one broken source shouldn't stop the rest
                log.append(f"{fn.__name__}/{slug}: error {e}")
                continue
            if df is not None and len(df):
                found.append(df)
                log.append(f"Found {len(df)} jobs on {fn.__name__.title()} board '{slug}'")
    return (pd.concat(found, ignore_index=True) if found else _rows([])), log


# ------------------------------------------------------------ LinkedIn
def _norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def linkedin(company_name, location="United States", max_pages=10, session=None):
    """Public LinkedIn job search (no login). Keeps only jobs where the hiring
    company's name matches. LinkedIn caps public results, so treat counts as a sample."""
    session = session or make_session()
    want = _norm(company_name)
    rows, seen = [], set()
    for page in range(max_pages):
        r = get_with_retry(
            session,
            "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search",
            params={"keywords": company_name, "location": location, "start": page * 10},
            tries=3,
            backoff=3,
        )
        if r.status_code != 200 or not r.text.strip():
            break
        cards = BeautifulSoup(r.text, "html.parser").select("li")
        if not cards:
            break
        for c in cards:
            title = c.select_one(".base-search-card__title")
            comp = c.select_one(".base-search-card__subtitle")
            loc = c.select_one(".job-search-card__location")
            when = c.select_one("time")
            link = c.select_one("a.base-card__full-link") or c.select_one("a[href*='/jobs/view/']")
            if not title:
                continue
            comp_name = comp.get_text(strip=True) if comp else ""
            if want and want not in _norm(comp_name) and _norm(comp_name) not in want:
                continue
            url = (link["href"].split("?")[0] if link else "")
            if url in seen:
                continue
            seen.add(url)
            t = title.get_text(strip=True)
            rows.append({
                "Category": categorize(t),
                "Title": t,
                "Location": loc.get_text(strip=True) if loc else "",
                "Posted": when.get("datetime", "") if when else "",
                "Source": f"LinkedIn ({comp_name})",
                "URL": url,
            })
        time.sleep(0.8)
    return _rows(rows)


# ------------------------------------------------------------ summaries
def dedupe(df):
    """Same title + location from two sources counts once (keeps the first source)."""
    if df.empty:
        return df
    key = df["Title"].str.lower().str.strip() + "|" + df["Location"].str.lower().str.strip()
    return df.loc[~key.duplicated()].reset_index(drop=True)


def summary_by(df, col):
    if df.empty:
        return pd.DataFrame(columns=[col, "Postings", "% of total"])
    s = df[col].replace("", "(blank)").value_counts().rename_axis(col).reset_index(name="Postings")
    s["% of total"] = s["Postings"] / s["Postings"].sum()
    return s
