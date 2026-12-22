import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from html import escape
from unittest.mock import patch
from urllib.parse import quote

import requests

from support import (
    FakeHtmlSession,
    RaisingSession,
    ScriptedTransport,
    ensure_src_on_path,
    payload_route,
    redirect_route,
)

ensure_src_on_path()

from bookworm.catalog import (
    _fetch_categories,
    _fetch_products_from_category,
    _get_previous_sibling_text,
    _sanitize_title,
    _unique_number_or_empty,
)
from bookworm.downloader import is_official_source

SAFELINKS_URL = "https://eur03.safelinks.protection.outlook.com/?"
# Tracking data with digit runs that would conflict with a real article number.
SAFELINKS_TRACKING = "&data=05%7C02%7C12345%7C67890%7Credacted&sdata=redacted&reserved=0"


def _safelink(target):
    return f"{SAFELINKS_URL}url={quote(target, safe='')}{SAFELINKS_TRACKING}"


class CatalogNumberMappingTests(unittest.TestCase):
    def test_derives_number_from_each_link_context(self):
        html = """
        <html><body>
          <ul>
            <li><a href="/audio/a.gme">L\u00f6we 12345</a></li>
            <li><a href="/audio/b.gme">Elefant 67890</a></li>
          </ul>
        </body></html>
        """
        session = FakeHtmlSession(html)
        category = {
            "title": "tiptoi\u00ae Tiere 11111 22222 Audiodatei",
            "url": "https://service.ravensburger.de/cat1",
        }

        products = _fetch_products_from_category(session, category)

        self.assertEqual([p["number"] for p in products], ["12345", "67890"])

    def test_uses_empty_when_no_confident_number_in_link_context(self):
        html = """
        <html><body>
          <a href="/audio/story.gme">Geschichte</a>
        </body></html>
        """
        session = FakeHtmlSession(html)
        category = {
            "title": "tiptoi\u00ae Geschichten 12345 67890 Audiodatei",
            "url": "https://service.ravensburger.de/cat2",
        }

        products = _fetch_products_from_category(session, category)

        self.assertEqual(products[0]["number"], "")

    def test_uses_unique_page_title_number_when_link_has_no_number(self):
        html = """
        <html><body>
          <a href="/audio/story.gme"><img src="cover.png"></a>
        </body></html>
        """
        session = FakeHtmlSession(html)
        category = {
            "title": "tiptoi\u00ae Audiodatei Story 00758",
            "url": "https://service.ravensburger.de/story",
        }

        products = _fetch_products_from_category(session, category)

        self.assertEqual(products[0]["number"], "00758")

    def test_prefers_confident_link_number_over_unique_page_title_number(self):
        html = """
        <html><body>
          <a href="/audio/story-67890.gme">Geschichte 67890</a>
        </body></html>
        """
        session = FakeHtmlSession(html)
        category = {
            "title": "tiptoi\u00ae Audiodatei Story 12345",
            "url": "https://service.ravensburger.de/story",
        }

        products = _fetch_products_from_category(session, category)

        self.assertEqual(products[0]["number"], "67890")

    def test_prefers_unique_surrounding_context_number_over_page_title_number(self):
        products = _fetch_products_from_category(
            FakeHtmlSession(
                '<p>Artikel 54321 '
                '<a href="/audio/story.gme"><img src="cover.png"></a></p>'
            ),
            {
                "title": "tiptoi\u00ae Audiodatei Story 12345",
                "url": "https://service.ravensburger.de/story",
            },
        )

        self.assertEqual(products[0]["number"], "54321")

    def test_prefers_explicit_link_numbers_over_surrounding_numbers(self):
        for number in ("00001", "00758", "54321", "99999"):
            for anchor in (
                f'<a href="/audio/story.gme">Story {number}</a>',
                f'<a href="/audio/story-{number}.gme"><img src="cover.png"></a>',
                f'<a href="/audio/story-{number}.gme">Story {number}</a>',
            ):
                with self.subTest(number=number, anchor=anchor):
                    products = _fetch_products_from_category(
                        FakeHtmlSession(f"<p>Artikel 12345 {anchor}</p>"),
                        {"title": "Story 12345", "url": "https://service.ravensburger.de/story"},
                    )

                    self.assertEqual(products[0]["number"], number)

    def test_does_not_replace_conflicting_link_numbers_with_context_or_title(self):
        for anchor in (
            '<a href="/audio/story.gme">Story 12345 / 67890</a>',
            '<a href="/audio/story-12345-67890.gme"><img src="cover.png"></a>',
            '<a href="/audio/story-12345.gme">Story 67890</a>',
        ):
            with self.subTest(anchor=anchor):
                products = _fetch_products_from_category(
                    FakeHtmlSession(f"<p>Artikel 12345 {anchor}</p>"),
                    {"title": "Story 12345", "url": "https://service.ravensburger.de/story"},
                )

                self.assertEqual(products[0]["number"], "")

    def test_does_not_replace_conflicting_context_with_title_number(self):
        products = _fetch_products_from_category(
            FakeHtmlSession(
                '<p>Artikel 12345 <span>67890</span>'
                '<a href="/audio/story.gme"><img src="cover.png"></a></p>'
            ),
            {"title": "Story 12345", "url": "https://service.ravensburger.de/story"},
        )

        self.assertEqual(products[0]["number"], "")

    def test_maps_explicit_numbers_in_shared_parent_independently(self):
        products = _fetch_products_from_category(
            FakeHtmlSession(
                '<div><a href="/audio/first.gme">First 12345</a>'
                '<a href="/audio/second.gme">Second 67890</a></div>'
            ),
            {"title": "Stories 12345 67890", "url": "https://service.ravensburger.de/stories"},
        )

        self.assertEqual([p["number"] for p in products], ["12345", "67890"])

    def test_does_not_assign_other_products_number_to_unnumbered_download(self):
        for html, first_number in (
            (
                '<div><a href="/audio/first.gme">First 12345</a>'
                '<a href="/audio/second.gme"><img src="cover.png"></a></div>',
                "12345",
            ),
            (
                '<div><p><a href="/audio/first.gme">First 12345</a></p>'
                '<a href="/audio/second.gme"><img src="cover.png"></a></div>',
                "12345",
            ),
            (
                '<div><a href="/audio/first-67890.gme"><img src="first.png"></a></div>'
                '<div><a href="/audio/second.gme"><img src="second.png"></a></div>',
                "67890",
            ),
        ):
            with self.subTest(html=html):
                products = _fetch_products_from_category(
                    FakeHtmlSession(html),
                    {"title": "Stories 12345", "url": "https://service.ravensburger.de/stories"},
                )

                self.assertEqual([p["number"] for p in products], [first_number, ""])

    def test_title_fallback_requires_one_distinct_download(self):
        for second_href, expected in (
            ("/audio/first.gme", ["00758", "00758"]),
            ("/audio/second.gme", ["", ""]),
        ):
            with self.subTest(second_href=second_href):
                products = _fetch_products_from_category(
                    FakeHtmlSession(
                        '<a href="/audio/first.gme"><img src="cover.png"></a>'
                        f'<a href="{second_href}">Download</a>'
                    ),
                    {"title": "Story 00758 00758", "url": "https://service.ravensburger.de/story"},
                )

                self.assertEqual([p["number"] for p in products], expected)

    def test_keeps_shared_context_for_repeated_links_to_same_download(self):
        products = _fetch_products_from_category(
            FakeHtmlSession(
                '<div>Artikel 54321 <a href="/audio/story.gme">Download</a>'
                '<a href="https://service.ravensburger.de/audio/story.gme">Download again</a></div>'
            ),
            {"title": "Story", "url": "https://service.ravensburger.de/story"},
        )

        self.assertEqual([p["number"] for p in products], ["54321", "54321"])

    def test_does_not_extract_article_numbers_from_longer_digit_sequences(self):
        for title, expected in (("Story 00758", "00758"), ("Story 123456", "")):
            with self.subTest(title=title):
                products = _fetch_products_from_category(
                    FakeHtmlSession('<a href="/audio/story-123456.gme">Download</a>'),
                    {"title": title, "url": "https://service.ravensburger.de/story"},
                )

                self.assertEqual(products[0]["number"], expected)

    def test_extracts_number_from_previous_sibling_tag_without_crashing(self):
        html = """
        <html><body>
          <p><span>Artikel 54321</span><a href="/audio/story.gme">Geschichte</a></p>
        </body></html>
        """
        session = FakeHtmlSession(html)
        category = {
            "title": "tiptoi\u00ae Geschichten Audiodatei",
            "url": "https://service.ravensburger.de/cat3",
        }

        products = _fetch_products_from_category(session, category)

        self.assertEqual(products[0]["number"], "54321")

    def test_raises_key_error_when_category_title_missing(self):
        session = FakeHtmlSession("<html></html>")

        with self.assertRaises(KeyError):
            _fetch_products_from_category(session, {"url": "https://service.ravensburger.de/cat4"})

    def test_raises_key_error_when_category_url_missing(self):
        session = FakeHtmlSession("<html></html>")

        with self.assertRaises(KeyError):
            _fetch_products_from_category(session, {"title": "tiptoi\u00ae Geschichten Audiodatei"})

    def test_propagates_request_exception_from_category_fetch(self):
        session = RaisingSession(requests.RequestException("category fetch failed"))
        category = {
            "title": "tiptoi\u00ae Geschichten Audiodatei",
            "url": "https://service.ravensburger.de/cat5",
        }

        with self.assertRaisesRegex(requests.RequestException, "category fetch failed"):
            _fetch_products_from_category(session, category)

    def test_skips_malformed_download_link_and_keeps_other_links(self):
        # A shared parent makes number lookup inspect the malformed sibling as well.
        products = _fetch_products_from_category(
            FakeHtmlSession(
                '<p><a href="http://[bad.gme">Broken</a>'
                '<a href="/audio/story.gme"><img src="cover.png"></a></p>'
            ),
            {"title": "Story 00758", "url": "https://service.ravensburger.de/story"},
        )

        self.assertEqual(
            products,
            [{"title": "Story", "number": "00758", "gme": "https://service.ravensburger.de/audio/story.gme"}],
        )


class CatalogSafeLinksTests(unittest.TestCase):
    CATEGORY = {
        "title": "tiptoi\u00ae Audiodatei Story 00758",
        "url": "https://service.ravensburger.de/story",
    }

    def _fetch(self, *hrefs):
        html = "".join(
            f'<p><a href="{escape(href)}"><img src="cover.png"></a></p>' for href in hrefs
        )
        session = FakeHtmlSession(html)

        products = _fetch_products_from_category(session, self.CATEGORY)

        self.assertEqual(session.calls, [self.CATEGORY["url"]])
        return products

    def test_normalizes_wrapped_link_to_target_under_regular_host_policy(self):
        for target, official in (
            ("https://ravensburger.cloud/tiptoi/db/applications/Der%20interaktive%20Globus.gme", True),
            ("https://example.invalid/files/story.gme", False),
        ):
            with self.subTest(target=target):
                products = self._fetch(_safelink(target))

                self.assertEqual(products, [{"title": "Story", "number": "00758", "gme": target}])
                self.assertEqual(is_official_source(products[0]["gme"]), official)

    def test_lists_wrapped_link_once_when_its_target_is_already_present(self):
        direct = "https://ravensburger.cloud/files/story.gme"
        wrapped = _safelink(direct)

        for hrefs in ((direct, wrapped), (wrapped, direct), (wrapped, wrapped)):
            with self.subTest(hrefs=hrefs):
                products = self._fetch(*hrefs)

                self.assertEqual(products, [{"title": "Story", "number": "00758", "gme": direct}])

    def test_skips_wrapper_without_exactly_one_absolute_http_target(self):
        for scenario, href in (
            ("absent", f"{SAFELINKS_URL}data=story.gme"),
            ("empty", f"{SAFELINKS_URL}url=&data=story.gme"),
            ("ambiguous", f"{_safelink('https://ravensburger.cloud/a.gme')}&url=https%3A%2F%2Fravensburger.cloud%2Fb.gme"),
            ("relative", f"{SAFELINKS_URL}url=ravensburger.cloud%2Fstory.gme"),
            ("non-HTTP scheme", f"{SAFELINKS_URL}url=javascript%3Aalert(1)%2F%2Fstory.gme"),
            ("unparsable host", f"{SAFELINKS_URL}url=https%3A%2F%2F%5Bstory.gme"),
            ("nested wrapper", _safelink(_safelink("https://ravensburger.cloud/story.gme"))),
        ):
            with self.subTest(scenario=scenario):
                self.assertEqual(self._fetch(href), [])


class _CloseAwareSession:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class CatalogSessionCleanupTests(unittest.TestCase):
    def test_closes_all_created_sessions_and_never_reuses_them_in_a_later_load(self):
        sessions = []
        fetch_sessions = []

        def _session_factory():
            session = _CloseAwareSession()
            sessions.append(session)
            return session

        def _fetch_products(session, _category):
            fetch_sessions.append((session, session.closed))
            return []

        with patch("bookworm.catalog.build_session", side_effect=_session_factory):
            with patch("bookworm.catalog._fetch_categories", return_value=[{"title": "Cat", "url": "https://example.test/cat"}]):
                with patch("bookworm.catalog._fetch_products_from_category", side_effect=_fetch_products):
                    from bookworm import catalog as catalog_module

                    loads = [catalog_module.fetch_catalog() for _ in range(2)]

        self.assertEqual(loads, [[], []])
        (first, first_was_closed), (second, second_was_closed) = fetch_sessions
        self.assertIsNot(first, second)
        self.assertFalse(first_was_closed or second_was_closed)
        self.assertGreaterEqual(len(sessions), 4)
        self.assertTrue(all(session.closed for session in sessions))


class CatalogInterruptTests(unittest.TestCase):
    def setUp(self):
        self.sessions = []
        patcher = patch("bookworm.catalog.build_session", side_effect=self._new_session)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _new_session(self):
        session = _CloseAwareSession()
        self.sessions.append(session)
        return session

    @staticmethod
    def _categories(*titles):
        return [{"title": title, "url": f"https://example.test/{title}"} for title in titles]

    def test_interrupt_cancels_queued_category_fetches_and_closes_sessions(self):
        categories = self._categories(*(str(i) for i in range(40)))
        started = []

        def _fetch_products(_session, category):
            started.append(category["title"])
            time.sleep(0.05)
            return []

        def _interrupt(_current, _total):
            raise KeyboardInterrupt

        with patch("bookworm.catalog.MAX_WORKERS", 1):
            with patch("bookworm.catalog._fetch_categories", return_value=categories):
                with patch("bookworm.catalog._fetch_products_from_category", side_effect=_fetch_products):
                    from bookworm import catalog as catalog_module

                    with self.assertRaises(KeyboardInterrupt):
                        catalog_module.fetch_catalog(on_progress=_interrupt)

        # The completed fetch plus at most the one the worker had already started.
        self.assertLessEqual(len(started), 2)
        self.assertTrue(self.sessions)
        self.assertTrue(all(session.closed for session in self.sessions))

    def test_interrupted_wait_closes_sessions_only_after_running_fetch_finishes(self):
        categories = self._categories("done", "running")
        running = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        executors = []

        class _InterruptedWaitExecutor(ThreadPoolExecutor):
            """Simulates a second Ctrl+C while shutdown waits for running fetches."""

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                executors.append(self)

            def shutdown(self, wait=True, *, cancel_futures=False):
                super().shutdown(wait=False, cancel_futures=cancel_futures)
                if wait:
                    raise KeyboardInterrupt

        def _fetch_products(_session, category):
            if category["title"] == "running":
                running.set()
                release.wait(timeout=5)
            return []

        def _interrupt_while_running(_current, _total):
            running.wait(timeout=5)
            raise KeyboardInterrupt

        with patch("bookworm.catalog.MAX_WORKERS", 2):
            with patch("bookworm.catalog.ThreadPoolExecutor", _InterruptedWaitExecutor):
                with patch("bookworm.catalog._fetch_categories", return_value=categories):
                    with patch("bookworm.catalog._fetch_products_from_category", side_effect=_fetch_products):
                        from bookworm import catalog as catalog_module

                        with self.assertRaises(KeyboardInterrupt):
                            catalog_module.fetch_catalog(on_progress=_interrupt_while_running)

                        self.assertTrue(self.sessions)
                        self.assertFalse(any(session.closed for session in self.sessions))

                        release.set()
                        for executor in executors:
                            ThreadPoolExecutor.shutdown(executor, wait=True)

        self.assertTrue(all(session.closed for session in self.sessions))


class CatalogWarningTests(unittest.TestCase):
    def test_warns_on_request_exception_and_continues_collecting_other_categories(self):
        # A single category failure should emit a warning and not abort remaining work.
        categories = [
            {"title": "Broken", "url": "https://example.test/broken"},
            {"title": "Working", "url": "https://example.test/working"},
        ]
        progress_updates = []
        warnings = []

        def _fetch_products(_session, category):
            if category["title"] == "Broken":
                raise requests.RequestException("network down")
            return [{"title": "Working", "number": "12345", "gme": "https://example.test/book.gme"}]

        with patch("bookworm.catalog.MAX_WORKERS", 1):
            with patch("bookworm.catalog._fetch_categories", return_value=categories):
                with patch("bookworm.catalog._fetch_products_from_category", side_effect=_fetch_products):
                    from bookworm import catalog as catalog_module

                    products = catalog_module.fetch_catalog(
                        on_progress=lambda current, total: progress_updates.append((current, total)),
                        on_warning=warnings.append,
                    )

        self.assertEqual(
            products,
            [{"title": "Working", "number": "12345", "gme": "https://example.test/book.gme"}],
        )
        self.assertEqual(warnings, ["Skipping category 'Broken': network down"])
        self.assertEqual(progress_updates, [(1, 2), (2, 2)])

    def test_does_not_call_warning_callback_when_all_categories_succeed(self):
        categories = [{"title": "Working", "url": "https://example.test/working"}]
        warnings = []

        with patch("bookworm.catalog.MAX_WORKERS", 1):
            with patch("bookworm.catalog._fetch_categories", return_value=categories):
                with patch(
                    "bookworm.catalog._fetch_products_from_category",
                    return_value=[{"title": "Working", "number": "12345", "gme": "https://example.test/book.gme"}],
                ):
                    from bookworm import catalog as catalog_module

                    products = catalog_module.fetch_catalog(on_warning=warnings.append)

        self.assertEqual(len(products), 1)
        self.assertEqual(warnings, [])

    def test_fetches_each_resolved_category_page_once_and_preserves_catalog_order(self):
        from bookworm import catalog as catalog_module

        url = "https://service.ravensburger.de/books"
        transport = ScriptedTransport({
            catalog_module.CATALOG_URL: payload_route(
                b'<a class="mt-listing-detailed-subpage-title" href="/books" title="Books">A</a>'
                b'<a class="mt-listing-detailed-subpage-title" href="/books?page=2" title="More">B</a>'
                b'<a class="mt-listing-detailed-subpage-title" '
                b'href="https://service.ravensburger.de/books" title="Alias">C</a>'
                b'<a class="mt-listing-detailed-subpage-title" href="/books#top" title="Top">D</a>'
            ),
            url: payload_route(b'<a href="/first.gme">First</a>'),
            f"{url}?page=2": payload_route(b'<a href="/second.gme">Second</a>'),
        })
        progress = []

        with patch("requests.adapters.HTTPAdapter.send", new=transport.send):
            products = catalog_module.fetch_catalog(
                on_progress=lambda current, total: progress.append((current, total)),
            )

        self.assertCountEqual(transport.calls, [catalog_module.CATALOG_URL, url, f"{url}?page=2"])
        self.assertEqual([product["title"] for product in products], ["Books", "More"])
        self.assertEqual(progress, [(1, 2), (2, 2)])

    def test_skips_category_whose_page_redirects_to_malformed_url(self):
        from bookworm import catalog as catalog_module

        transport = ScriptedTransport({
            catalog_module.CATALOG_URL: payload_route(
                b'<a class="mt-listing-detailed-subpage-title" href="/moved" title="Moved">M</a>'
                b'<a class="mt-listing-detailed-subpage-title" href="/working" title="Working">W</a>'
            ),
            "https://service.ravensburger.de/moved": redirect_route("http://[bad"),
            "https://service.ravensburger.de/working": payload_route(
                b'<a href="https://ravensburger.cloud/book.gme">Book 12345</a>'
            ),
        })
        warnings = []

        with patch("requests.adapters.HTTPAdapter.send", new=transport.send):
            products = catalog_module.fetch_catalog(on_warning=warnings.append)

        self.assertEqual(
            products,
            [{"title": "Working", "number": "12345", "gme": "https://ravensburger.cloud/book.gme"}],
        )
        self.assertEqual(warnings, ["Skipping category 'Moved': Invalid IPv6 URL"])

    def test_skips_category_whose_page_redirects_off_site_without_requesting_it(self):
        from bookworm import catalog as catalog_module

        transport = ScriptedTransport({
            catalog_module.CATALOG_URL: payload_route(
                b'<a class="mt-listing-detailed-subpage-title" href="/off-site" title="Off">O</a>'
                b'<a class="mt-listing-detailed-subpage-title" href="/plain" title="Plain">P</a>'
                b'<a class="mt-listing-detailed-subpage-title" href="/working" title="Working">W</a>'
            ),
            "https://service.ravensburger.de/off-site": redirect_route("https://evil.example/cat"),
            "https://service.ravensburger.de/plain": redirect_route("http://service.ravensburger.de/cat"),
            "https://service.ravensburger.de/working": redirect_route("/final"),
            "https://service.ravensburger.de/final": payload_route(
                b'<a href="https://ravensburger.cloud/book.gme">Book 12345</a>'
            ),
        })
        warnings = []

        with patch("requests.adapters.HTTPAdapter.send", new=transport.send):
            products = catalog_module.fetch_catalog(on_warning=warnings.append)

        self.assertEqual(
            products,
            [{"title": "Working", "number": "12345", "gme": "https://ravensburger.cloud/book.gme"}],
        )
        self.assertCountEqual(
            warnings,
            [
                "Skipping category 'Off': Refusing catalog redirect to non-official host: evil.example",
                "Skipping category 'Plain': Refusing catalog redirect to non-HTTPS URL: "
                "http://service.ravensburger.de/cat",
            ],
        )
        self.assertNotIn("https://evil.example/cat", transport.calls)
        self.assertNotIn("http://service.ravensburger.de/cat", transport.calls)


class FetchCategoriesFilterTests(unittest.TestCase):
    def test_extracts_only_valid_listing_links(self):
        html = '''
        <html><body>
          <a class="mt-listing-detailed-subpage-title" href="https://service.ravensburger.de/a" title="Alpha">Alpha</a>
          <a class="mt-listing-detailed-subpage-title" href="mailto:test@example.test" title="Skip">Skip</a>
          <a class="other-class" href="https://service.ravensburger.de/ignored" title="Ignored">Ignored</a>
        </body></html>
        '''

        session = FakeHtmlSession(html, url="https://service.ravensburger.de/listing")

        categories = _fetch_categories(session)

        self.assertEqual(
            categories,
            [{"title": "Alpha", "url": "https://service.ravensburger.de/a"}],
        )

    def test_resolves_relative_hrefs_against_listing_url(self):
        html = '''
        <html><body>
          <a class="mt-listing-detailed-subpage-title" href="/tiptoi/audios/cat-a" title="Root Relative">A</a>
          <a class="mt-listing-detailed-subpage-title" href="downloads/cat-b" title="Path Relative">B</a>
        </body></html>
        '''

        session = FakeHtmlSession(html, url="https://service.ravensburger.de/tiptoi/listing/index.html")

        categories = _fetch_categories(session)

        self.assertEqual(
            [c["url"] for c in categories],
            [
                "https://service.ravensburger.de/tiptoi/audios/cat-a",
                "https://service.ravensburger.de/tiptoi/listing/downloads/cat-b",
            ],
        )

    def test_skips_missing_or_blank_href_and_keeps_missing_title_as_empty(self):
        html = '''
        <html><body>
          <a class="mt-listing-detailed-subpage-title" href="" title="Empty">Empty</a>
          <a class="mt-listing-detailed-subpage-title" href="   " title="Blank">Blank</a>
          <a class="mt-listing-detailed-subpage-title" title="MissingHref">MissingHref</a>
          <a class="mt-listing-detailed-subpage-title" href="https://service.ravensburger.de/no-title">No Title</a>
        </body></html>
        '''

        session = FakeHtmlSession(html, url="https://service.ravensburger.de/listing")

        categories = _fetch_categories(session)

        self.assertEqual(
            categories,
            [{"title": "", "url": "https://service.ravensburger.de/no-title"}],
        )


class GetPreviousSiblingTextTests(unittest.TestCase):
    def test_returns_empty_string_for_none(self):
        self.assertEqual(_get_previous_sibling_text(None), "")

    def test_returns_get_text_result_for_tag_node(self):
        from bs4 import BeautifulSoup

        soup = BeautifulSoup("<p><span>hello world</span><a></a></p>", "html.parser")
        a_tag = soup.find("a")
        sibling = a_tag.previous_sibling  # the <span> tag
        self.assertEqual(_get_previous_sibling_text(sibling), "hello world")

    def test_returns_stripped_string_for_navigable_string(self):
        from bs4 import BeautifulSoup

        soup = BeautifulSoup("<p>  plain text  <a></a></p>", "html.parser")
        a_tag = soup.find("a")
        sibling = a_tag.previous_sibling  # NavigableString
        self.assertEqual(_get_previous_sibling_text(sibling), "plain text")

    def test_falls_back_to_str_strip_for_arbitrary_object_without_strip(self):
        class _NoStrip:
            def __str__(self):
                return "  raw  "

        self.assertEqual(_get_previous_sibling_text(_NoStrip()), "raw")

    def test_calls_strip_when_available_and_not_get_text(self):
        class _HasStrip:
            def strip(self):
                return "stripped"

        self.assertEqual(_get_previous_sibling_text(_HasStrip()), "stripped")


class SanitizeTitleTests(unittest.TestCase):
    def test_removes_labels_regardless_of_case_and_misspelling(self):
        for raw in (
            "tiptoi\u00ae Audiodatei Story 00758",
            "TIPTOI\u00ae\xa0audiodatei Story",
            "Tiptoi\u00ae  AUDIOATEI  Story",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(_sanitize_title(raw), "Story")

    def test_keeps_words_that_only_contain_a_label(self):
        self.assertEqual(_sanitize_title("Audiodateien Story"), "Audiodateien Story")


class UniqueNumberOrEmptyTests(unittest.TestCase):
    def test_returns_number_when_exactly_one_unique_number_across_parts(self):
        self.assertEqual(_unique_number_or_empty("Artikel 12345", "12345"), "12345")

    def test_returns_empty_when_no_numbers_found(self):
        self.assertEqual(_unique_number_or_empty("no digits", "also none"), "")

    def test_returns_empty_when_multiple_distinct_numbers_found(self):
        self.assertEqual(_unique_number_or_empty("12345", "67890"), "")

    def test_returns_empty_when_no_parts_given(self):
        self.assertEqual(_unique_number_or_empty(), "")

    def test_ignores_none_and_empty_string_parts(self):
        self.assertEqual(_unique_number_or_empty(None, "", "54321"), "54321")

    def test_treats_same_number_in_multiple_parts_as_one_unique_number(self):
        self.assertEqual(_unique_number_or_empty("54321", "54321", "54321"), "54321")


class FetchCategoriesDiagnosticsTests(unittest.TestCase):
    def _make_fake_session(self, html, url="https://service.ravensburger.de/listing"):
        return FakeHtmlSession(html, url=url)

    def test_warns_when_no_category_anchors_found(self):
        session = self._make_fake_session("<html><body><p>No links here.</p></body></html>")
        warnings = []

        categories = _fetch_categories(session, on_warning=warnings.append)

        self.assertEqual(categories, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("No category anchors found", warnings[0])

    def test_does_not_warn_when_categories_are_present(self):
        html = '''<html><body>
          <a class="mt-listing-detailed-subpage-title" href="https://service.ravensburger.de/a" title="Alpha">A</a>
        </body></html>'''
        session = self._make_fake_session(html)
        warnings = []

        categories = _fetch_categories(session, on_warning=warnings.append)

        self.assertEqual(len(categories), 1)
        self.assertEqual(warnings, [])

    def test_skips_malformed_category_link_with_warning(self):
        html = '''<html><body>
          <a class="mt-listing-detailed-subpage-title" href="http://[bad" title="Broken">B</a>
          <a class="mt-listing-detailed-subpage-title" href="https://service.ravensburger.de/a" title="Alpha">A</a>
        </body></html>'''
        warnings = []

        categories = _fetch_categories(self._make_fake_session(html), on_warning=warnings.append)

        self.assertEqual(categories, [{"title": "Alpha", "url": "https://service.ravensburger.de/a"}])
        self.assertEqual(warnings, ["Skipping category 'Broken': Invalid IPv6 URL"])

    def test_skips_off_site_and_plain_http_category_links_with_warning(self):
        html = '''<html><body>
          <a class="mt-listing-detailed-subpage-title" href="https://evil.example/a" title="Off">O</a>
          <a class="mt-listing-detailed-subpage-title" href="http://service.ravensburger.de/b" title="Plain">P</a>
          <a class="mt-listing-detailed-subpage-title" href="https://ravensburger.de.evil.example/c" title="Lookalike">L</a>
          <a class="mt-listing-detailed-subpage-title" href="/d" title="Official">D</a>
        </body></html>'''
        session = self._make_fake_session(html)
        warnings = []

        categories = _fetch_categories(session, on_warning=warnings.append)

        self.assertEqual(categories, [{"title": "Official", "url": "https://service.ravensburger.de/d"}])
        self.assertEqual(
            warnings,
            [
                "Skipping category 'Off': Refusing catalog request to non-official host: evil.example",
                "Skipping category 'Plain': Refusing catalog request to non-HTTPS URL: "
                "http://service.ravensburger.de/b",
                "Skipping category 'Lookalike': Refusing catalog request to non-official host: "
                "ravensburger.de.evil.example",
            ],
        )

    def test_refuses_off_site_catalog_page_redirect_without_requesting_it(self):
        from bookworm import catalog as catalog_module

        transport = ScriptedTransport({catalog_module.CATALOG_URL: redirect_route("https://evil.example/")})

        with patch("requests.adapters.HTTPAdapter.send", new=transport.send):
            with self.assertRaisesRegex(ValueError, "non-official host: evil.example"):
                catalog_module.fetch_catalog()

        self.assertEqual(transport.calls, [catalog_module.CATALOG_URL])

    def test_does_not_raise_when_no_warning_callback_provided(self):
        session = self._make_fake_session("<html><body></body></html>")
        # Should not raise even without a callback
        categories = _fetch_categories(session)
        self.assertEqual(categories, [])


if __name__ == "__main__":
    unittest.main()

