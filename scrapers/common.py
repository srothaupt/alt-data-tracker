"""Shared helpers: a polite web session and simple retry logic."""
import time

import requests


class SourceUnavailable(Exception):
    """The website refused or returned nothing useful. Message is shown to the user."""

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


def make_session(user_agent: str = BROWSER_UA) -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": user_agent, "Accept-Language": "en-US,en;q=0.9"})
    return s


def get_with_retry(session, url, *, tries=3, backoff=2.0, **kwargs):
    """GET a URL, waiting and retrying if the site says 'too many requests'."""
    kwargs.setdefault("timeout", 20)
    resp = None
    for attempt in range(tries):
        resp = session.get(url, **kwargs)
        if resp.status_code not in (429, 500, 502, 503):
            return resp
        time.sleep(backoff * (2 ** attempt))
    return resp
