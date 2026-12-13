"""Mobile apps: downloads, ratings and reviews for the company and its competitors.

  Google Play   install count (Google shows a range like '10M+' plus a more exact
                figure inside the page), star rating, ratings, written reviews, recent reviews
  Apple         star rating, ratings count, recent reviews. Apple never publishes
                downloads (paid tools like Sensor Tower estimate them).

Apps are found from links on the company's website first, then by searching
each store for apps whose developer matches the company name.
"""
import re
import time
from datetime import datetime

import pandas as pd

from .common import get_with_retry, make_session

COLUMNS = ["Company", "Store", "App", "Developer", "Downloads", "Downloads (exact est.)", "Avg rating",
           "Ratings", "Written reviews", "Last updated", "Released", "App ID", "URL", "Status"]


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _matches(names, *fields):
    text = _norm(" ".join(f or "" for f in fields))
    return any(_norm(n) and _norm(n) in text for n in names)


# ------------------------------------------------------------------ Apple
def ios_lookup(ids, s):
    if not ids:
        return []
    r = get_with_retry(s, "https://itunes.apple.com/lookup", params={"id": ",".join(map(str, ids)), "country": "us"})
    return r.json().get("results", []) if r.ok else []


def ios_search(names, s, limit=25):
    found = []
    for n in names:
        r = get_with_retry(s, "https://itunes.apple.com/search",
                           params={"term": n, "entity": "software", "country": "us", "limit": limit})
        if r.ok:
            found += [a for a in r.json().get("results", []) if _matches(names, a.get("sellerName"), a.get("artistName"))]
    return found


def _ios_row(company, a):
    return {"Company": company, "Store": "Apple App Store", "App": a.get("trackName"),
            "Developer": a.get("sellerName") or a.get("artistName"),
            "Downloads": "Not published by Apple", "Avg rating": round(a["averageUserRating"], 2)
            if a.get("averageUserRating") is not None else None,
            "Ratings": a.get("userRatingCount"), "Last updated": (a.get("currentVersionReleaseDate") or "")[:10],
            "Released": (a.get("releaseDate") or "")[:10], "App ID": str(a.get("trackId")),
            "URL": a.get("trackViewUrl"), "Status": "Scraped"}


def ios_recent_reviews(app_id, s, pages=10):
    rows = []
    for page in range(1, pages + 1):
        r = get_with_retry(s, f"https://itunes.apple.com/us/rss/customerreviews/page={page}/id={app_id}/sortby=mostrecent/json", tries=2)
        if not r.ok:
            break
        entries = r.json().get("feed", {}).get("entry", [])
        entries = [entries] if isinstance(entries, dict) else entries
        entries = [e for e in entries if "im:rating" in e]
        if not entries:
            break
        rows += [{"Date": (e.get("updated", {}).get("label") or "")[:10], "Rating": int(e["im:rating"]["label"]),
                  "Title": e.get("title", {}).get("label", ""), "Review": e.get("content", {}).get("label", "")[:500]}
                 for e in entries]
        time.sleep(0.3)
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ Google Play
def _play():
    try:
        import google_play_scraper as gp
        return gp
    except ImportError:
        return None


def play_details(pkg):
    gp = _play()
    return gp.app(pkg, lang="en", country="us") if gp else None


def play_search(names):
    """(app ids whose developer matches a name, error message or '')."""
    gp = _play()
    if not gp:
        return [], "google-play-scraper isn't installed"
    ids, err = [], ""
    for n in names:
        try:
            for a in gp.search(n, n_hits=10, lang="en", country="us"):
                if a.get("appId") and _matches(names, a.get("developer")):
                    ids.append(a["appId"])
        except Exception as e:
            err = f"Couldn't reach Google Play ({type(e).__name__})"
    return list(dict.fromkeys(ids)), err


def _play_row(company, a):
    upd = a.get("updated")
    return {"Company": company, "Store": "Google Play", "App": a.get("title"), "Developer": a.get("developer"),
            "Downloads": a.get("installs"), "Downloads (exact est.)": a.get("realInstalls"),
            "Avg rating": round(a["score"], 2) if a.get("score") else None, "Ratings": a.get("ratings"),
            "Written reviews": a.get("reviews"),
            "Last updated": datetime.fromtimestamp(upd).date().isoformat() if isinstance(upd, (int, float)) else "",
            "Released": a.get("released") or "", "App ID": a.get("appId"), "URL": a.get("url"), "Status": "Scraped"}


def play_recent_reviews(pkg, count=300):
    gp = _play()
    if not gp:
        return pd.DataFrame()
    result, _ = gp.reviews(pkg, lang="en", country="us", sort=gp.Sort.NEWEST, count=count)
    return pd.DataFrame([{"Date": r["at"].date().isoformat() if r.get("at") else "", "Rating": r.get("score"),
                          "Title": "", "Review": (r.get("content") or "")[:500]} for r in result])


# ------------------------------------------------------------------ all together
def app_table(presences, max_apps=3):
    """presences: {company: {'search names': [...], 'ios_ids': [...], 'play_ids': [...]}} -> rows per app."""
    s = make_session()
    rows = []
    for company, p in presences.items():
        names = p.get("search names") or [company]
        # Apple
        try:
            found = ios_lookup(p.get("ios_ids", []), s) or ios_search(names, s)
            found = sorted({a["trackId"]: a for a in found if a.get("trackId")}.values(),
                           key=lambda a: a.get("userRatingCount") or 0, reverse=True)[:max_apps]
            rows += [_ios_row(company, a) for a in found] or [
                {"Company": company, "Store": "Apple App Store", "Status": "No app found under this name"}]
        except Exception as e:
            rows.append({"Company": company, "Store": "Apple App Store", "Status": f"Couldn't reach Apple ({type(e).__name__})"})
        # Google Play
        if not _play():
            rows.append({"Company": company, "Store": "Google Play",
                         "Status": "Install the google-play-scraper package (pip install -r requirements.txt)"})
            continue
        ids, err = list(p.get("play_ids", [])), ""
        if not ids:
            ids, err = play_search(names)
        got = []
        for pkg in ids[:6]:
            try:
                got.append(play_details(pkg))
            except Exception as e:
                err = f"Couldn't load the Google Play page ({type(e).__name__})"
        got = sorted([a for a in got if a], key=lambda a: a.get("realInstalls") or a.get("minInstalls") or 0,
                     reverse=True)[:max_apps]
        rows += [_play_row(company, a) for a in got] or [
            {"Company": company, "Store": "Google Play",
             "Status": err or "No app found under this name"}]
        time.sleep(0.5)
    df = pd.DataFrame(rows, columns=COLUMNS)
    for c in ("Downloads (exact est.)", "Avg rating", "Ratings", "Written reviews"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def comparison(df, company):
    """One row per company: biggest app on each store, total ratings and Play downloads."""
    ok = df[df["Status"] == "Scraped"]
    out = []
    order = [company] + [c for c in df["Company"].drop_duplicates() if c != company]
    for c in order:
        d = ok[ok["Company"] == c]
        ios = d[d["Store"] == "Apple App Store"].sort_values("Ratings", ascending=False)
        play = d[d["Store"] == "Google Play"].sort_values("Downloads (exact est.)", ascending=False)
        out.append({
            "Company": c,
            "Top iPhone app": ios["App"].iloc[0] if len(ios) else "(none found)",
            "iPhone rating": ios["Avg rating"].iloc[0] if len(ios) else None,
            "iPhone ratings": ios["Ratings"].iloc[0] if len(ios) else None,
            "Top Android app": play["App"].iloc[0] if len(play) else "(none found)",
            "Android downloads": play["Downloads"].iloc[0] if len(play) else None,
            "Android downloads (exact est.)": play["Downloads (exact est.)"].iloc[0] if len(play) else None,
            "Android rating": play["Avg rating"].iloc[0] if len(play) else None,
            "Android ratings": play["Ratings"].iloc[0] if len(play) else None,
            "Total ratings (both stores, all apps)": d["Ratings"].sum(min_count=1),
        })
    res = pd.DataFrame(out)
    tot = res["Total ratings (both stores, all apps)"]
    res["Share of ratings %"] = tot / tot.sum() if tot.sum() else None
    return res


def reviews_by_month(rv):
    if rv is None or rv.empty:
        return pd.DataFrame()
    m = rv.assign(Month=pd.to_datetime(rv["Date"], errors="coerce").dt.strftime("%Y-%m")).dropna(subset=["Month"])
    g = m.groupby("Month")["Rating"]
    return pd.DataFrame({"Reviews": g.size(), "Avg rating": g.mean().round(2),
                         "% 1-2 stars": g.apply(lambda x: (x <= 2).mean())}).reset_index()
