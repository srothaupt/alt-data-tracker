"""Find where a company lives online: its website, social media accounts and apps.

For each name (the company or a competitor) we:
  1. find its website (the ticker's profile, a name that is already a domain
     like 'Cars.com', Yahoo Finance for public companies, or the Wikipedia infobox);
  2. read the homepage for links to social accounts and app-store pages;
  3. add any accounts listed on Wikidata (works even if the website blocks us).
"""
import re
from collections import Counter
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from .common import get_with_retry, make_session
from .search_interest import WIKI_UA

PLATFORMS = ["Instagram", "TikTok", "YouTube", "Facebook", "LinkedIn", "X (Twitter)", "Pinterest", "Threads"]

SOCIAL_PATTERNS = {
    "Instagram": r"instagram\.com/([A-Za-z0-9_.]{2,30})",
    "TikTok": r"tiktok\.com/@([A-Za-z0-9_.]{2,30})",
    "YouTube": r"youtube\.com/((?:@|channel/|c/|user/)[A-Za-z0-9_.\-]{2,60})",
    "Facebook": r"facebook\.com/(?:pg/)?([A-Za-z0-9.\-]{3,60})",
    "LinkedIn": r"linkedin\.com/(?:company|showcase)/([A-Za-z0-9\-_%.]{2,80})",
    "X (Twitter)": r"(?:twitter|x)\.com/([A-Za-z0-9_]{2,15})",
    "Pinterest": r"pinterest\.[a-z.]+/([A-Za-z0-9_]{3,30})",
    "Threads": r"threads\.(?:net|com)/@([A-Za-z0-9_.]{2,30})",
}
NOT_HANDLES = {"share", "sharer", "sharer.php", "intent", "home", "login", "dialog", "plugins", "tr", "p", "reel",
               "watch", "embed", "hashtag", "explore", "search", "privacy", "legal", "about", "help", "policies",
               "i", "pin", "tos", "terms", "settings", "signup", "events", "groups", "people", "profile.php",
               "permalink.php", "photo.php", "story.php", "watch", "jobs", "feed", "in", "school"}

WIKIDATA_PROPS = {"P2003": "Instagram", "P7085": "TikTok", "P2397": "YouTube", "P2013": "Facebook",
                  "P4264": "LinkedIn", "P2002": "X (Twitter)", "P3836": "Pinterest", "P11892": "Threads"}


def profile_url(platform, handle):
    if not handle:
        return ""
    return {
        "Instagram": f"https://www.instagram.com/{handle}/",
        "TikTok": f"https://www.tiktok.com/@{handle}",
        "YouTube": f"https://www.youtube.com/{handle}" if handle.startswith(("@", "channel/", "c/", "user/"))
        else f"https://www.youtube.com/channel/{handle}",
        "Facebook": f"https://www.facebook.com/{handle}",
        "LinkedIn": f"https://www.linkedin.com/company/{handle}",
        "X (Twitter)": f"https://x.com/{handle}",
        "Pinterest": f"https://www.pinterest.com/{handle}/",
        "Threads": f"https://www.threads.net/@{handle}",
    }[platform]


def guess_linkedin(name):
    """'Cars.com' -> 'cars-com'. A guess; social.linkedin() checks the page is really this company."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    options = [slug, slug.replace("-", ""), slug + "-com"]
    return "~" + "|".join(dict.fromkeys(options))


def handle_from_text(platform, text):
    """'https://www.instagram.com/cargurus/?hl=en' -> 'cargurus'. Also accepts a bare handle like '@cargurus'."""
    text = (text or "").strip()
    if not text:
        return ""
    m = re.search(SOCIAL_PATTERNS[platform], text, re.I)
    if m:
        h = m.group(1).rstrip("/.")
        return "" if h.lower() in NOT_HANDLES else h
    if "/" in text or " " in text:
        return ""
    if platform == "YouTube":
        return text if text.startswith(("@", "UC")) else "@" + text
    return text.lstrip("@")


# ------------------------------------------------------------------ website
def _domain_like(name):
    return re.fullmatch(r"[A-Za-z0-9\-]+\.(com|net|org|io|co|ai|app|co\.uk)", name.strip(), re.I)


def website_from_yahoo(name, session=None):
    s = session or make_session()
    r = get_with_retry(s, "https://query2.finance.yahoo.com/v1/finance/search", tries=2,
                       params={"q": name, "quotesCount": 5, "newsCount": 0})
    if not r.ok:
        return "", ""
    norm = re.sub(r"[^a-z0-9]", "", name.lower())
    for q in r.json().get("quotes", []):
        label = re.sub(r"[^a-z0-9]", "", (q.get("longname") or q.get("shortname") or "").lower())
        if q.get("quoteType") == "EQUITY" and norm and label.startswith(norm):
            try:
                import yfinance as yf

                return (yf.Ticker(q["symbol"]).info or {}).get("website", ""), q["symbol"]
            except Exception:
                return "", q["symbol"]
    return "", ""


def wikipedia_page(name, session=None):
    """(title, website from the infobox, wikidata id) for the best-matching article, or Nones."""
    s = session or make_session(WIKI_UA)
    r = get_with_retry(s, "https://en.wikipedia.org/w/api.php", tries=2, params={
        "action": "query", "list": "search", "srsearch": f"{name} company", "srlimit": 3, "format": "json"})
    if not r.ok:
        return None, "", ""
    hits = [h["title"] for h in r.json().get("query", {}).get("search", [])]
    norm = re.sub(r"[^a-z0-9]", "", name.lower())
    hits = [h for h in hits if norm[:5] in re.sub(r"[^a-z0-9]", "", h.lower())] or hits[:1]
    if not hits:
        return None, "", ""
    r = get_with_retry(s, "https://en.wikipedia.org/w/api.php", tries=2, params={
        "action": "parse", "page": hits[0], "prop": "text|properties", "section": 0, "redirects": 1,
        "format": "json"})
    if not r.ok or "parse" not in r.json():
        return hits[0], "", ""
    p = r.json()["parse"]
    soup = BeautifulSoup(p["text"]["*"], "html.parser")
    site = ""
    for th in soup.select("table.infobox th"):
        if th.get_text(" ", strip=True).lower() in ("website", "url"):
            td = th.find_next_sibling("td")
            a = td.find("a", href=True) if td else None
            if a and a["href"].startswith("http"):
                site = a["href"]
                break
    props = {x["name"]: x["*"] for x in p.get("properties", [])}
    return p.get("title", hits[0]), site, props.get("wikibase_item", "")


def wikidata_accounts(qid, session=None):
    s = session or make_session(WIKI_UA)
    r = get_with_retry(s, f"https://www.wikidata.org/wiki/Special:EntityData/{qid}.json", tries=2)
    if not r.ok:
        return {}
    claims = r.json().get("entities", {}).get(qid, {}).get("claims", {})
    out = {}
    for prop, platform in WIKIDATA_PROPS.items():
        for c in claims.get(prop, []):
            v = c.get("mainsnak", {}).get("datavalue", {}).get("value")
            if isinstance(v, str) and v:
                out.setdefault(platform, v if platform != "YouTube" else ("channel/" + v if v.startswith("UC") else v))
    return out


# ------------------------------------------------------------------ homepage links
def links_from_html(html, base_domain=""):
    """Social accounts and app-store links found in a page's HTML."""
    hrefs = re.findall(r"""href\s*=\s*["']([^"']+)["']""", html, re.I)
    hrefs += re.findall(r"https?:\\?/\\?/[^\s\"'<>]+", html)  # links inside JSON blobs
    hrefs = [h.replace("\\/", "/") for h in hrefs]
    social = {}
    for platform, pat in SOCIAL_PATTERNS.items():
        c = Counter()
        for h in hrefs:
            if "share" in h.lower() or "intent/" in h.lower():
                continue
            m = re.search(r"(?:^|//|\.)" + pat, h, re.I)
            if m:
                handle = m.group(1).rstrip("/.")
                if handle.lower() not in NOT_HANDLES:
                    c[handle] += 1
        if c:
            social[platform] = c.most_common(1)[0][0]
    ios = sorted(set(re.findall(r"apps\.apple\.com/[^\s\"'<>]*?/id(\d{6,12})", " ".join(hrefs))))
    play = sorted(set(re.findall(r"play\.google\.com/store/apps/details\?id=([A-Za-z0-9_.]+)", " ".join(hrefs))))
    return social, ios, play


def homepage(url, session=None):
    s = session or make_session()
    if not url.startswith("http"):
        url = "https://" + url
    r = get_with_retry(s, url, tries=2, timeout=20, allow_redirects=True)
    r.raise_for_status()
    return r.text


def find_presence(name, website="", session=None):
    """{'Name', 'Website', 'Website status', 'accounts': {platform: handle}, 'account source': {...},
        'ios_ids', 'play_ids', 'wikipedia'}"""
    s = session or make_session()
    out = {"Name": name, "Website": website or "", "accounts": {}, "account source": {}, "ios_ids": [],
           "play_ids": [], "wikipedia": "", "Website status": ""}
    qid = ""
    if not out["Website"] and _domain_like(name):
        out["Website"] = "https://www." + name.lower()
    try:
        title, site, qid = wikipedia_page(name)
        out["wikipedia"] = title or ""
        out["Website"] = out["Website"] or site
    except Exception:
        pass
    if not out["Website"]:
        try:
            out["Website"], _ = website_from_yahoo(name, s)
        except Exception:
            pass
    if out["Website"]:
        try:
            social, ios, play = links_from_html(homepage(out["Website"], s))
            out["accounts"].update(social)
            out["account source"].update({p: "company website" for p in social})
            out["ios_ids"], out["play_ids"] = ios, play
            out["Website status"] = "read"
        except Exception as e:
            out["Website status"] = f"couldn't read ({type(e).__name__})"
    else:
        out["Website status"] = "not found"
    if qid:
        try:
            for p, h in wikidata_accounts(qid).items():
                if p not in out["accounts"]:
                    out["accounts"][p] = h
                    out["account source"][p] = "Wikidata"
        except Exception:
            pass
    return out
