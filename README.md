# Alt Data Tracker

Type a stock ticker, get alternative data for a stock pitch, download it all as Excel.

**What it pulls**

| Tab | Source | Notes |
|---|---|---|
| Overview | SEC + Yahoo Finance | Company profile and 5 years of monthly share price |
| Search interest | Google Trends | Up to 5 terms (company + brands + your extra terms). Year-over-year comparisons for the last 3 months, year to date and last 12 months, plus the monthly index |
| Job postings | Company career site + LinkedIn | Career sites on Greenhouse, Lever, Ashby and SmartRecruiters are found automatically. Workday sites work if you paste the careers link. LinkedIn's public search adds a sample of roles |
| Wikipedia views | Wikipedia | Monthly page views, a free backup measure of public interest |
| Social media | Public profile pages | Followers, posts and engagement on each platform (LinkedIn, YouTube, TikTok, Instagram, Facebook, X, Pinterest, Threads) for the company vs. competitors. Every number is marked *Scraped*, *Entered by hand* or *Not available* |
| Apps | Google Play + Apple App Store | Downloads (Google Play only; Apple doesn't publish them), star ratings, rating and review counts, recent reviews by month, company vs. competitors |
| Glassdoor | Glassdoor | Review count, overall rating, average rating of the 5 most recent pages, CEO approval, top 3 pros and complaints, competitor ratings. If Glassdoor blocks the app, save the pages in your browser and upload them |
| Suggested scrapes → Channel checks | Your competitor list (+ Claude, optional) | MBGL-style ideas about customers, suppliers and partners, plus head-to-head checks (share of search, share of news, hiring, customer hiring mentions, App Store, CFPB) for the company vs. each competitor |
| Suggested scrapes → More data sources | 11 free sources (below) | Suggests sources that fit the company's industry. Tick the ones you want and run them |
| Download Excel | All of the above | Same layout as the MBGL example workbook, plus one sheet per suggested scrape you ran |

**Suggested scrapes available:** news headlines (Google News), SEC filings and insider activity,
App Store ratings and reviews, Reddit mentions, Hacker News buzz, CFPB consumer complaints,
FDA recalls and adverse events, federal contracts (USAspending.gov), lobbying spend (U.S. Senate),
crypto prices and activity (Coinbase, alternative.me Fear & Greed, mempool.space hashrate, DefiLlama TVL, with the
stock's correlation and beta to Bitcoin) and currency moves vs. the dollar (European Central Bank).
The last two come from the free, no-key APIs listed at github.com/nekt0/free-trading-apis.
The tab also lists ideas that need a custom scraper for one website (store counts, prices, listings).
To add your own source, see the top of `scrapers/extra_sources.py`.

## Run it on your computer (recommended)

You need Python 3.10 or newer ([python.org/downloads](https://www.python.org/downloads/)).

1. Unzip this folder somewhere, e.g. your Desktop.
2. Open a terminal **in this folder**
   - Mac: right-click the folder in Finder, then *New Terminal at Folder*
   - Windows: open the folder, click the address bar, type `cmd`, press Enter
3. Install the packages (only the first time):
   ```
   pip install -r requirements.txt
   ```
   (On a Mac, if `pip` isn't found, use `pip3`.)
4. Start the app:
   ```
   streamlit run app.py
   ```
   (or `python -m streamlit run app.py`). It opens in your browser at http://localhost:8501.
5. Stop it with `Ctrl + C` in the terminal.

## Tips

- **Brand names matter.** If people know the company by a brand (MBGL → CARFAX), put that in
  *Brand / subsidiary names*. It's used for job searches and as a search term.
- **Google Trends blocked?** Google limits automated requests, especially from cloud servers.
  The app then shows a link to the exact Google Trends page: click the download arrow on the
  *Interest over time* chart and upload the CSV. Everything else works the same.
- **No jobs found?** Find the company's careers page. If its link contains `myworkdayjobs.com`,
  `greenhouse.io`, `lever.co`, `ashbyhq.com` or `smartrecruiters.com`, paste it in *Careers page URL*.
- **Track hiring over time** by saving the Excel each time you scrape (the file name has the date).
- Results are cached for 6 hours, so re-running the same ticker is instant.

## Competitors

The box at the top of the results is shared by the Social media, Apps, Glassdoor and Channel checks tabs.
If you don't type competitors in the sidebar, the app reads the **Competition** section of the latest 10-K
(or the IPO / merger prospectus for a newly listed company like MBGL) and pulls out the names it lists.
Click *Show the filing's competition section* to check them. With an Anthropic API key, Claude reads the section
instead, which is more accurate. If the filing names nobody, it falls back to Yahoo Finance's "people also watch".

## What gets blocked, and what to do

Big social networks and Glassdoor limit logged-out visitors, and they block cloud servers more than laptops,
so run the app on your own computer for the best results.

- **Social media:** LinkedIn and YouTube usually work. TikTok, Instagram and Facebook often block. X, Pinterest
  and Threads need a login. Blocked rows say so; click the link, read the number, and type it into the table.
  It's then marked *Entered by hand* in the app and in Excel. If an account is wrong or missing, fix it in
  *Accounts used* and press **Re-run**.
- **Apps:** if an app isn't found, paste its App Store / Google Play link in *Company app links*.
- **Glassdoor:** if it's blocked, open the company's reviews on Glassdoor, sort by *Most recent*, save each of
  the first 5 pages (Ctrl+S / Cmd+S) and upload the files on the Glassdoor tab. You can also paste the company's
  Glassdoor reviews link in the sidebar if it picked the wrong company.

## Tailored ideas from Claude (optional)

The Channel checks tab has a built-in playbook of ideas that's free. For ideas written for the
specific company (exact websites, sampling plans and competitor metrics), click **Generate tailored ideas**.
That needs an Anthropic API key from [console.anthropic.com](https://console.anthropic.com) and costs a few
cents per ticker. Paste the key in the box in the app; it's only kept for your browser session.
On your own computer you can instead run `ant auth login` or set the `ANTHROPIC_API_KEY` environment variable.
Don't put your key in the Streamlit Cloud *Secrets* of a public app, because anyone using the app would spend
your credits.

## Put it online (Streamlit Community Cloud, free)

1. Create a GitHub repository and upload these files (keep the `scrapers` and `.streamlit` folders).
2. Go to [share.streamlit.io](https://share.streamlit.io), sign in with GitHub, click **Create app**,
   pick the repository, branch `main`, main file `app.py`, and **Deploy**.

Note: Google Trends usually blocks Streamlit Cloud's servers, so online you'll mostly use the
CSV upload for search interest. Running locally usually gets Trends automatically.

## Files

```
app.py               the Streamlit app (tabs, charts, download button)
excel_export.py      builds the Excel workbook
scrapers/
  company.py         ticker -> company name, profile, share price
  search_interest.py Google Trends, Trends CSV upload, Wikipedia page views
  job_postings.py    career sites, LinkedIn, job categories
  channel_checks.py  competitor head-to-heads, the idea playbook, and Claude-generated ideas
  competitors.py     competitors from the 10-K's Competition section (or Yahoo as a fallback)
  presence.py        each company's website, social accounts and app links
  social.py          followers / posts / engagement per platform
  apps.py            Google Play and App Store downloads, ratings and reviews
  glassdoor.py       Glassdoor ratings, CEO approval, pros and complaints (live or from saved pages)
  extra_sources.py   suggested scrapes: the list of sources, the suggestion rules, one scraper per source
  market_apis.py     crypto and currency data from free market APIs (Coinbase, ECB, mempool.space, DefiLlama)
requirements.txt     packages to install
```

Use responsibly: these are public pages, fetched slowly and cached. Check each site's terms
before using the data beyond class/competition research.
