"""Followers, posts and engagement on each social platform, from public pages.

Big social networks limit what logged-out visitors (and scrapers) can see, so
every number comes back with a Status saying whether it was scraped or why not:

  LinkedIn   followers, employees on LinkedIn, likes on recent posts  (usually works)
  YouTube    subscribers, videos, views on recent videos              (usually works)
  TikTok     followers, videos, total likes                           (often works)
  Instagram  followers, posts, likes + comments on the last 12 posts  (often blocked)
  Facebook   followers / likes, 'talking about this'                  (often blocked)
  X, Pinterest, Threads  need a login: the account link is listed so you can fill numbers in by hand
"""
import json
import re
import time
from datetime import datetime, timezone

import pandas as pd
from bs4 import BeautifulSoup

from .common import get_with_retry, make_session
from .presence import profile_url

COLUMNS = ["Company", "Platform", "Account", "URL", "Followers", "Posts", "Engagement metric",
           "Engagement", "Engagement rate", "Posts last 90 days", "Status"]


def parse_count(text):
    """'1.2M' -> 1200000, '53,941' -> 53941, '12K' -> 12000. None if not a number."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    m = re.search(r"([\d.,]+)\s*([KMB])?", str(text).replace(" ", " "), re.I)
    if not m:
        return None
    num, mult = m.group(1), (m.group(2) or "").upper()
    if mult:
        num = num.replace(",", ".") if num.count(",") == 1 and "." not in num else num.replace(",", "")
    else:
        num = num.replace(",", "")
    try:
        return float(num) * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[mult]
    except ValueError:
        return None


def _row(**kw):
    return {c: kw.get(c) for c in COLUMNS}


def _days_ago(dt):
    return (datetime.now(timezone.utc) - dt).days


# ------------------------------------------------------------------ platforms
def _norm(x):
    return re.sub(r"[^a-z0-9]", "", (x or "").lower())


def _linkedin_get(s, handle):
    r = get_with_retry(s, profile_url("LinkedIn", handle), tries=2)
    if r.status_code == 999:  # LinkedIn's 'slow down'
        time.sleep(6)
        r = get_with_retry(s, profile_url("LinkedIn", handle), tries=1)
    return r


def linkedin(handle, s, company=""):
    """`handle` starting with '~' is a guess ('~a|b|c' = try each), checked against the page's company name."""
    guessed = handle.startswith("~")
    for cand in handle.lstrip("~").split("|"):
        r = _linkedin_get(s, cand)
        if r.status_code != 404:
            break
        time.sleep(1)
    else:
        return {"Status": "No account found (add the LinkedIn page by hand)"}
    found_as = {"Account": cand, "URL": profile_url("LinkedIn", cand)} if guessed else {}
    if r.status_code in (999, 403, 429) or "authwall" in r.url:
        return {"Status": f"Blocked by LinkedIn (HTTP {r.status_code}). Try again later."}
    if not r.ok:
        return {"Status": f"Page not found (HTTP {r.status_code})"}
    counts = re.findall(r"([\d,]+) followers", r.text)
    followers = parse_count(max(set(counts), key=counts.count)) if counts else None
    likes, recent, employees, org = [], 0, None, ""
    for sc in BeautifulSoup(r.text, "html.parser").select('script[type="application/ld+json"]'):
        try:
            data = json.loads(sc.string or "")
        except ValueError:
            continue
        for item in data.get("@graph", [data]) if isinstance(data, dict) else data:
            if item.get("@type") == "Organization" and isinstance(item.get("numberOfEmployees"), dict):
                employees = item["numberOfEmployees"].get("value")
                org = item.get("name", "")
            if item.get("@type") == "SocialMediaPosting":
                stat = item.get("interactionStatistic") or {}
                stats = stat if isinstance(stat, list) else [stat]
                likes.append(sum(x.get("userInteractionCount", 0) for x in stats))
                try:
                    if _days_ago(datetime.fromisoformat(item["datePublished"].replace("Z", "+00:00"))) <= 90:
                        recent += 1
                except (KeyError, ValueError):
                    pass
    if guessed and org and not (_norm(company) in _norm(org) or _norm(org) in _norm(company)):
        return {"Status": f"No account found (guessed page is '{org}'; add the right one by hand)"}
    if guessed and not org:
        return {"Status": "No account found (couldn't confirm the guessed page; add it by hand)"}
    if followers is None:
        return {"Status": "Page loaded but no follower count (LinkedIn may have shown a login wall)"}
    out = {**found_as, "Followers": followers, "Posts last 90 days": recent if likes else None,
           "Status": "Scraped" + (f" · {employees:,} employees on LinkedIn" if employees else "")
           + (" · account guessed from the name" if guessed else "")}
    if likes:
        avg = sum(likes) / len(likes)
        out.update({"Engagement metric": f"Avg likes, last {len(likes)} posts", "Engagement": round(avg, 1),
                    "Engagement rate": avg / followers if followers else None})
    return out


def youtube(handle, s):
    url = profile_url("YouTube", handle)
    cookies = {"CONSENT": "YES+cb", "SOCS": "CAI"}  # skip the EU cookie page
    r = get_with_retry(s, url + "/videos", tries=2, params={"hl": "en", "gl": "US"}, cookies=cookies)
    if not r.ok:
        return {"Status": f"Channel not found (HTTP {r.status_code})"}
    html = r.text
    subs = re.search(r'"(?:content|simpleText|label)":"([\d.,]+[KMB]?) subscribers"', html)
    vids = re.search(r'"(?:content|text)":"([\d,.]+[KMB]?) videos"', html) or re.search(r"([\d,]+) videos", html)
    views = [parse_count(v) for v in re.findall(r'"(?:viewCountText|shortViewCountText)":\{"simpleText":"([\d.,]+[KMB]?) views"', html)]
    if not views:
        views = [parse_count(v) for v in re.findall(r'"([\d.,]+[KMB]?) views"', html)]
    ages = re.findall(r'"publishedTimeText":\{"simpleText":"(\d+) (hour|day|week|month|year)s? ago"', html) or \
        re.findall(r'"content":"(\d+) (hour|day|week|month|year)s? ago"', html)
    recent = sum(1 for n, unit in ages if unit in ("hour", "day", "week") or (unit == "month" and int(n) <= 3))
    if not subs:
        return {"Status": "Channel page loaded but subscriber count is hidden or the layout changed"}
    followers = parse_count(subs.group(1))
    out = {"Followers": followers, "Posts": parse_count(vids.group(1)) if vids else None,
           "Posts last 90 days": recent if ages else None, "Status": "Scraped"}
    views = [v for v in views if v is not None][:30]
    if views:
        avg = sum(views) / len(views)
        out.update({"Engagement metric": f"Avg views, last {len(views)} videos", "Engagement": round(avg),
                    "Engagement rate": avg / followers if followers else None})
    return out


def tiktok(handle, s):
    r = get_with_retry(s, profile_url("TikTok", handle), tries=2)
    if not r.ok:
        return {"Status": f"Blocked or not found (HTTP {r.status_code})"}
    m = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', r.text, re.S)
    stats = None
    if m:
        try:
            scope = json.loads(m.group(1)).get("__DEFAULT_SCOPE__", {})
            stats = scope.get("webapp.user-detail", {}).get("userInfo", {}).get("stats")
        except ValueError:
            stats = None
    if not stats:
        return {"Status": "Blocked by TikTok (no profile data for logged-out visitors)"}
    followers, videos, hearts = stats.get("followerCount"), stats.get("videoCount"), stats.get("heartCount")
    out = {"Followers": followers, "Posts": videos, "Status": "Scraped"}
    if videos and hearts is not None:
        avg = hearts / videos
        out.update({"Engagement metric": "Avg likes per video (all time)", "Engagement": round(avg),
                    "Engagement rate": avg / followers if followers else None})
    return out


def instagram(handle, s):
    r = get_with_retry(s, "https://i.instagram.com/api/v1/users/web_profile_info/", tries=2,
                       params={"username": handle}, headers={"x-ig-app-id": "936619743392459"})
    user = None
    if r.ok:
        try:
            user = r.json().get("data", {}).get("user")
        except ValueError:
            user = None
    if user:
        followers = user.get("edge_followed_by", {}).get("count")
        media = user.get("edge_owner_to_timeline_media", {})
        posts = [e["node"] for e in media.get("edges", [])]
        out = {"Followers": followers, "Posts": media.get("count"), "Status": "Scraped"}
        if posts:
            eng = [(p.get("edge_liked_by") or p.get("edge_media_preview_like") or {}).get("count", 0)
                   + (p.get("edge_media_to_comment") or {}).get("count", 0) for p in posts]
            avg = sum(eng) / len(eng)
            out.update({"Engagement metric": f"Avg likes + comments, last {len(posts)} posts",
                        "Engagement": round(avg, 1), "Engagement rate": avg / followers if followers else None,
                        "Posts last 90 days": sum(
                            1 for p in posts if p.get("taken_at_timestamp")
                            and _days_ago(datetime.fromtimestamp(p["taken_at_timestamp"], timezone.utc)) <= 90)})
        return out
    # Fallback: the profile page's description, e.g. "12K Followers, 300 Following, 1,234 Posts"
    r = get_with_retry(s, profile_url("Instagram", handle), tries=1)
    m = re.search(r'content="([\d.,]+[KMB]?) Followers, [\d.,]+[KMB]? Following, ([\d.,]+[KMB]?) Posts', r.text)
    if m:
        return {"Followers": parse_count(m.group(1)), "Posts": parse_count(m.group(2)),
                "Status": "Scraped (profile summary only; engagement needs a login)"}
    return {"Status": f"Blocked by Instagram (HTTP {r.status_code}); fill in by hand"}


def facebook(handle, s):
    r = get_with_retry(s, profile_url("Facebook", handle), tries=1)
    if not r.ok:
        return {"Status": f"Blocked by Facebook (HTTP {r.status_code}); fill in by hand"}
    text = r.text
    fol = re.search(r"([\d.,]+[KMB]?) (?:followers|people follow this)", text)
    likes = re.search(r"([\d.,]+[KMB]?) likes", text)
    talking = re.search(r"([\d.,]+[KMB]?) talking about this", text)
    if not (fol or likes):
        return {"Status": "Facebook showed a login page; fill in by hand"}
    out = {"Followers": parse_count((fol or likes).group(1)),
           "Status": "Scraped" + (" (page likes; follower count hidden)" if not fol else "")}
    if talking:
        val = parse_count(talking.group(1))
        out.update({"Engagement metric": "People talking about this (last 7 days)", "Engagement": val,
                    "Engagement rate": val / out["Followers"] if out["Followers"] else None})
    return out


def _login_only(name):
    return lambda handle, s: {"Status": f"{name} needs a login to see counts; open the link and fill in by hand"}


FETCHERS = {
    "LinkedIn": linkedin, "YouTube": youtube, "TikTok": tiktok, "Instagram": instagram, "Facebook": facebook,
    "X (Twitter)": _login_only("X"), "Pinterest": _login_only("Pinterest"), "Threads": _login_only("Threads"),
}


def account_stats(company, platform, handle, session=None):
    s = session or make_session()
    shown = handle.lstrip("~").split("|")[0]  # a guessed LinkedIn handle shows its first option
    base = dict(Company=company, Platform=platform, Account=shown, URL=profile_url(platform, shown))
    if not handle:
        return _row(**base, Status="No account found")
    try:
        res = linkedin(handle, s, company) if platform == "LinkedIn" else FETCHERS[platform](handle, s)
    except Exception as e:
        res = {"Status": f"Couldn't load ({type(e).__name__})"}
    return _row(**{**base, **res})


def social_table(accounts_by_company, progress=None):
    """accounts_by_company: {company: {platform: handle}} -> one row per company and platform."""
    s = make_session()
    rows = []
    jobs = [(c, p, h) for c, acc in accounts_by_company.items() for p, h in acc.items() if h]
    for i, (c, p, h) in enumerate(jobs):
        if progress:
            progress(i / max(len(jobs), 1), f"{c}: {p}")
        rows.append(account_stats(c, p, h, s))
        time.sleep(2.5 if p == "LinkedIn" else 0.6)  # LinkedIn throttles fast visitors
    for c, acc in accounts_by_company.items():
        if not any(acc.values()):
            rows.append(_row(Company=c, Platform="(none)", Status="No social accounts found; add them by hand"))
    df = pd.DataFrame(rows, columns=COLUMNS)
    for col in ("Followers", "Posts", "Engagement", "Engagement rate", "Posts last 90 days"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def summary(df, company):
    """Followers by company x platform, plus total and each company's share of total followers."""
    if df.empty:
        return pd.DataFrame()
    piv = df[df["Platform"] != "(none)"].groupby(["Company", "Platform"])["Followers"].sum(min_count=1).unstack()
    piv.columns.name = None
    order = [company] + [c for c in df["Company"].drop_duplicates() if c != company]
    piv = piv.reindex([c for c in order if c in piv.index])
    piv["Total followers (where available)"] = piv.sum(axis=1, min_count=1)
    tot = piv["Total followers (where available)"]
    piv["Share of followers %"] = tot / tot.sum() if tot.sum() else None
    piv.index.name = "Company"
    return piv.reset_index()
