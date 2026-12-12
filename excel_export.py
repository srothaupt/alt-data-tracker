"""Build the downloadable Excel workbook, laid out like the MBGL example
(title in B2, a blank row, then tables with bold headers)."""
import io
from datetime import date

import pandas as pd


class _Writer:
    def __init__(self, book):
        self.book = book
        self.f_title = book.add_format({"bold": True, "font_size": 12})
        self.f_note = book.add_format({"italic": True, "font_color": "#595959"})
        self.f_sub = book.add_format({"bold": True})
        self.f_head = book.add_format({"bold": True, "bottom": 1, "text_wrap": True, "valign": "bottom"})
        self.f_pct = book.add_format({"num_format": "0.0%"})
        self.f_num = book.add_format({"num_format": "#,##0.0"})
        self.f_int = book.add_format({"num_format": "#,##0"})
        self.f_text = book.add_format({})
        self.f_wrap = book.add_format({"text_wrap": True, "valign": "top"})
        self.widths = {}

    def sheet(self, name, title, notes=()):
        ws = self.book.add_worksheet(name[:31])
        ws.set_column(0, 0, 2)
        ws.write(1, 1, title, self.f_title)
        r = 2
        for n in notes:
            ws.write(r, 1, n, self.f_note)
            r += 1
        return ws, r + 1

    def table(self, ws, row, df, subtitle=None, widths=None):
        """Write a DataFrame starting at column B. Returns the next free row."""
        if subtitle:
            ws.write(row, 1, subtitle, self.f_sub)
            row += 1
        for j, c in enumerate(df.columns):
            ws.write(row, 1 + j, str(c), self.f_head)
        for i, rec in enumerate(df.itertuples(index=False), start=row + 1):
            for j, v in enumerate(rec):
                col = str(df.columns[j])
                if v is None or (isinstance(v, float) and pd.isna(v)):
                    continue
                if "%" in col or "Y/Y" in col or "change" in col.lower():
                    ws.write_number(i, 1 + j, float(v), self.f_pct)
                elif isinstance(v, (int,)) and not isinstance(v, bool):
                    ws.write_number(i, 1 + j, v, self.f_int)
                elif isinstance(v, float):
                    ws.write_number(i, 1 + j, v, self.f_num)
                elif col == "URL" and isinstance(v, str) and v.startswith("http") and len(v) < 255:
                    ws.write_url(i, 1 + j, v, string="link")
                else:
                    ws.write(i, 1 + j, str(v))
        for j, c in enumerate(df.columns):
            w = (widths or {}).get(c)
            if w is None:
                sample = [len(str(c))] + [len(str(x)) for x in df.iloc[:200, j].tolist()]
                w = min(max(10, max(sample) + 2), 60)
            key = (ws.name, 1 + j)  # keep the widest width needed by any table in this column
            self.widths[key] = max(w, self.widths.get(key, 0))
            ws.set_column(1 + j, 1 + j, self.widths[key])
        return row + len(df) + 2


def build_workbook(ticker, profile, price=None, trends=None, wiki=None, jobs=None, extras=(),
                   channel=None) -> bytes:
    """trends / wiki: dict(comparison=DataFrame, monthly=DataFrame, source=str)
    jobs: dict(postings=DataFrame, by_category=..., by_location=..., by_source=...)
    extras: list of (source name, result dict with "tables" and "note") from the Suggested scrapes tab"""
    buf = io.BytesIO()
    today = date.today().isoformat()
    with pd.ExcelWriter(buf, engine="xlsxwriter") as xw:
        w = _Writer(xw.book)
        name = profile.get("Name") or profile.get("Short name") or ticker

        # Cover / index sheet
        ws, r = w.sheet("Alt Data Scrapes>>", f"{ticker.upper()} - {name}: alternative data scrapes",
                        [f"Scraped {today} with Alt Data Tracker"])
        index = [("Company Overview", "Company profile and monthly share price")]
        if trends is not None:
            index.append(("Search Interest", trends.get("source", "Google Trends")))
        if wiki is not None:
            index.append(("Wikipedia Page Views", "Monthly English Wikipedia page views (humans)"))
        if jobs is not None:
            index.append(("Job Postings Summary", "Open roles counted by category, location and source"))
            index.append(("Job Postings", "Every open role found"))
        channel = channel or {}
        if channel.get("comparison") is not None:
            index.append(("Competitor Comparison", "Head-to-head checks: company vs. competitors"))
        if channel.get("ideas") is not None:
            index.append(("Channel Check Ideas", "Customer / supplier / partner channel checks to run"))
        for src_name, _ in extras:
            index.append((src_name[:31], "Suggested scrape"))
        w.table(ws, r, pd.DataFrame(index, columns=["Sheet", "What it shows"]))

        # Company overview
        ws, r = w.sheet("Company Overview", f"{name} ({ticker.upper()})", [f"As of {today}"])
        prof = pd.DataFrame(
            [(k, v) for k, v in profile.items() if k != "Business summary"], columns=["Field", "Value"]
        )
        r = w.table(ws, r, prof, widths={"Field": 22, "Value": 40})
        if profile.get("Business summary"):
            ws.write(r, 1, "Business summary", w.f_sub)
            ws.merge_range(r + 1, 1, r + 12, 6, profile["Business summary"], w.f_wrap)
            r += 14
        if price is not None and not price.empty:
            w.table(ws, r, price, subtitle="Monthly share price (adjusted close)")

        # Search interest
        if trends is not None:
            ws, r = w.sheet("Search Interest", trends.get("source", "Google Trends, US Web Search"), [
                "Index 0-100: 100 = the busiest week for any term in this query. "
                "Terms are comparable to each other only within the same query.",
            ])
            if trends.get("comparison") is not None and not trends["comparison"].empty:
                r = w.table(ws, r, trends["comparison"], subtitle="Period averages and year-over-year change")
            m = trends["monthly"].reset_index()
            w.table(ws, r, m, subtitle="Monthly average index")

        if wiki is not None:
            ws, r = w.sheet("Wikipedia Page Views", "English Wikipedia page views (humans only)",
                            ["A free, always-available proxy for public interest."])
            if wiki.get("comparison") is not None and not wiki["comparison"].empty:
                r = w.table(ws, r, wiki["comparison"], subtitle="Period averages and year-over-year change")
            w.table(ws, r, wiki["monthly"].reset_index(), subtitle="Monthly page views")

        if jobs is not None:
            ws, r = w.sheet("Job Postings Summary", f"{name} open job postings", [
                f"Scraped {today}. Sources: " + ", ".join(sorted(jobs["postings"]["Source"].unique())) if len(jobs["postings"]) else f"Scraped {today}. No postings found.",
            ])
            r = w.table(ws, r, pd.DataFrame([("Total postings", len(jobs["postings"]))], columns=["Metric", "Value"]))
            r = w.table(ws, r, jobs["by_category"], subtitle="By category")
            r = w.table(ws, r, jobs["by_location"].head(30), subtitle="By location (top 30)")
            w.table(ws, r, jobs["by_source"], subtitle="By source")

            ws, r = w.sheet("Job Postings", f"Scrape of {name} job postings", [f"Scraped {today}"])
            w.table(ws, r, jobs["postings"].sort_values(["Category", "Title"]),
                    widths={"Title": 55, "Location": 28, "URL": 8})

        if channel.get("comparison") is not None:
            ws, r = w.sheet("Competitor Comparison", f"{name} vs. competitors", [f"Scraped {today}"])
            w.table(ws, r, channel["comparison"])
        if channel.get("ideas") is not None:
            ws, r = w.sheet("Channel Check Ideas", f"Channel check ideas for {name}",
                            ["Customers, suppliers and partners, measured against competitors"])
            w.table(ws, r, channel["ideas"], widths={c: 45 for c in channel["ideas"].columns
                                                     if c not in ("Relationship", "Difficulty", "Idea", "Title")})

        # One sheet per suggested scrape, tables stacked like the other sheets
        for src_name, res in extras:
            ws, r = w.sheet(src_name, f"{name}: {src_name}",
                            [f"Scraped {today}"] + ([res["note"]] if res.get("note") else []))
            for tname, tdf in res["tables"].items():
                r = w.table(ws, r, tdf.head(5000), subtitle=tname)
    return buf.getvalue()
