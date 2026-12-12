"""Alt Data Tracker: type a ticker, get alternative data in tabs, download as Excel.

Run it with:   streamlit run app.py
"""
from datetime import date
from urllib.parse import urlparse

import altair as alt
import pandas as pd
import requests
import streamlit as st

from excel_export import build_workbook
from scrapers import company, extra_sources as xs, job_postings as jp, search_interest as si

st.set_page_config(page_title="Alt Data Tracker", page_icon="📈", layout="wide")

# Fixed series colors (validated colorblind-safe palette), always in this order.
SERIES_COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac"]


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
        run = st.form_submit_button("Scrape", type="primary", width="stretch")

if run and ticker:
    st.session_state.clear()
    st.session_state["ticker"] = ticker
    with st.status(f"Scraping {ticker}…", expanded=True) as status:
        st.write("Looking up the company…")
        profile = get_profile(ticker)
        if not (profile.get("Name") or profile.get("Legal name (SEC)")):
            status.update(label=f"Couldn't find ticker {ticker}", state="error", expanded=True)
            st.session_state.clear()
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
        status.update(label=f"Done scraping {ticker}", state="complete", expanded=False)

if "ticker" not in st.session_state:
    st.header("Alternative data for any ticker")
    st.markdown(
        "Type a **ticker** in the sidebar and press **Scrape**.\n\n"
        "You'll get tabs for **search interest** (Google Trends and Wikipedia) and "
        "**job postings** (company career sites and LinkedIn), plus a one-click **Excel download**.\n\n"
        "Tip: if the company is better known by a brand name (MBGL → CARFAX), add it under "
        "*Brand / subsidiary names*."
    )
    st.stop()

# ------------------------------------------------------------------ results
ticker = st.session_state["ticker"]
profile = st.session_state["profile"]
name = profile.get("Name") or profile["Short name"]
st.header(f"{name} ({ticker})")

tab_over, tab_search, tab_jobs, tab_wiki, tab_more, tab_dl = st.tabs(
    ["Overview", "Search interest", "Job postings", "Wikipedia views", "Suggested scrapes", "Download Excel"],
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


with tab_more:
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
                cfg = {"URL": st.column_config.LinkColumn("Link", display_text="open")} if "URL" in tdf.columns else None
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
    xlsx = build_workbook(ticker, profile, st.session_state.get("price"), trends, wiki_block, jobs_block, extras)
    st.write("Everything on the other tabs, in one workbook laid out like the MBGL example.")
    st.download_button("⬇️ Download Excel", xlsx, file_name=f"{ticker}_alt_data_{date.today()}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", type="primary")
