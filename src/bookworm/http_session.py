"""HTTP session factory shared by the catalog scraper and the downloader."""

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

MAX_RETRIES = 4
BACKOFF_FACTOR = 1.0
RETRY_STATUSES = (429, 500, 502, 503, 504)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/123.0.0.0 Safari/537.36"
)


def build_session() -> requests.Session:
    """Return a session that retries failed GET requests with exponential backoff.

    Connection errors, read errors and the statuses in RETRY_STATUSES are retried
    up to MAX_RETRIES times. Retries repeat the same URL; redirects are never
    followed by the retry logic, so callers can validate each redirect target.
    """
    session = requests.Session()
    retry = Retry(
        total=MAX_RETRIES,
        connect=MAX_RETRIES,
        read=MAX_RETRIES,
        status=MAX_RETRIES,
        backoff_factor=BACKOFF_FACTOR,
        status_forcelist=RETRY_STATUSES,
        allowed_methods=("GET",),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": USER_AGENT})
    return session
