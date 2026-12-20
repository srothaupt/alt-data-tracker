"""Alt Data Tracker: type a ticker, get alternative data in tabs, download as Excel.

Run it with:   streamlit run app.py
"""
from datetime import date
from urllib.parse import quote_plus, urlparse

import altair as alt
import pandas as pd
import requests
import streamlit as st

from excel_export import build_workbook
from scrapers import apps as ap, channel_checks as cc, company, competitors as cp, extra_sources as xs, glassdoor as gd
from scrapers import job_postings as jp, presence as pr, search_interest as si, social as so

st.set_page_config(page_title="Alt Data Tracker", page_icon="📈", layout="wide")

# Fixed series colors (validated colorblind-safe palette), always in this order.
SERIES_COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#7a5af8"]


# ------------------------------------------------------------------ cached scrapers
# Results are remembered for 6 hours so re-running the same ticker is instant
# and we don't hammer the websites.
@st.cache_data(ttl=6 * 3600, show_spinner=False)
def get_profile(ticker):
    return company.company_profile(ticker)


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def get_price(ticker):
    return company.price_history(ticker)


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def get_trends(terms, geo):
    return si.google_trends(list(terms), geo=geo)


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def get_wiki(name):
    article = si.wikipedia_article(name)
    if not article:
        return None, pd.Series(dtype=float)
    return article, si.wikipedia_pageviews(article)


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def get_jobs(names, careers_url, use_linkedin):
    frames, log = [], []
    session = jp.make_session()
    if careers_url:
        try:
            df = jp.from_careers_url(careers_url, session)
            if df is not None and len(df):
                frames.append(df)
                log.append(f"Careers page: {len(df)} postings")
            else:
                log.append("Careers page: no postings returned")
        except Exception as e:
            log.append(f"Careers page: {e}")
    ats, ats_log = jp.find_ats_jobs(list(names), session)
    frames.append(ats)
    log += ats_log or ["No Greenhouse / Lever / Ashby / SmartRecruiters board found by name"]
    if use_linkedin:
        for n in names:
            try:
                li = jp.linkedin(n, session=session)
                log.append(f"LinkedIn '{n}': {len(li)} postings")
                frames.append(li)
            except Exception as e:
                log.append(f"LinkedIn '{n}': error {e}")
    allj = pd.concat([f for f in frames if f is not None and len(f)], ignore_index=True) if any(
        f is not None and len(f) for f in frames) else jp._rows([])
    return jp.dedupe(allj), log


def get_api_key():
    """Anthropic key from the sidebar box, Streamlit secrets or the environment ('' if none)."""
    if st.session_state.get("api_key"):
        return st.session_state["api_key"]
    try:
        return st.secrets.get("ANTHROPIC_API_KEY", "")
    except Exception:  # no secrets file
        return ""


# ---- competitors, social, apps, Glassdoor (cached the same way)
@st.cache_data(ttl=6 * 3600, show_spinner=False)
def get_competitors(ticker, profile_items, use_claude):
    return cp.find_competitors(ticker, dict(profile_items), get_api_key() if use_claude else "")


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def get_presence(name, website):
    return pr.find_presence(name, website)


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def get_social(accounts_items):
    return so.social_table({c: dict(a) for c, a in accounts_items})


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def get_apps(presence_items):
    return ap.app_table({c: {"search names": list(n), "ios_ids": list(i), "play_ids": list(p)}
                         for c, n, i, p in presence_items})


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def get_app_reviews(store, app_id):
    s = jp.make_session()
    return ap.ios_recent_reviews(app_id, s) if store == "Apple App Store" else ap.play_recent_reviews(app_id)


def get_glassdoor(name, url="", pages=5):
    """Live Glassdoor scrape. Returns the result dict, or {'error': message}. Errors aren't cached."""
    try:
        return _glassdoor_cached(name, url, pages)
    except gd.GlassdoorBlocked as e:
        return {"error": str(e)}
    except requests.RequestException as e:
        return {"error": f"Couldn't reach Glassdoor ({type(e).__name__})."}
    except Exception as e:
        return {"error": f"Something went wrong ({type(e).__name__}: {e})."}


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def _glassdoor_cached(name, url, pages):
    return gd.scrape(name, url, pages)


def compare_names():
    """Company first, then the competitors currently in the box (max 5 so scrapes stay quick)."""
    first = st.session_state.get("names", [st.session_state["profile"]["Short name"]])[0]
    comps = [c for c in cc.clean_names(st.session_state.get("comp_text")) if c.lower() != first.lower()]
    return [first] + comps[:5]


def build_presences(names, status=None):
    """Website, social accounts and app links for each name, keyed by name."""
    profile = st.session_state["profile"]
    out = {}
    for i, n in enumerate(names):
        if status:
            status(f"Finding {n}'s website, social accounts and apps…")
        site = profile.get("Website", "") if i == 0 else ""
        out[n] = get_presence(n, site)
    st.session_state["presence"] = out
    return out


def run_social(names, presences, overrides=None):
    accounts = {}
    for n in names:
        acc = dict(presences[n]["accounts"])
        acc.update({p: h for p, h in (overrides or {}).get(n, {}).items() if h is not None})
        accounts[n] = {p: acc.get(p, "") for p in pr.PLATFORMS}
        if not accounts[n]["LinkedIn"]:
            accounts[n]["LinkedIn"] = pr.guess_linkedin(n)  # checked against the page's company name
    raw = get_social(tuple((c, tuple(a.items())) for c, a in accounts.items()))
    for n, acc in accounts.items():  # show the guessed LinkedIn page only if it was confirmed
        if acc["LinkedIn"].startswith("~"):
            hit = raw[(raw["Company"] == n) & (raw["Platform"] == "LinkedIn") & raw["Status"].str.startswith("Scraped")]
            acc["LinkedIn"] = hit["Account"].iloc[0] if len(hit) else ""
    st.session_state["social_accounts"] = accounts
    st.session_state["social_raw"] = raw
    st.session_state.pop("social_editor", None)


def run_apps(names, presences, extra_links=""):
    items = []
    for i, n in enumerate(names):
        p = presences[n]
        ios, play = list(p["ios_ids"]), list(p["play_ids"])
        if i == 0 and extra_links:
            _, ios2, play2 = pr.links_from_html(" ".join(f'href="{u}"' for u in split_list(extra_links)))
            ios, play = ios2 + ios, play2 + play
        brand = [n] + ([w for w in st.session_state.get("names", [])[1:]] if i == 0 else [])
        items.append((n, tuple(dict.fromkeys(brand)), tuple(ios), tuple(play)))
    st.session_state["apps"] = get_apps(tuple(items))


def run_glassdoor(names, url="", compare=True):
    st.session_state["gd"] = get_glassdoor(names[0], url)
    st.session_state.pop("gd_claude", None)
    if compare:
        rows = []
        for n in names[1:]:
            res = get_glassdoor(n, "", 1)
            rows.append(gd.compare_row(n, res) if "error" not in res else {"Company": n, "Status": res["error"]})
        st.session_state["gd_compare_rows"] = rows


def reset_state():
    """Forget the previous ticker's results, but keep the API key for this session."""
    key = st.session_state.get("api_key")
    st.session_state.clear()
    if key:
        st.session_state["api_key"] = key


def split_list(text):
    return [x.strip() for x in (text or "").split(",") if x.strip()]


# ------------------------------------------------------------------ sidebar inputs
with st.sidebar:
    st.title("📈 Alt Data Tracker")
    with st.form("inputs"):
        ticker = st.text_input("Ticker", value="MBGL", help="e.g. AAPL, CARG, MBGL").strip().upper()
        brands = st.text_input(
            "Brand / subsidiary names (optional)",
            placeholder="e.g. CARFAX, AutoCheck",
            help="Comma separated. Used for job searches and as search terms. "
                 "Useful when the brand people know differs from the company name.",
        )
        extra_terms = st.text_input(
            "Extra search-interest terms (optional)",
            placeholder="e.g. used cars, cargurus",
            help="Comma separated. Google Trends compares up to 5 terms at once.",
        )
        geo = st.selectbox("Search region", ["US", "Worldwide"], index=0)
        careers_url = st.text_input(
            "Careers page URL (optional)",
            placeholder="https://company.wd5.myworkdayjobs.com/External",
            help="Paste the company's job board link if it uses Workday, Greenhouse, Lever, Ashby "
                 "or SmartRecruiters. Otherwise leave blank.",
        )
        use_linkedin = st.checkbox("Search LinkedIn jobs", value=True)
        use_wiki = st.checkbox("Wikipedia page views", value=True)
        competitors_in = st.text_input(
            "Competitors (optional)", placeholder="e.g. Autotrader, Cars.com, TrueCar",
            help="Comma separated. Leave blank and the app reads the competitors named in the latest 10-K.")
        st.caption("Company vs. competitors")
        use_social = st.checkbox("Social media", value=True)
        use_apps = st.checkbox("Apps", value=True)
        use_gd = st.checkbox("Glassdoor", value=True)
        gd_url = st.text_input("Glassdoor reviews link (optional)",
                               placeholder="https://www.glassdoor.com/Reviews/...-Reviews-E123.htm",
                               help="Only needed if the app picks the wrong company on Glassdoor.")
        run = st.form_submit_button("Scrape", type="primary", width="stretch")

if run and ticker:
    reset_state()
    st.session_state["ticker"] = ticker
    with st.status(f"Scraping {ticker}…", expanded=True) as status:
        st.write("Looking up the company…")
        profile = get_profile(ticker)
        if not (profile.get("Name") or profile.get("Legal name (SEC)")):
            status.update(label=f"Couldn't find ticker {ticker}", state="error", expanded=True)
            reset_state()
            st.error(f"No company found for **{ticker}**. Check the spelling (US tickers, e.g. AAPL).")
            st.stop()
        st.session_state["profile"] = profile
        st.session_state["price"] = get_price(ticker)

        name = profile["Short name"]
        brand_list = split_list(brands)
        terms = list(dict.fromkeys(brand_list + [name] + split_list(extra_terms)))[:5]
        st.session_state["terms"] = terms

        st.write(f"Google Trends for: {', '.join(terms)}…")
        try:
            raw = get_trends(tuple(terms), "" if geo == "Worldwide" else geo)
            st.session_state["trends_raw"] = raw
            st.session_state["trends_source"] = f"Google Trends, {geo} web search (scraped {date.today()})"
        except si.TrendsBlocked:
            st.session_state["trends_error"] = "blocked"
        except Exception as e:
            st.session_state["trends_error"] = str(e)

        if use_wiki:
            st.write("Wikipedia page views…")
            wiki = {}
            for n in (brand_list + [name])[:3]:
                try:
                    article, views = get_wiki(n)
                    if article and len(views) and article not in wiki:
                        wiki[article] = views
                except Exception:
                    pass
            if wiki:
                st.session_state["wiki"] = pd.DataFrame(wiki)

        st.write("Job postings (career sites + LinkedIn)…")
        names = tuple(dict.fromkeys(brand_list + [name]))
        st.session_state["names"] = list(names)
        jobs, log = get_jobs(names, careers_url.strip(), use_linkedin)
        st.session_state["jobs"] = jobs
        st.session_state["jobs_log"] = log

        # Competitors: the user's list, or the latest 10-K's competition section
        if split_list(competitors_in):
            st.session_state["comp_text"] = ", ".join(split_list(competitors_in))
            st.session_state["comp_source"] = "you"
        else:
            st.write("Reading competitors from the latest 10-K…")
            comps, src, details = get_competitors(
                ticker, tuple((k, v) for k, v in profile.items() if isinstance(v, (str, int, float))),
                bool(get_api_key()))
            st.session_state["comp_text"] = ", ".join(comps)
            st.session_state["comp_source"] = src
            st.session_state["comp_details"] = details
        st.session_state["gd_url"] = gd_url.strip()
        if use_social or use_apps or use_gd:
            cnames = compare_names()
            pres = build_presences(cnames, st.write)
            if use_social:
                st.write("Social media followers and engagement…")
                run_social(cnames, pres)
            if use_apps:
                st.write("App store downloads and ratings…")
                run_apps(cnames, pres)
            if use_gd:
                st.write("Glassdoor reviews…")
                run_glassdoor(cnames, gd_url.strip())
        status.update(label=f"Done scraping {ticker}", state="complete", expanded=False)

if "ticker" not in st.session_state:
    st.header("Alternative data for any ticker")
    st.markdown(
        "Type a **ticker** in the sidebar and press **Scrape**.\n\n"
        "You'll get tabs for **search interest** (Google Trends and Wikipedia) and "
        "**job postings** (company career sites and LinkedIn), **social media**, **apps** and **Glassdoor** "
        "compared with competitors (read from the latest 10-K if you don't list them), plus a one-click "
        "**Excel download**.\n\n"
        "Tip: if the company is better known by a brand name (MBGL → CARFAX), add it under "
        "*Brand / subsidiary names*."
    )
    st.stop()

# ------------------------------------------------------------------ results
ticker = st.session_state["ticker"]
profile = st.session_state["profile"]
# Values Claude suggested last run fill the competitor/customer boxes (must happen before they're drawn)
for pending, target in (("pending_comps", "comp_text"), ("pending_cust", "cust_text")):
    if pending in st.session_state:
        st.session_state[target] = st.session_state.pop(pending)
name = profile.get("Name") or profile["Short name"]
st.header(f"{name} ({ticker})")

# One competitor list shared by the Social media, Apps, Glassdoor and Channel checks tabs
cbox, cinfo = st.columns([3, 2])
with cbox:
    st.text_input("Competitors to compare against (comma separated)", key="comp_text",
                  placeholder="e.g. Autotrader, Cars.com, TrueCar",
                  help="Brand names work best. Private companies are fine. After editing, press the "
                       "'Re-run' button on the Social media, Apps or Glassdoor tab.")
with cinfo:
    src = st.session_state.get("comp_source")
    det = st.session_state.get("comp_details")
    if src == "you":
        st.caption("Competitors: from your list.")
    elif src:
        st.caption(f"Competitors found automatically from: **{src}**. Check them and edit if needed.")
    if det and det.get("excerpt"):
        with st.popover("Show the filing's competition section"):
            st.markdown(f"[{det['form']} filed {det['filed']}]({det['url']})")
            st.text(det["excerpt"][:4000])

tab_over, tab_search, tab_jobs, tab_wiki, tab_social, tab_apps, tab_gd, tab_more, tab_dl = st.tabs(
    ["Overview", "Search interest", "Job postings", "Wikipedia views", "Social media", "Apps", "Glassdoor",
     "Suggested scrapes", "Download Excel"],
    key="active_tab",
    on_change="rerun",  # remembers which tab you're on, e.g. after uploading a file
)

# ---- Overview
with tab_over:
    facts = {k: profile[k] for k in ["Sector", "Industry", "Headquarters", "Full-time employees",
                                      "Market cap", "Website"] if profile.get(k)}
    if facts.get("Market cap"):
        facts["Market cap"] = f"${facts['Market cap'] / 1e9:,.1f}B"
    if isinstance(facts.get("Full-time employees"), int):
        facts["Full-time employees"] = f"{facts['Full-time employees']:,}"
    st.markdown("  \n".join(f"**{k}:** {v}" for k, v in facts.items()) or "No company profile found.")
    if profile.get("Business summary"):
        with st.expander("Business summary"):
            st.write(profile["Business summary"])
    price = st.session_state.get("price")
    if price is not None and not price.empty:
        st.subheader("Monthly share price")
        st.line_chart(price.set_index("Month")["Close"], color=SERIES_COLORS[0], y_label="Adjusted close ($)")
    else:
        st.info("No price history found (new listing or Yahoo Finance unavailable).")

# ---- Search interest
with tab_search:
    st.caption(
        "Google Trends index (0–100): 100 is the busiest week for any term in this query. "
        "Terms are only comparable within the same query."
    )
    if "trends_raw" not in st.session_state:
        if st.session_state.get("trends_error") == "blocked":
            st.warning(
                "Google Trends blocked the automatic request (it limits traffic from cloud servers). "
                "You can grab the same data by hand in about 30 seconds:"
            )
        else:
            st.warning(f"Google Trends didn't return data: {st.session_state.get('trends_error', 'unknown error')}")
        terms = st.session_state.get("terms", [])
        q = ",".join(t.replace(" ", "%20") for t in terms)
        geo_q = "" if geo == "Worldwide" else f"&geo={geo}"
        st.markdown(
            f"1. Open [Google Trends for these terms](https://trends.google.com/trends/explore?date=today%205-y{geo_q}&q={q})\n"
            "2. On the *Interest over time* chart, click the **download arrow** (CSV)\n"
            "3. Upload that file here:"
        )
        up = st.file_uploader("Google Trends CSV (multiTimeline.csv)", type="csv")
        if up is not None:
            try:
                st.session_state["trends_raw"] = si.parse_trends_csv(up.getvalue())
                st.session_state["trends_source"] = f"Google Trends, {geo} web search (manual CSV, {date.today()})"
            except Exception as e:
                st.error(f"Couldn't read that file: {e}")
    if "trends_raw" in st.session_state:
        monthly = si.to_monthly(st.session_state["trends_raw"])
        comp = si.period_comparison(monthly)
        st.session_state["trends_monthly"], st.session_state["trends_comp"] = monthly, comp
        st.subheader("Year-over-year comparison")
        pct_cols = [c for c in comp.columns if "Y/Y" in c]
        st.dataframe(comp.style.format({c: "{:+.1%}" for c in pct_cols}, na_rep="–", precision=1),
                     hide_index=True, width="stretch")
        st.subheader("Monthly average index")
        st.line_chart(monthly, color=SERIES_COLORS[: len(monthly.columns)], y_label="Index (0-100)")
        with st.expander("Monthly table"):
            st.dataframe(monthly, width="stretch")

# ---- Job postings
with tab_jobs:
    jobs = st.session_state.get("jobs", jp._rows([]))
    with st.expander("Where we looked"):
        for line in st.session_state.get("jobs_log", []):
            st.write("• " + line)
    if jobs.empty:
        st.warning(
            "No postings found. Try adding the brand name the company hires under, or paste the "
            "company's careers page link (Workday, Greenhouse, Lever, Ashby, SmartRecruiters) in the sidebar."
        )
    else:
        by_cat = jp.summary_by(jobs, "Category")
        by_loc = jp.summary_by(jobs, "Location")
        by_src = jp.summary_by(jobs.assign(Source=jobs["Source"].str.replace(r" \(.*\)$", "", regex=True)), "Source")
        st.session_state["jobs_summary"] = (by_cat, by_loc, by_src)
        c1, c2, c3 = st.columns(3)
        c1.metric("Open postings found", f"{len(jobs):,}")
        c2.metric("Categories", by_cat.shape[0])
        c3.metric("Locations", by_loc.shape[0])
        left, right = st.columns(2)
        with left:
            st.subheader("By category")
            chart = alt.Chart(by_cat).mark_bar(color=SERIES_COLORS[0], cornerRadiusEnd=4).encode(
                x=alt.X("Postings:Q", title="Open postings"),
                y=alt.Y("Category:N", sort="-x", title=None, axis=alt.Axis(labelLimit=220)),
                tooltip=["Category", "Postings", alt.Tooltip("% of total:Q", format=".0%")],
            )
            st.altair_chart(chart, width="stretch")
        with right:
            st.subheader("Top locations")
            st.dataframe(by_loc.head(15).style.format({"% of total": "{:.0%}"}), hide_index=True,
                         width="stretch")
        st.subheader("All postings")
        cat_filter = st.multiselect("Filter by category", by_cat["Category"].tolist())
        view = jobs[jobs["Category"].isin(cat_filter)] if cat_filter else jobs
        st.dataframe(view.sort_values(["Category", "Title"]), hide_index=True, width="stretch",
                     column_config={"URL": st.column_config.LinkColumn("Link", display_text="open")})
        st.caption("LinkedIn's public search shows a sample, not every job. Career-site counts are complete "
                   "for that site. Save the Excel each time you scrape to track hiring over time.")

# ---- Wikipedia
with tab_wiki:
    wiki = st.session_state.get("wiki")
    if wiki is None or wiki.empty:
        st.info("No Wikipedia data (turned off, no matching article, or Wikipedia was busy). Try again later.")
    else:
        st.caption("Monthly English Wikipedia page views by people (bots excluded). A free proxy for public interest.")
        wiki = wiki.sort_index()
        this_month = date.today().strftime("%Y-%m")
        wiki = wiki[wiki.index < this_month]
        st.session_state["wiki_comp"] = si.period_comparison(wiki)
        st.dataframe(st.session_state["wiki_comp"].style.format(
            {c: "{:+.1%}" for c in st.session_state["wiki_comp"].columns if "Y/Y" in c}, na_rep="–", precision=0),
            hide_index=True, width="stretch")
        st.line_chart(wiki, color=SERIES_COLORS[: len(wiki.columns)], y_label="Page views per month")


# ---- Social media, Apps, Glassdoor helpers
def highlight_bar(df, value_col, label_col, first, fmt=",.0f", title=None):
    """Horizontal bars with the company in blue and competitors in grey."""
    d = df[[label_col, value_col]].dropna().copy()
    d["who"] = d[label_col].eq(first).map({True: first, False: "Competitors"})
    return alt.Chart(d).mark_bar(cornerRadiusEnd=4).encode(
        x=alt.X(f"{value_col}:Q", title=value_col, axis=alt.Axis(format=fmt.lstrip(","))),
        y=alt.Y(f"{label_col}:N", sort="-x", title=None, axis=alt.Axis(labelLimit=220)),
        color=alt.Color("who:N", scale=alt.Scale(domain=[first, "Competitors"], range=[SERIES_COLORS[0], "#9c9c9c"]),
                        legend=None),
        tooltip=[label_col, alt.Tooltip(f"{value_col}:Q", format=fmt)],
    ).properties(height=36 * len(d) + 20, title=title or "")


def data_status(status):
    s = str(status or "")
    if s.startswith("Scraped"):
        return "Scraped"
    if s.startswith("Entered"):
        return "Entered by hand"
    if s.startswith("No "):
        return "No account / app found"
    return "Not available"


def comp_needs_rerun(names, key):
    """True if the competitor box changed since this tab last ran."""
    return st.session_state.get(f"{key}_names") not in (None, names)


# ---- Social media
with tab_social:
    cnames = compare_names()
    st.caption("Followers, posts and engagement on every platform the company and its competitors use. Numbers come "
               "from public profile pages. Platforms that hide numbers from logged-out visitors are marked "
               "**Not available**: open the link and type the number into the table (it's then marked *Entered by hand*).")
    acc = st.session_state.get("social_accounts")
    overrides = None
    if acc:
        with st.expander("Accounts used: fix a wrong handle or paste a profile link, then press Re-run"):
            acc_df = pd.DataFrame(acc).T.reindex(columns=pr.PLATFORMS)
            acc_df.index.name = "Company"
            acc_edit = st.data_editor(acc_df, key="acc_editor", width="stretch")
            found = {c: st.session_state.get("presence", {}).get(c, {}) for c in acc}
            st.caption("Found from links on each company's website and from Wikidata. Websites read: " + "; ".join(
                f"{c}: {p.get('Website') or 'not found'} ({p.get('Website status', '')})" for c, p in found.items()))
            overrides = {c: {p: pr.handle_from_text(p, v if isinstance(v, str) else "") for p, v in row.items()}
                         for c, row in acc_edit.iterrows()}
    changed = comp_needs_rerun(cnames, "social")
    label = "Scrape social media" if not acc else ("Re-run (competitors changed)" if changed else "Re-run social media")
    if st.button(label, type="primary" if (not acc or changed) else "secondary", key="social_go"):
        with st.spinner("Checking each platform (about 1 second per account)…"):
            run_social(cnames, build_presences(cnames), overrides)
            st.session_state["social_names"] = cnames
            st.session_state.pop("acc_editor", None)
        st.rerun()
    if acc and "social_names" not in st.session_state:
        st.session_state["social_names"] = cnames

    raw = st.session_state.get("social_raw")
    if raw is not None and not raw.empty:
        num_cols = ["Followers", "Posts", "Engagement", "Engagement rate", "Posts last 90 days"]
        st.subheader("Every account")
        edited = st.data_editor(
            raw, key="social_editor", hide_index=True, width="stretch",
            disabled=["Company", "Platform", "Account", "URL", "Engagement metric", "Status"],
            column_config={
                "URL": st.column_config.LinkColumn("Link", display_text="open"),
                "Followers": st.column_config.NumberColumn(format="localized"),
                "Posts": st.column_config.NumberColumn(format="localized"),
                "Engagement": st.column_config.NumberColumn(format="localized"),
                "Engagement rate": st.column_config.NumberColumn(format="percent",
                                                                 help="Engagement ÷ followers"),
            })
        # Mark rows the user typed numbers into
        diff = (edited[num_cols].fillna(-1) != raw[num_cols].fillna(-1)).any(axis=1)
        final = edited.copy()
        final.loc[diff, "Status"] = "Entered by hand"
        final["Data"] = final["Status"].map(data_status)
        st.session_state["social_final"] = final

        counts = final["Data"].value_counts()
        m1, m2, m3 = st.columns(3)
        m1.metric("Accounts scraped", int(counts.get("Scraped", 0)))
        m2.metric("Entered by hand", int(counts.get("Entered by hand", 0)))
        m3.metric("Not available", int(counts.get("Not available", 0)))

        summ = so.summary(final, cnames[0])
        st.session_state["social_summary"] = summ
        st.subheader("Followers: company vs. competitors")
        pct = [c for c in summ.columns if "%" in c]
        st.dataframe(summ.style.format({c: "{:.0%}" for c in pct}, na_rep="–", precision=0, thousands=","),
                     hide_index=True, width="stretch")
        st.caption("– means the account wasn't found or the platform hid the number. Totals only add up "
                   "platforms where a number is available, so compare like with like.")
        if summ["Total followers (where available)"].notna().any():
            st.altair_chart(highlight_bar(summ, "Total followers (where available)", "Company", cnames[0]),
                            width="stretch")
        eng = final.dropna(subset=["Engagement rate"])
        if not eng.empty:
            st.subheader("Engagement rate by platform")
            er = eng.pivot_table(index="Company", columns="Platform", values="Engagement rate", aggfunc="mean")
            er = er.reindex([c for c in cnames if c in er.index])
            st.session_state["social_engagement"] = er.reset_index()
            st.dataframe(er.style.format("{:.2%}", na_rep="–"), width="stretch")
            st.caption("LinkedIn and Instagram: average likes (+ comments) per recent post ÷ followers. "
                       "YouTube: average views per recent video ÷ subscribers. TikTok: lifetime likes per video ÷ "
                       "followers. Compare companies within one platform, not across platforms.")
    elif not acc:
        st.info("Social media wasn't scraped yet. Press **Scrape social media**.")

# ---- Apps
with tab_apps:
    cnames = compare_names()
    st.caption("Downloads, ratings and reviews for each company's apps on Google Play and the Apple App Store. "
               "Google Play shows downloads; Apple keeps downloads private, so iPhone apps show ratings only.")
    st.text_input("Company app links (optional)", key="app_links",
                  placeholder="Paste App Store / Google Play links if the app wasn't found, comma separated")
    have = st.session_state.get("apps")
    changed = comp_needs_rerun(cnames, "apps")
    label = "Scrape apps" if have is None else ("Re-run (competitors changed)" if changed else "Re-run apps")
    if st.button(label, type="primary" if (have is None or changed) else "secondary", key="apps_go"):
        with st.spinner("Looking up apps…"):
            run_apps(cnames, build_presences(cnames), st.session_state.get("app_links", ""))
            st.session_state["apps_names"] = cnames
        st.rerun()
    if have is not None and "apps_names" not in st.session_state:
        st.session_state["apps_names"] = cnames
    if have is not None:
        comp = ap.comparison(have, cnames[0])
        st.session_state["apps_comp"] = comp
        st.subheader("Company vs. competitors")
        st.dataframe(comp.style.format({"Share of ratings %": "{:.0%}", "iPhone rating": "{:.2f}",
                                        "Android rating": "{:.2f}"}, na_rep="–", precision=0, thousands=","),
                     hide_index=True, width="stretch")
        left, right = st.columns(2)
        if comp["Total ratings (both stores, all apps)"].notna().any():
            left.altair_chart(highlight_bar(comp, "Total ratings (both stores, all apps)", "Company", cnames[0],
                                            title="Ratings, both stores"), width="stretch")
        if comp["Android downloads (exact est.)"].notna().any():
            right.altair_chart(highlight_bar(comp, "Android downloads (exact est.)", "Company", cnames[0],
                                             title="Google Play downloads (top app)"), width="stretch")
        st.subheader("Every app found")
        show = have.assign(Data=have["Status"].map(data_status))
        st.dataframe(show, hide_index=True, width="stretch",
                     column_config={"URL": st.column_config.LinkColumn("Link", display_text="open")})
        st.caption("Google Play 'Downloads' is Google's public range (e.g. 10,000,000+); 'exact est.' is the "
                   "more precise number inside the Play page. Ratings = star ratings, Written reviews = ratings "
                   "with text. Save the Excel each time you scrape to track growth.")

        ok = have[have["Status"] == "Scraped"].dropna(subset=["App ID"])
        if not ok.empty:
            st.subheader("Recent reviews")
            opts = {f"{r['Company']}: {r['App']} ({r['Store']})": (r["Store"], r["App ID"], r["Company"], r["App"])
                    for r in ok.to_dict("records")}
            pick = st.selectbox("App", list(opts), key="app_pick")
            store, app_id, comp_name, app_name = opts[pick]
            try:
                rv = get_app_reviews(store, str(app_id))
            except Exception as e:
                rv = pd.DataFrame()
                st.warning(f"Couldn't load reviews ({type(e).__name__}).")
            if rv is not None and not rv.empty:
                bym = ap.reviews_by_month(rv)
                st.session_state["app_reviews"] = (pick, rv, bym)
                c1, c2 = st.columns(2)
                c1.metric(f"Avg rating, last {len(rv)} reviews", f"{rv['Rating'].mean():.2f}")
                c2.metric("1-2 star share", f"{(rv['Rating'] <= 2).mean():.0%}")
                st.line_chart(bym.set_index("Month")[["Avg rating"]], color=SERIES_COLORS[0], y_label="Avg stars")
                with st.expander(f"All {len(rv)} recent reviews"):
                    st.dataframe(rv, hide_index=True, width="stretch")
    else:
        st.info("Apps weren't scraped yet. Press **Scrape apps**.")

# ---- Glassdoor
with tab_gd:
    cnames = compare_names()
    st.caption("Employee reviews: how many there are, the average rating overall and in the 5 most recent pages "
               "(about 50 reviews), CEO approval, and the most common pros and complaints.")
    c1, c2 = st.columns([3, 1])
    gd_link = c1.text_input("Glassdoor reviews link (optional)", value=st.session_state.get("gd_url", ""),
                            key="gd_url_box", placeholder="https://www.glassdoor.com/Reviews/...-Reviews-E123.htm")
    gd_compare = c2.checkbox("Compare competitors", value=True, key="gd_compare_cb")
    have = st.session_state.get("gd")
    if st.button("Scrape Glassdoor" if have is None else "Re-run Glassdoor", key="gd_go",
                 type="primary" if have is None else "secondary"):
        with st.spinner("Reading Glassdoor (a few seconds per page)…"):
            st.session_state["gd_url"] = gd_link.strip()
            run_glassdoor(cnames, gd_link.strip(), gd_compare)
        st.rerun()

    res = st.session_state.get("gd")
    if res and "error" in res:
        search = f"https://www.glassdoor.com/Search/results.htm?keyword={quote_plus(cnames[0])}"
        st.warning(f"{res['error']} Glassdoor blocks most automated visitors, so this is common.")
        st.markdown(
            "**Get the same numbers in about 2 minutes:**\n"
            f"1. Open [{cnames[0]} on Glassdoor]({search}), click the company, then **Reviews**\n"
            "2. Sort by **Most recent**\n"
            "3. Save the page: **Ctrl+S** (Windows) or **Cmd+S** (Mac). Click **Next** and save again, for 5 pages\n"
            "4. Upload all the saved files here:")
    up = st.file_uploader("Saved Glassdoor review pages (.html)", type=["html", "htm"], accept_multiple_files=True,
                          key="gd_upload")
    if up:
        parsed = gd.from_uploads([(f.name, f.getvalue()) for f in up])
        if len(parsed["reviews"]) or parsed["ratings"]:
            parsed["source"] = f"{len(up)} saved page(s) you uploaded"
            res = st.session_state["gd"] = parsed
        else:
            st.error("Couldn't find review data in those files. Save the page while the reviews are showing.")

    if res and "error" not in res:
        hl = gd.headline(res)
        st.session_state["gd_headline"] = hl
        st.markdown(f"Source: {res.get('source') or 'Glassdoor, scraped ' + str(date.today())}"
                    + (f" · [open on Glassdoor]({res['url']})" if res.get("url") else ""))
        val = dict(zip(hl["Metric"], hl["Value"]))
        recent_key = next((k for k in val if k.startswith("Avg rating, last")), None)
        fmt = lambda v, f: "n/a" if v is None or (isinstance(v, float) and pd.isna(v)) else f.format(v)
        m = st.columns(4)
        m[0].metric("Reviews", fmt(val.get("Total reviews on Glassdoor"), "{:,}"))
        m[1].metric("Overall rating", fmt(val.get("Overall rating (all time, out of 5)"), "{:.1f} / 5"))
        m[2].metric("Recent avg rating", fmt(val.get(recent_key), "{:.2f} / 5"),
                    help=recent_key)
        m[3].metric("CEO approval", fmt(val.get("CEO approval %"), "{:.0%}"), help=val.get("CEO") or None)

        def show_val(metric, v):
            if v is None or (isinstance(v, float) and pd.isna(v)):
                return "n/a"
            if "%" in metric and isinstance(v, (int, float)):
                return f"{v:.0%}"
            if isinstance(v, float):
                return f"{v:.2f}"
            return f"{v:,}" if isinstance(v, int) else str(v)
        st.dataframe(hl.assign(Value=[show_val(a, b) for a, b in zip(hl["Metric"], hl["Value"])]),
                     hide_index=True, width="stretch")

        rv = res["reviews"]
        if rv is not None and len(rv):
            pros, cons = gd.themes(rv, "Pros"), gd.themes(rv, "Cons")
            st.session_state["gd_themes"] = (pros, cons)
            st.subheader(f"Top 3 pros and complaints (from {len(rv)} recent reviews)")
            l, r = st.columns(2)
            with l:
                st.markdown("**Pros**")
                st.dataframe(pros.style.format({"% of reviews": "{:.0%}"}), hide_index=True, width="stretch")
            with r:
                st.markdown("**Complaints**")
                st.dataframe(cons.style.format({"% of reviews": "{:.0%}"}), hide_index=True, width="stretch")
            st.caption("Counted by matching each review's pros and cons to themes (pay, management, work/life "
                       "balance, ...).")
            if get_api_key():
                if st.button("Summarize with Claude instead", key="gd_claude_go"):
                    with st.spinner("Asking Claude…"):
                        try:
                            st.session_state["gd_claude"] = gd.claude_themes(rv, cnames[0], get_api_key())
                        except Exception as e:
                            st.error(f"Couldn't get a summary from Claude: {e}")
                if st.session_state.get("gd_claude"):
                    cp_pros, cp_cons = st.session_state["gd_claude"]
                    l, r = st.columns(2)
                    l.markdown("**Pros (Claude)**")
                    l.dataframe(cp_pros, hide_index=True, width="stretch")
                    r.markdown("**Complaints (Claude)**")
                    r.dataframe(cp_cons, hide_index=True, width="stretch")
            else:
                st.caption("Add an Anthropic API key on the Suggested scrapes tab to have Claude write the themes.")
            mon = gd.monthly(rv)
            if len(mon) > 1:
                st.subheader("Recent reviews by month")
                st.bar_chart(mon.set_index("Month")["Avg rating"], color=SERIES_COLORS[0], y_label="Avg stars")
            with st.expander(f"All {len(rv)} recent reviews"):
                st.dataframe(rv, hide_index=True, width="stretch")

    rows = st.session_state.get("gd_compare_rows")
    if rows and res and "error" not in res:
        tbl = pd.DataFrame([gd.compare_row(cnames[0], res)] + rows)
        st.session_state["gd_compare"] = tbl
        st.subheader("Company vs. competitors")
        st.dataframe(tbl.style.format({"CEO approval %": "{:.0%}", "Recommend %": "{:.0%}"}, na_rep="–",
                                      precision=2), hide_index=True, width="stretch")
        st.caption("Competitors' 'recent' rating uses their first page of most-recent reviews only.")
    elif rows:
        st.session_state["gd_compare"] = pd.DataFrame(rows)
        with st.expander("Competitors on Glassdoor"):
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    if res is None:
        st.info("Glassdoor wasn't scraped yet. Press **Scrape Glassdoor**.")


# ---- Suggested scrapes
@st.cache_data(ttl=6 * 3600, show_spinner=False)
def _run_extra_cached(key, names, profile_items):
    return xs.SOURCE_BY_KEY[key].run(list(names), dict(profile_items))


def run_extra(key, names, profile_items):
    """Run one extra source. Returns the result dict, or {"error": message}. Errors aren't cached."""
    try:
        return _run_extra_cached(key, names, profile_items)
    except xs.SourceUnavailable as e:
        return {"error": str(e)}
    except requests.RequestException as e:
        host = urlparse(getattr(e.request, "url", "") or "").netloc or "the website"
        return {"error": f"Couldn't reach {host}. The site may be down or blocking requests; try again later."}
    except Exception as e:  # keep the app alive if a website changes its format
        return {"error": f"Something went wrong ({type(e).__name__}: {e})."}


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def get_similar(ticker):
    return cc.similar_tickers(ticker)


with tab_more:
    sub_channel, sub_sources = st.tabs(["Channel checks vs. competitors", "More data sources"])

with sub_channel:
    names = st.session_state.get("names", [profile["Short name"]])
    st.markdown(
        "Ideas like the MBGL Autotrader scrape: look at the company's **customers, suppliers and partners**, "
        "and measure it **against competitors**."
    )
    c1, c2 = st.columns(2)
    with c1:
        st.markdown("**Competitors:** " + (st.session_state.get("comp_text") or "none yet") +
                    "  \n*(edit them in the box at the top of the page)*")
        hints = get_similar(ticker)
        if hints:
            st.caption("Yahoo's 'people also watch' tickers (not always real competitors): " + ", ".join(hints))
    with c2:
        st.text_input("Who are the customers? (optional)", key="cust_text",
                      placeholder="e.g. car dealers, banks, insurers")

    st.subheader("Ideas")
    has_key = bool(get_api_key())
    with st.expander("✨ Tailored ideas from Claude" + ("" if has_key else " (needs an Anthropic API key)"),
                     expanded=not st.session_state.get("ai_plan")):
        st.caption("Claude reads the company profile and suggests specific channel checks for it, with exact "
                   "websites, sampling plans and competitor metrics. It costs a few cents per ticker on your own "
                   "Anthropic account.")
        if not has_key:
            st.text_input("Anthropic API key", type="password", key="api_key_box",
                          on_change=lambda: st.session_state.update(api_key=st.session_state["api_key_box"]),
                          help="Get one at console.anthropic.com. It's only kept for this browser session.")
        if st.button("Generate tailored ideas", type="primary"):
            with st.spinner("Asking Claude (about 30-60 seconds)…"):
                try:
                    plan = cc.ai_ideas(profile, names + cc.clean_names(st.session_state.get("comp_text")),
                                       api_key=get_api_key())
                    st.session_state["ai_plan"] = plan.model_dump()
                    if not st.session_state.get("comp_text"):
                        st.session_state["pending_comps"] = ", ".join(plan.competitors)
                    if not st.session_state.get("cust_text"):
                        st.session_state["pending_cust"] = plan.customers
                    st.rerun()
                except Exception as e:
                    st.error(f"Couldn't get ideas from Claude: {e}")

    plan = st.session_state.get("ai_plan")
    comps = cc.clean_names(st.session_state.get("comp_text"))
    if plan:
        st.caption(f"Customers: **{plan['customers']}** · Suggested competitors: **{', '.join(plan['competitors'])}**")
        ideas_df = pd.DataFrame(plan["ideas"])
        for idea in plan["ideas"]:
            with st.container(border=True):
                st.markdown(f"**{idea['title']}**  ·  {idea['relationship']}  ·  {idea['difficulty']}")
                st.markdown(f"*{idea['question']}*")
                st.markdown(f"**Data:** {idea['data_source']}  \n**How:** {idea['method']}  \n"
                            f"**Compare:** {idea['comparison']}  \n**Why it matters:** {idea['why_it_matters']}")
                if idea.get("builtin_check"):
                    st.caption(f"▶ Runnable below as '{cc.H2H[idea['builtin_check']][0]}'.")
        ideas_df = ideas_df.rename(columns=lambda c: c.replace("_", " ").capitalize())
    else:
        ideas_df = cc.playbook_ideas(names[0], comps, st.session_state.get("cust_text", ""))
        st.caption("Built-in playbook (free). Fill in competitors and customers above to tailor the wording.")
        for rel, group in ideas_df.groupby("Relationship", sort=False):
            st.markdown(f"**{rel}**")
            for row in group.itertuples():
                st.markdown(f"- **{row.Idea}:** {row._3}")
    st.session_state["ideas_df"] = ideas_df

    st.subheader("Run head-to-head checks")
    st.caption("Each check runs for the company and every competitor, so you get a comparison table.")
    flagged = {i["builtin_check"] for i in (plan or {}).get("ideas", []) if i.get("builtin_check")}
    default_on = flagged or {"news", "hiring"}
    picked_h2h = [k for k, (label, desc, _) in cc.H2H.items()
                  if st.checkbox(f"**{label}**: {desc}", value=k in default_on, key=f"h2h_{k}")]
    all_names = list(dict.fromkeys([names[0]] + comps))
    if len(all_names) < 2:
        st.info("Add at least one competitor above to run head-to-head checks.")
    elif st.button("Run head-to-head", type="primary", disabled=not picked_h2h):
        results = st.session_state.setdefault("h2h", {})
        bar = st.progress(0.0)
        for i, key in enumerate(picked_h2h):
            bar.progress(i / len(picked_h2h), text=f"{cc.H2H[key][0]}…")
            try:
                results[key] = cc.H2H[key][2](all_names)
            except si.TrendsBlocked:
                results[key] = "Google Trends blocked the request. Try again later or run the app on your laptop."
            except requests.RequestException as e:
                host = urlparse(getattr(e.request, "url", "") or "").netloc or "a website"
                results[key] = f"Couldn't reach {host}. Try again later."
            except Exception as e:
                results[key] = f"Something went wrong ({type(e).__name__}: {e})."
        bar.empty()

    h2h = st.session_state.get("h2h", {})
    tables = [r for r in h2h.values() if isinstance(r, pd.DataFrame)]
    for key, res in h2h.items():
        if isinstance(res, str):
            st.warning(f"{cc.H2H[key][0]}: {res}")
    if tables:
        combined = pd.concat(tables, axis=1)
        combined.index.name = "Company / brand"
        st.session_state["h2h_table"] = combined.reset_index()
        st.markdown("**Company vs. competitors**")
        share_cols = [c for c in combined.columns if c.startswith("Share")]
        st.dataframe(combined.style.format({c: "{:.0%}" for c in share_cols + [c for c in combined.columns if "change" in c]},
                                           na_rep="–", precision=1), width="stretch")
        for t in tables:
            if t.attrs.get("note"):
                st.caption(t.attrs["note"])
        for col in share_cols:
            d = combined[col].dropna().rename("value").reset_index()
            d["highlight"] = d["Company / brand"].eq(names[0]).map({True: names[0], False: "Competitors"})
            chart = alt.Chart(d).mark_bar(cornerRadiusEnd=4).encode(
                x=alt.X("value:Q", title=col, axis=alt.Axis(format="%")),
                y=alt.Y("Company / brand:N", sort="-x", title=None, axis=alt.Axis(labelLimit=220)),
                color=alt.Color("highlight:N", scale=alt.Scale(domain=[names[0], "Competitors"],
                                                               range=[SERIES_COLORS[0], "#9c9c9c"]), legend=None),
                tooltip=["Company / brand", alt.Tooltip("value:Q", title=col, format=".0%")],
            ).properties(height=40 * len(d) + 20, title=col)
            st.altair_chart(chart, width="stretch")

with sub_sources:
    names = st.session_state.get("names", [profile["Short name"]])
    st.markdown(
        f"Based on **{profile.get('Industry') or profile.get('Sector') or 'this company'}**, here are more "
        "free data sources worth scraping. Tick the ones you want and press **Run selected scrapes**."
    )
    sugg = xs.suggest(profile)
    picked = []
    for row in sugg.to_dict("records"):
        badge = {"High": "🟢", "Medium": "🟡", "Low": "⚪"}[row["Fit"]]
        if st.checkbox(f"{badge} **{row['Source']}** ({row['Fit']} fit)", value=row["Fit"] == "High",
                       key=f"pick_{row['key']}"):
            picked.append(row["key"])
        st.caption(f"{row['What it collects']} {row['Why it matters']} *{row['Why suggested']}*")
    search_names = st.text_input("Names to search for", value=", ".join(names),
                                 help="Comma separated. Company and brand names work best.")
    if st.button("Run selected scrapes", type="primary", disabled=not picked):
        results = st.session_state.setdefault("extra_results", {})
        bar = st.progress(0.0)
        for i, key in enumerate(picked):
            bar.progress(i / len(picked), text=f"Scraping {xs.SOURCE_BY_KEY[key].name}…")
            results[key] = run_extra(key, tuple(split_list(search_names) or names),
                                     tuple((k, v) for k, v in profile.items() if isinstance(v, (str, int, float))))
        bar.empty()

    for key, res in st.session_state.get("extra_results", {}).items():
        src = xs.SOURCE_BY_KEY[key]
        st.divider()
        st.subheader(src.name)
        if "error" in res:
            st.warning(res["error"])
            continue
        if res.get("note"):
            st.caption(res["note"])
        if res.get("chart") is not None:
            title, cdf = res["chart"]
            if cdf is not None and not cdf.empty:
                st.markdown(f"**{title}**")
                st.line_chart(cdf, color=SERIES_COLORS[: len(cdf.columns)])
        for i, (tname, tdf) in enumerate(res["tables"].items()):
            with st.expander(f"{tname} ({len(tdf):,} rows)", expanded=i == 0):
                cfg = {"URL": st.column_config.LinkColumn("Link", display_text="open")} if "URL" in tdf.columns else {}
                cfg.update({c: st.column_config.NumberColumn(format="percent") for c in tdf.columns
                            if str(c).lower().startswith("change") and pd.api.types.is_numeric_dtype(tdf[c])})
                st.dataframe(tdf, hide_index=True, width="stretch", column_config=cfg)

    ideas = xs.custom_ideas(profile)
    if ideas:
        st.divider()
        st.subheader("More ideas (need a custom scraper)")
        st.caption("These depend on one specific website, so they aren't one-click yet. Ask Claude to build any of them.")
        for idea in ideas:
            st.markdown(f"- {idea}")

# ---- Download
with tab_dl:
    trends = None
    if "trends_monthly" in st.session_state:
        trends = {"monthly": st.session_state["trends_monthly"], "comparison": st.session_state["trends_comp"],
                  "source": st.session_state.get("trends_source", "Google Trends")}
    wiki_block = None
    if st.session_state.get("wiki") is not None and "wiki_comp" in st.session_state:
        w = st.session_state["wiki"].sort_index()
        wiki_block = {"monthly": w[w.index < date.today().strftime("%Y-%m")], "comparison": st.session_state["wiki_comp"]}
    jobs_block = None
    if "jobs_summary" in st.session_state:
        by_cat, by_loc, by_src = st.session_state["jobs_summary"]
        jobs_block = {"postings": st.session_state["jobs"], "by_category": by_cat, "by_location": by_loc,
                      "by_source": by_src}
    extras = [(xs.SOURCE_BY_KEY[k].name, r) for k, r in st.session_state.get("extra_results", {}).items()
              if "error" not in r]
    channel = {"ideas": st.session_state.get("ideas_df"), "comparison": st.session_state.get("h2h_table")}
    ss = st.session_state
    det = ss.get("comp_details") or {}
    comp_block = {"names": cc.clean_names(ss.get("comp_text")),
                  "source": "your list" if ss.get("comp_source") == "you" else ss.get("comp_source", ""),
                  "excerpt": det.get("excerpt", ""), "url": det.get("url", "")}
    social_block = None
    if ss.get("social_final") is not None:
        social_block = {"summary": ss.get("social_summary"), "engagement": ss.get("social_engagement"),
                        "detail": ss["social_final"]}
    apps_block = None
    if ss.get("apps") is not None:
        apps_block = {"comparison": ss.get("apps_comp"),
                      "apps": ss["apps"].assign(Data=ss["apps"]["Status"].map(data_status)),
                      "reviews": ss.get("app_reviews")}
    gd_block = None
    gd_res = ss.get("gd")
    if gd_res and "error" not in gd_res and ss.get("gd_headline") is not None:
        pros, cons = ss.get("gd_themes", (None, None))
        gd_block = {"source": gd_res.get("source") or f"Glassdoor, scraped {date.today()} ({gd_res.get('url', '')})",
                    "headline": ss["gd_headline"], "pros": pros, "cons": cons, "claude": ss.get("gd_claude"),
                    "compare": ss.get("gd_compare"), "monthly": gd.monthly(gd_res["reviews"]),
                    "reviews": gd_res["reviews"]}
    elif ss.get("gd_compare") is not None:
        gd_block = {"source": "Glassdoor (company page blocked; competitors only)", "compare": ss["gd_compare"]}
    xlsx = build_workbook(ticker, profile, ss.get("price"), trends, wiki_block, jobs_block, extras, channel,
                          competitors=comp_block, social=social_block, apps=apps_block, glassdoor=gd_block)
    st.write("Everything on the other tabs, in one workbook laid out like the MBGL example.")
    st.download_button("⬇️ Download Excel", xlsx, file_name=f"{ticker}_alt_data_{date.today()}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", type="primary")
