"""Find a company's competitors when the user doesn't list them.

1. The 'Competition' section of the latest 10-K (or 20-F / 40-F, or the
   S-1 / S-4 / 424B prospectus for a company too new to have filed a 10-K).
   Names are pulled out of the lists after 'such as' / 'including' / 'include'.
   With an Anthropic API key, Claude reads the section instead, which is more
   accurate.
2. Online fallback: Yahoo Finance's 'people also watch' tickers, turned into
   company names.
"""
import re
import warnings
from typing import List

from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
from pydantic import BaseModel, Field

from .common import get_with_retry, make_session
from .company import SEC_UA, clean_company_name

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

FORMS = ["10-K", "20-F", "40-F", "424B4", "424B3", "S-1", "S-4", "10-12B", "F-1", "F-4"]
HEADINGS = re.compile(r"(our )?(competition|competitive (landscape|environment|conditions)|competitors)\.?", re.I)

# Words that start a list item but aren't company names
GENERIC = {
    "we", "our", "the", "these", "other", "some", "many", "certain", "large", "small", "major", "online", "local",
    "national", "regional", "traditional", "internet", "u.s", "us", "united states", "companies", "competitors",
    "item", "table of contents", "in addition", "additionally", "however", "a", "an", "and", "or", "also",
    "ai", "ceo", "cfo", "fda", "sec", "eu", "uk", "europe", "asia", "north america", "china", "canada",
    "gaap", "covid", "company", "inc", "llc", "ltd",
}


# ------------------------------------------------------------------ SEC filing
def latest_filing(cik, session=None):
    """(form, filing date, document URL) of the newest annual report or prospectus, or None."""
    s = session or make_session(SEC_UA)
    for form in FORMS:
        r = get_with_retry(s, "https://www.sec.gov/cgi-bin/browse-edgar", tries=2, params={
            "action": "getcompany", "CIK": f"{int(cik):010d}", "type": form, "dateb": "", "owner": "include",
            "count": 10, "output": "atom"})
        if not r.ok:
            continue
        soup = BeautifulSoup(r.content, "xml")
        for entry in soup.find_all("entry"):
            ftype = entry.find("filing-type")
            if ftype is None or ftype.text.strip() != form:  # skip amendments like 10-K/A
                continue
            index_url = entry.find("filing-href").text.strip()
            filed = entry.find("filing-date").text.strip()
            doc = _primary_document(s, index_url, form)
            if doc:
                return form, filed, doc
    return None


def _primary_document(s, index_url, form):
    r = get_with_retry(s, index_url, tries=2)
    if not r.ok:
        return None
    soup = BeautifulSoup(r.text, "html.parser")
    for tr in soup.select("table.tableFile tr"):
        tds = tr.find_all("td")
        if len(tds) >= 4 and tds[3].get_text(strip=True).upper() == form.upper():
            a = tds[2].find("a", href=True)
            if a:
                href = a["href"].replace("/ix?doc=", "")
                return "https://www.sec.gov" + href if href.startswith("/") else href
    return None


def filing_lines(url, session=None):
    s = session or make_session(SEC_UA)
    r = get_with_retry(s, url, tries=2, timeout=60)
    r.raise_for_status()
    soup = BeautifulSoup(r.content, "lxml")
    for t in soup(["script", "style"]):
        t.decompose()
    lines = (re.sub(r"\s+", " ", x).strip() for x in soup.get_text("\n").split("\n"))
    return [x for x in lines if x and x.lower() != "table of contents" and not re.fullmatch(r"[\divx\-– ]+", x, re.I)]


def _is_heading(line):
    words = line.split()
    return (0 < len(words) <= 7 and not line.endswith((".", ";", ":", ",")) and line[0].isupper()
            and sum(w[0].isupper() for w in words if w[0].isalpha()) >= max(1, len(words) // 2))


def competition_section(lines, max_chars=6000):
    """Text of the 'Competition' part of the business description (the longest match wins)."""
    lines = [x for x in lines if x.lower() != "table of contents" and not re.fullmatch(r"[\divx\-– ]+", x, re.I)]
    best = ""
    for i, line in enumerate(lines):
        if not HEADINGS.fullmatch(line):
            continue
        out, size = [], 0
        for nxt in lines[i + 1:]:
            if size > 150 and _is_heading(nxt) and not nxt.lower().startswith("compet"):
                break
            out.append(nxt)
            size += len(nxt)
            if size > max_chars:
                break
        text = "\n".join(out)
        # The business section has names; the risk-factor heading usually just has one long paragraph
        if len(re.findall(r"such as|including|include", text)) > len(re.findall(r"such as|including|include", best)) \
                or (not best and text):
            best = text
    return best


# ------------------------------------------------------------------ name extraction
def _clean_item(item):
    item = re.sub(r"\(.*?\)", "", item)
    item = re.sub(r"^(and|or|the|other|as well as|companies like|including)\s+", "", item.strip(), flags=re.I)
    item = re.sub(r",?\s*(or|and) [A-Z][\w.&'-]*$", "", item) if item.count(" or ") else item
    item = item.strip(" .;:,'\"’")
    # Cut at the first lowercase word that isn't part of a name (e.g. 'Amazon and select manufacturers')
    words = []
    for w in item.split():
        if w[0].isupper() or w[0].isdigit() or w in ("&", "of", "de", "and") or "." in w:
            words.append(w)
        else:
            break
    while words and words[-1] in ("&", "of", "de", "and"):
        words.pop()
    name = " ".join(words[:5])
    m = re.fullmatch(r"([A-Za-z][\w&'-]{4,})\.(com|net|io|co)", name)
    return m.group(1) if m else name


def names_from_text(text, exclude=()):
    """Company names that appear in lists after 'such as', 'including', 'include', 'compete with'."""
    found = []
    # Lookahead so a list after 'such as' inside a longer 'include: ...' sentence is still read
    for m in re.finditer(r"(?=\b(?:such as|including|include[sd]?|compete[sd]? (?:directly )?with|like)\s*:?\s+(.+?)(?:;|(?<![A-Z])\.\s|\.$|\n|$))",
                         text, flags=re.I | re.M):
        chunk = m.group(1)
        for item in re.split(r",|\band\b|\bor\b", chunk):
            n = _clean_item(item)
            if (not n or len(n) < 2 or n.lower().strip(".") in GENERIC or not n[0].isupper()
                    or re.fullmatch(r"[A-Z]+-[a-z]+", n)):
                continue
            if any(n.lower() == e.lower() or n.lower() in e.lower().split() for e in exclude):
                continue
            if n not in found:
                found.append(n)
    return found


class _Competitors(BaseModel):
    competitors: List[str] = Field(description="Named competitor companies or brands, most important first. "
                                               "Brand names people would search for (e.g. 'Autotrader', not 'AutoTrader.com').")


def names_with_claude(text, company, api_key=""):
    import anthropic

    client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
    resp = client.beta.messages.parse(
        model="claude-opus-5-5",
        max_tokens=2000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "low"},
        messages=[{"role": "user", "content":
                   f"Here is the competition section from {company}'s SEC filing. List the specific competitor "
                   f"companies or brands it names (not categories like 'search engines'), up to 8, most direct "
                   f"first. Exclude {company} itself.\n\n{text[:8000]}"}],
        output_format=_Competitors,
    )
    return resp.parsed_output.competitors if resp.parsed_output else []


def from_filing(profile, api_key=""):
    """{'names', 'form', 'filed', 'url', 'excerpt'} from the latest SEC filing, or None."""
    cik = profile.get("SEC CIK")
    if not cik:
        return None
    s = make_session(SEC_UA)
    found = latest_filing(cik, s)
    if not found:
        return None
    form, filed, url = found
    excerpt = competition_section(filing_lines(url, s))
    if not excerpt:
        return {"names": [], "form": form, "filed": filed, "url": url, "excerpt": ""}
    own = [profile.get("Short name", ""), profile.get("Name", "")]
    names = []
    if api_key:
        try:
            names = names_with_claude(excerpt, profile.get("Short name", ""), api_key)
        except Exception:
            names = []
    if not names:
        names = names_from_text(excerpt, exclude=[o for o in own if o])
    return {"names": names[:8], "form": form, "filed": filed, "url": url, "excerpt": excerpt}


def from_yahoo(ticker, limit=5):
    """Company names for Yahoo's 'people also watch' tickers (online fallback, often not true competitors)."""
    from .channel_checks import similar_tickers

    out = []
    for t in similar_tickers(ticker)[:limit]:
        try:
            import yfinance as yf

            info = yf.Ticker(t).info or {}
            out.append(clean_company_name(info.get("longName") or info.get("shortName") or t))
        except Exception:
            out.append(t)
    return out


def find_competitors(ticker, profile, api_key=""):
    """Returns (names, source description, details dict or None)."""
    try:
        res = from_filing(profile, api_key)
    except Exception:
        res = None
    if res and res["names"]:
        how = "read by Claude" if api_key else "names listed after 'such as' / 'including'"
        return res["names"], f"{res['form']} filed {res['filed']} ({how})", res
    try:
        names = from_yahoo(ticker)
    except Exception:
        names = []
    if names:
        why = (f"the {res['form']} has no named competitors" if res else "no 10-K found")
        return names, f"Yahoo Finance 'people also watch' ({why}; check these)", res
    return [], "none found", res
