"""Fetches the TipToi product catalog directly from the official Ravensburger service page."""

import re
import threading
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from urllib.parse import parse_qs, urldefrag, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup, Tag
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from bookworm.downloader import MAX_REDIRECTS, _require_allowed_url
from bookworm.types import Product

CATALOG_URL = "https://service.ravensburger.de/tiptoi%C2%AE/tiptoi%C2%AE_Audiodateien"
CONNECT_TIMEOUT = 10
READ_TIMEOUT = 45
REQUEST_TIMEOUT = (CONNECT_TIMEOUT, READ_TIMEOUT)
MAX_RETRIES = 4
MAX_WORKERS = 8
ARTICLE_NUMBER_PATTERN = r"(?<!\d)\d{5}(?!\d)"
GME_LINK_PATTERN = re.compile(r"\.gme", re.IGNORECASE)
SAFELINKS_HOST = "safelinks.protection.outlook.com"
SAFELINKS_TARGET_PARAM = "url"
SAFELINKS_TARGET_SCHEMES = ("http", "https")

_thread_local = threading.local()


class _CatalogSessions:
    """Owns the sessions of one catalog load and closes them once no fetch uses them."""

    def __init__(self):
        self._lock = threading.Lock()
        self._sessions = []
        self._running = 0
        self._closing = False

    def add(self, session):
        with self._lock:
            self._sessions.append(session)
        return session

    def begin_fetch(self) -> bool:
        """Register a running category fetch; return False once closing has begun."""
        with self._lock:
            if self._closing:
                return False
            self._running += 1
            return True

    def end_fetch(self):
        with self._lock:
            self._running -= 1
            sessions = self._take_if_idle()
        _close_sessions(sessions)

    def close_when_idle(self):
        """Close all sessions now, or when the last running fetch ends."""
        with self._lock:
            self._closing = True
            sessions = self._take_if_idle()
        _close_sessions(sessions)

    def _take_if_idle(self):
        if not self._closing or self._running:
            return []
        sessions, self._sessions = self._sessions, []
        return sessions


def _close_sessions(sessions):
    for session in sessions:
        session.close()


def _get_thread_session(sessions):
    if not hasattr(_thread_local, "session"):
        _thread_local.session = sessions.add(_build_session())
    return _thread_local.session


def _build_session():
    session = requests.Session()
    retry = Retry(
        total=MAX_RETRIES,
        connect=MAX_RETRIES,
        read=MAX_RETRIES,
        status=MAX_RETRIES,
        backoff_factor=1.0,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/123.0.0.0 Safari/537.36"
            )
        }
    )
    return session


def fetch_catalog(on_progress=None, on_warning=None) -> list[Product]:
    """Scrape the official Ravensburger service page and return a list of products.

    Each product is a dict with keys: title, number, gme.
    `on_progress` is called with (current, total) after each category is processed.
    `on_warning` is called with a warning message when a category cannot be loaded.

    If loading is interrupted (for example by Ctrl+C raising KeyboardInterrupt),
    queued category fetches are cancelled and the exception is re-raised once the
    fetches already running (at most MAX_WORKERS) have finished, because their
    requests cannot be aborted. Sessions are closed only after no fetch uses them.
    """
    sessions = _CatalogSessions()
    session = sessions.add(_build_session())

    try:
        categories = _fetch_categories(session, on_warning=on_warning)
        total = len(categories)
        products_by_index = {}
        completed = 0
        lock = threading.Lock()

        def _fetch_one(args):
            idx, category = args
            # Fetches left queued by an interrupted shutdown must not reopen closed sessions.
            if not sessions.begin_fetch():
                raise CancelledError
            try:
                thread_session = _get_thread_session(sessions)
                return idx, _fetch_products_from_category(thread_session, category)
            finally:
                sessions.end_fetch()

        executor = ThreadPoolExecutor(max_workers=MAX_WORKERS)
        try:
            futures = {
                executor.submit(_fetch_one, (i, cat)): cat
                for i, cat in enumerate(categories)
            }
            for future in as_completed(futures):
                category = futures[future]
                try:
                    idx, prods = future.result()
                    products_by_index[idx] = prods
                except (requests.RequestException, ValueError) as exc:
                    # ValueError: a malformed URL, e.g. a redirect target requests cannot parse.
                    if on_warning:
                        on_warning(f"Skipping category '{category['title']}': {exc}")
                with lock:
                    completed += 1
                    if on_progress:
                        on_progress(completed, total)
        finally:
            # On interruption, drop queued fetches instead of draining the queue.
            # Running fetches are still awaited; wait=False would not shorten
            # this, as Python joins executor threads before exiting anyway.
            executor.shutdown(wait=True, cancel_futures=True)

        products = []
        for i in range(total):
            products.extend(products_by_index.get(i, []))
        return products
    finally:
        if hasattr(_thread_local, "session"):
            delattr(_thread_local, "session")

        # If the wait above was interrupted (e.g. a second Ctrl+C), the last
        # running fetch closes the sessions when it finishes.
        sessions.close_when_idle()


def _get_official_page(session, url):
    """GET *url*, following at most MAX_REDIRECTS redirects manually.

    The URL and every redirect target must use HTTPS on an official host
    (the downloader's policy); a disallowed URL raises ValueError before it
    is requested.
    """
    _require_allowed_url(url, "Refusing catalog request to")
    for _ in range(MAX_REDIRECTS + 1):
        resp = session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=False)
        location = session.get_redirect_target(resp)
        if location is None:
            return resp

        resp.close()
        url = urljoin(url, location)
        _require_allowed_url(url, "Refusing catalog redirect to")

    raise requests.TooManyRedirects(f"Exceeded {MAX_REDIRECTS} redirects")


def _fetch_categories(session, on_warning=None):
    resp = _get_official_page(session, CATALOG_URL)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    links = soup.find_all("a", class_="mt-listing-detailed-subpage-title")
    categories = []
    seen_urls = set()
    for a in links:
        href = a.get("href", "").strip()
        if not href:
            continue
        title = a.get("title", "")
        try:
            url = urljoin(resp.url, href)
        except ValueError as exc:
            if on_warning:
                on_warning(f"Skipping category '{title}': {exc}")
            continue
        if not url.startswith(("http://", "https://")):
            continue
        try:
            _require_allowed_url(url, "Refusing catalog request to")
        except ValueError as exc:
            if on_warning:
                on_warning(f"Skipping category '{title}': {exc}")
            continue
        page_url = urldefrag(url).url
        if page_url in seen_urls:
            continue
        seen_urls.add(page_url)
        categories.append({"title": title, "url": url})
    if not categories and on_warning:
        on_warning(
            "No category anchors found on the catalog page; the page structure may have changed."
        )
    return categories


def _sanitize_title(raw_title):
    title = re.sub(rf"\s{ARTICLE_NUMBER_PATTERN}.*$", "", raw_title)
    for remove in ("tiptoi\u00ae", "Audiodatei", "Audioatei", "\xa0"):
        title = title.replace(remove, " " if remove == "\xa0" else "")
    return title.strip()


def _extract_numbers(raw_title):
    return re.findall(ARTICLE_NUMBER_PATTERN, raw_title)


def _unique_number_or_empty(*parts):
    """Return the single article number found across all parts, or '' if zero or multiple are found."""
    numbers = set()
    for part in parts:
        if part:
            numbers.update(_extract_numbers(part))
    return next(iter(numbers)) if len(numbers) == 1 else ""


def _get_previous_sibling_text(sibling) -> str:
    """Return normalized text from a BeautifulSoup previous sibling, or '' if the sibling is None."""
    if sibling is None:
        return ""
    if hasattr(sibling, "get_text") and callable(sibling.get_text):
        return sibling.get_text(" ", strip=True)
    strip_attr = getattr(sibling, "strip", None)
    return strip_attr() if callable(strip_attr) else str(sibling).strip()


def _is_safelinks_host(host) -> bool:
    return bool(host) and (host == SAFELINKS_HOST or host.endswith("." + SAFELINKS_HOST))


def _is_safelinks_url(url) -> bool:
    return _is_safelinks_host(urlsplit(url).hostname)


def _decode_safelinks_target(url) -> str | None:
    """Return the target of an Outlook SafeLinks *url* without requesting it.

    Returns None unless the wrapper carries exactly one absolute HTTP(S) target
    that is not itself a SafeLinks URL.
    """
    targets = parse_qs(urlsplit(url).query).get(SAFELINKS_TARGET_PARAM, [])
    if len(targets) != 1:
        return None

    target = targets[0].strip()
    try:
        parts = urlsplit(target)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme not in SAFELINKS_TARGET_SCHEMES or not host or _is_safelinks_host(host):
        return None
    return target


def _resolve_gme_url(url) -> str | None:
    """Return the download URL for absolute *url*, or None for an unusable SafeLinks wrapper."""
    return _decode_safelinks_target(url) if _is_safelinks_url(url) else url


def _join_url(base_url, href) -> str | None:
    """Return *href* resolved against *base_url*, or None if the href is malformed."""
    try:
        return urljoin(base_url, href)
    except ValueError:
        return None


def _collect_gme_links(soup, base_url):
    """Return (link, download URL) pairs for the page's .gme links.

    Links with a malformed href are skipped. SafeLinks wrappers are replaced by
    their decoded target. A wrapper is dropped when its target is absent or
    malformed, or when another link already provides it.
    """
    entries = []
    for link in soup.find_all("a", href=GME_LINK_PATTERN):
        url = _join_url(base_url, link.get("href", ""))
        if url is None:
            continue
        gme_url = _resolve_gme_url(url)
        if gme_url is not None:
            entries.append((link, gme_url, _is_safelinks_url(url)))

    known_urls = {gme_url for _, gme_url, is_wrapped in entries if not is_wrapped}
    links = []
    for link, gme_url, is_wrapped in entries:
        if is_wrapped:
            if gme_url in known_urls:
                continue
            known_urls.add(gme_url)
        links.append((link, gme_url))
    return links


def _extract_number_from_link(link, gme_url, base_url) -> str | None:
    """Return a number, '' for conflicting evidence, or None for no evidence."""
    href = link.get("href", "")
    if _is_safelinks_url(urljoin(base_url, href)):
        # The wrapper's query carries tracking data; only the decoded target is evidence.
        href = ""
    link_text = link.get_text(" ", strip=True)
    if any(_extract_numbers(part) for part in (link_text, href, gme_url)):
        return _unique_number_or_empty(link_text, href, gme_url)

    parent = link.parent
    sibling_links = parent.find_all("a", href=GME_LINK_PATTERN) if parent else []
    joined_urls = (_join_url(base_url, sibling.get("href", "")) for sibling in sibling_links)
    sibling_urls = {_resolve_gme_url(url) for url in joined_urls if url is not None}
    sibling_urls.discard(None)
    parent_text = parent.get_text(" ", strip=True) if parent and len(sibling_urls) == 1 else ""
    previous = link.previous_sibling
    if isinstance(previous, Tag) and (
        previous in sibling_links or previous.find("a", href=GME_LINK_PATTERN) is not None
    ):
        previous = None
    previous_text = _get_previous_sibling_text(previous)
    if any(_extract_numbers(part) for part in (parent_text, previous_text)):
        return _unique_number_or_empty(parent_text, previous_text)
    return None


def _fetch_products_from_category(session, category) -> list[Product]:
    title = _sanitize_title(category["title"])

    resp = _get_official_page(session, category["url"])
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    gme_links = _collect_gme_links(soup, resp.url)
    distinct_urls = {gme_url for _, gme_url in gme_links}
    page_number = _unique_number_or_empty(category["title"]) if len(distinct_urls) == 1 else ""

    products = []
    for link, gme_url in gme_links:
        number = _extract_number_from_link(link, gme_url, resp.url)
        if number is None:
            number = page_number
        products.append({
            "title": title,
            "number": number,
            "gme": gme_url,
        })
    return products
