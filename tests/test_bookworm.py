import io
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from support import FakeDownloadResponse, FakeHtmlSession, ScriptedTransport, ensure_src_on_path, redirect_route

ensure_src_on_path()

import bookworm.cli as bw
from bookworm.catalog import _fetch_products_from_category
import bookworm.catalog as catalog

LAUNCHER = Path(__file__).resolve().parents[1] / "bookworm.py"
SRC_PATH = str(LAUNCHER.parent / "src")


class LauncherTests(unittest.TestCase):
    def test_moves_src_path_to_the_front_exactly_once(self):
        ensure_launcher_src_on_path = runpy.run_path(str(LAUNCHER))["_ensure_src_on_path"]
        for initial, expected in (
            (["/site-packages", "/project"], [SRC_PATH, "/site-packages", "/project"]),
            (["/project", SRC_PATH, "/site-packages", SRC_PATH], [SRC_PATH, "/project", "/site-packages"]),
        ):
            with self.subTest(initial=initial), patch.object(sys, "path", list(initial)):
                ensure_launcher_src_on_path()

                self.assertEqual(sys.path, expected)

    def test_runs_from_any_directory_even_when_src_is_on_pythonpath(self):
        for pythonpath in (None, SRC_PATH):
            env = dict(os.environ)
            env.pop("PYTHONPATH", None)
            if pythonpath:
                env["PYTHONPATH"] = pythonpath
            with self.subTest(pythonpath=pythonpath), tempfile.TemporaryDirectory() as tmp:
                result = subprocess.run(
                    [sys.executable, str(LAUNCHER), "--help"],
                    cwd=tmp,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage: python bookworm.py", result.stdout)


class BookwormMainBehaviorTests(unittest.TestCase):
    def test_help_mode_prints_usage_and_exits_cleanly(self):
        with (
            patch.object(bw, "_run_interactive") as mock_run,
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            code = bw.main(["--help"])

        self.assertEqual(code, bw.EXIT_OK)
        self.assertIn("usage: python bookworm.py [-h] [-o DIR]", out.getvalue())
        self.assertIn("--output-dir DIR", out.getvalue())
        self.assertIn("exit codes:", out.getvalue())
        mock_run.assert_not_called()

    def test_rejects_invalid_arguments_without_starting_session(self):
        for argv, error in (
            (["--foo"], "unrecognized arguments: --foo"),
            (["extra"], "unrecognized arguments: extra"),
            (["--output-dir"], "expected one argument"),
            (["-o", __file__], "not a directory"),
        ):
            with (
                self.subTest(argv=argv),
                patch.object(bw, "_run_interactive") as mock_run,
                patch("sys.stderr", new_callable=io.StringIO) as err,
            ):
                code = bw.main(argv)

            self.assertEqual(code, bw.EXIT_USAGE)
            self.assertIn(error, err.getvalue())
            mock_run.assert_not_called()

    def test_output_dir_option_is_passed_to_the_session(self):
        for argv, expected in (
            ([], bw.DEFAULT_OUTPUT_DIR),
            (["-o", "downloads"], Path("downloads")),
            (["--output-dir=~/tiptoi"], Path("~/tiptoi").expanduser()),
        ):
            with self.subTest(argv=argv), patch.object(bw, "_run_interactive", return_value=0) as mock_run:
                code = bw.main(argv)

            self.assertEqual(code, bw.EXIT_OK)
            mock_run.assert_called_once_with(expected)

    def test_non_help_mode_returns_integer_from_run_interactive(self):
        with patch.object(bw, "_run_interactive", return_value=7) as mock_run:
            code = bw.main([])

        self.assertEqual(code, 7)
        mock_run.assert_called_once_with(bw.DEFAULT_OUTPUT_DIR)

    def test_non_help_mode_normalizes_system_exit_code(self):
        with patch.object(bw, "_run_interactive", side_effect=SystemExit("boom")):
            code = bw.main([])

        self.assertEqual(code, 1)

    def test_non_help_mode_returns_interrupted_code_for_keyboard_interrupt(self):
        with patch.object(bw, "_run_interactive", side_effect=KeyboardInterrupt):
            code = bw.main([])

        self.assertEqual(code, bw.EXIT_INTERRUPTED)


class ArticleNumberSearchRegressionTests(unittest.TestCase):
    def test_searches_image_only_link_product_by_page_title_number(self):
        products = _fetch_products_from_category(
            FakeHtmlSession(
                '<a href="https://ravensburger.cloud/story.gme">'
                '<img src="cover.png"></a>'
            ),
            {
                "title": "tiptoi\u00ae Audiodatei Story 00758",
                "url": "https://service.ravensburger.de/story",
            },
        )

        self.assertEqual(products[0]["number"], "00758")
        self.assertEqual(bw._search(products, "00758"), products)

    def test_search_uses_explicit_link_numbers_without_guessing_ambiguous_mappings(self):
        products = _fetch_products_from_category(
            FakeHtmlSession(
                '<div>Artikel 12345 <a href="/audio/first.gme">First 67890</a></div>'
                '<div>Artikel 12345 <a href="/audio/second.gme">Second 12345 / 67890</a></div>'
                '<div><a href="/audio/third.gme"><img src="cover.png"></a></div>'
            ),
            {"title": "Stories 12345", "url": "https://service.ravensburger.de/stories"},
        )

        self.assertEqual([p["number"] for p in products], ["67890", "", ""])
        self.assertEqual(bw._search(products, "67890"), [products[0]])
        self.assertEqual(bw._search(products, "12345"), [])


class EditionSearchRegressionTests(unittest.TestCase):
    def test_shows_both_advent_calendar_filenames_before_selection(self):
        base = "https://ravensburger.cloud/files/"
        original = base + "Mein%20gro%C3%9Fer%20Adventskalender.gme"
        revised = base + "Mein_gro%C3%9Fer_Adventskalender_RL.gme"
        title = "Mein gro\u00dfer Adventskalender"
        products = _fetch_products_from_category(
            FakeHtmlSession(f'<a href="{original}">Download</a><a href="{revised}">Download</a>'),
            {"title": f"{title} 49176 49232", "url": "https://service.ravensburger.de/advent"},
        )

        out = io.StringIO()
        with (
            patch.object(bw, "_load_catalog", return_value=products),
            patch.object(bw, "download_gme") as download,
            patch("builtins.input", side_effect=["Advent", "2", "y", "q"]),
            patch("sys.stdout", new=out),
        ):
            bw._run_interactive()

        listing = out.getvalue().split("  Selected:")[0].splitlines()
        self.assertIn(f"    [1] {title} \u2014 {title}.gme", listing)
        self.assertIn(f"    [2] {title} \u2014 Mein_gro\u00dfer_Adventskalender_RL.gme", listing)
        download.assert_called_once_with(revised, bw.DEFAULT_OUTPUT_DIR)

    def test_keeps_one_row_per_matching_url_without_losing_search_aliases(self):
        first = {"title": "Story", "number": "", "gme": "https://ravensburger.cloud/story.gme"}
        alias = dict(first, title="Story reprint", number="00758")
        other = dict(first, gme="https://ravensburger.cloud/other.gme")
        products = [first, other, first, alias]

        self.assertEqual(bw._search(products, "Story"), [first, other])
        self.assertEqual(bw._search(products, "00758"), [alias])

    def test_disambiguates_same_filename_even_when_only_the_query_differs(self):
        urls = [f"https://ravensburger.cloud/story.gme?edition={name}" for name in ("old", "new")]
        products = [{"title": "Story", "number": "00758", "gme": url} for url in urls]
        products.append({"title": "Story", "number": "12345", "gme": "https://ravensburger.cloud/b.gme"})

        self.assertEqual(
            bw._result_labels(products),
            [f"Story (00758) \u2014 {url}" for url in urls] + ["Story (12345)"],
        )

    def test_rejected_links_remain_distinguishable_without_exposing_their_urls(self):
        products = [
            {"title": "Story", "number": "", "gme": f"https://example.invalid/story.gme?data={n}"}
            for n in (1, 2)
        ]

        first, second = bw._result_labels(products)

        self.assertNotEqual(first, second)
        for label in (first, second):
            self.assertIn("example.invalid", label)
            self.assertNotIn("data=", label)


class BookwormExceptionHandlingTests(unittest.TestCase):
    def test_fetch_catalog_request_error_is_handled_friendly(self):
        out = io.StringIO()
        with patch.object(bw, "_load_catalog", side_effect=requests.RequestException("network down")):
            with patch("sys.stdout", new=out):
                code = bw._run_interactive()

        self.assertEqual(code, 1)
        self.assertIn("Error fetching catalog: network down", out.getvalue())

    def test_catalog_page_redirect_to_malformed_url_is_handled_friendly(self):
        transport = ScriptedTransport({catalog.CATALOG_URL: redirect_route("http://[bad")})
        with (
            patch("requests.adapters.HTTPAdapter.send", new=transport.send),
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            code = bw._run_interactive()

        self.assertEqual(code, bw.EXIT_FAILURE)
        self.assertIn("Error fetching catalog: Invalid IPv6 URL", out.getvalue())

    def test_fetch_catalog_unexpected_error_propagates(self):
        with patch.object(bw, "_load_catalog", side_effect=RuntimeError("bug")):
            with self.assertRaises(RuntimeError):
                bw._run_interactive()

    def test_download_value_error_is_handled_friendly(self):
        out = io.StringIO()
        products = [{"title": "Book", "number": "12345", "gme": "https://ravensburger.cloud/files/book.gme"}]

        with patch.object(bw, "_load_catalog", return_value=products):
            with patch.object(bw, "is_official_source", return_value=True):
                with patch.object(bw, "download_gme", side_effect=ValueError("bad target")):
                    with patch("builtins.input", side_effect=["book", "1", "y", "q"]):
                        with patch("sys.stdout", new=out):
                            bw._run_interactive()

        self.assertIn("Download failed: bad target", out.getvalue())

    def test_download_unexpected_error_propagates(self):
        products = [{"title": "Book", "number": "12345", "gme": "https://ravensburger.cloud/files/book.gme"}]

        with patch.object(bw, "_load_catalog", return_value=products):
            with patch.object(bw, "is_official_source", return_value=True):
                with patch.object(bw, "download_gme", side_effect=RuntimeError("bug")):
                    with patch("builtins.input", side_effect=["book", "1", "y"]):
                        with self.assertRaises(RuntimeError):
                            bw._run_interactive()


class BookwormInteractiveLoopTests(unittest.TestCase):
    def test_warns_before_confirming_overwrite_of_sanitized_filename(self):
        url = "https://ravensburger.cloud/files/My%20Book%3F.gme?version=2"
        product = {"title": "Book", "number": "", "gme": url}
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "My Book_.gme"
            target.write_bytes(b"original")
            for answer in ("", "y"):
                with (
                    self.subTest(answer=answer),
                    patch("requests.Session.get", return_value=FakeDownloadResponse(chunks=[b"new"])) as get,
                    patch("sys.stdin", io.StringIO(answer + "\n")),
                    patch("sys.stdout", new_callable=io.StringIO) as out,
                ):
                    bw._confirm_and_download(product, "Book", target.parent)
                    self.assertRegex(
                        out.getvalue(),
                        r"Warning: .*My Book_\.gme already exists.*\s+Overwrite\? \[y/N\]",
                    )
                    if answer == "y":
                        self.assertEqual(target.read_bytes(), b"new")
                    else:
                        get.assert_not_called()
                        self.assertEqual(target.read_bytes(), b"original")

    def test_new_file_keeps_normal_download_prompt(self):
        product = {"title": "Book", "number": "", "gme": "https://ravensburger.cloud/book.gme"}
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("sys.stdin", io.StringIO("\n")),
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            bw._confirm_and_download(product, "Book", Path(tmp))

        self.assertIn("Download? [y/N]", out.getvalue())
        self.assertNotIn("already exists", out.getvalue())

    def test_output_dir_option_saves_into_a_new_directory(self):
        products = [{"title": "Book", "number": "12345", "gme": "https://ravensburger.cloud/files/book.gme"}]
        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp) / "new" / "dir"
            with (
                patch.object(bw, "_load_catalog", return_value=products),
                patch("requests.Session.get", return_value=FakeDownloadResponse(chunks=[b"GAME"])),
                patch("builtins.input", side_effect=["book", "1", "y", "q"]),
                patch("sys.stdout", new_callable=io.StringIO),
            ):
                code = bw.main(["--output-dir", str(output_dir)])

            self.assertEqual(code, bw.EXIT_OK)
            self.assertEqual((output_dir / "book.gme").read_bytes(), b"GAME")

    def test_non_https_link_is_flagged_and_skipped_without_confirmation(self):
        url = "http://cdn.ravensburger.de/book.gme?data=tracking"
        products = [{"title": "Book", "number": "", "gme": url}]
        with (
            patch.object(bw, "_load_catalog", return_value=products),
            patch.object(bw, "download_gme") as download,
            patch("sys.stdin", io.StringIO("book\n1\nq\n")),
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            code = bw._run_interactive()

        self.assertEqual(code, bw.EXIT_OK)
        listing, selected = out.getvalue().split("  Selected:")
        self.assertIn("non-HTTPS", listing)
        self.assertIn("Skipped", selected)
        self.assertNotIn("tracking", out.getvalue())
        self.assertNotIn("Download failed", selected)
        self.assertNotIn("[y/N]", selected)
        download.assert_not_called()

    def test_malformed_host_does_not_interrupt_search_or_expose_the_url(self):
        valid = "https://ravensburger.cloud/story.gme"
        products = [
            {"title": "Story", "number": "", "gme": "https://[bad/story.gme?data=tracking"},
            {"title": "Story", "number": "", "gme": valid},
        ]
        with (
            patch.object(bw, "_load_catalog", return_value=products),
            patch.object(bw, "download_gme") as download,
            patch("builtins.input", side_effect=["story", "1", "story", "2", "y", "q"]),
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            code = bw._run_interactive()

        self.assertEqual(code, bw.EXIT_OK)
        self.assertIn("Unknown host (unofficial link 1)", out.getvalue())
        self.assertIn("Skipped \u2014 This URL", out.getvalue())
        self.assertNotIn("tracking", out.getvalue())
        download.assert_called_once_with(valid, bw.DEFAULT_OUTPUT_DIR)

    def test_download_statuses_use_markers_supported_by_stdout(self):
        products = [
            {"title": "Book", "number": "12345", "gme": "https://ravensburger.cloud/book.gme"},
            {"title": "Book", "number": "67890", "gme": "https://example.invalid/book.gme"},
        ]
        inputs = ["book", "1", "y", "book", "1", "y", "book", "2", "q"]
        for encoding, success, failure, warning, dash, filename in (
            ("cp1252", "[OK]", "[ERROR]", "[WARNING]", "\u2014", r"book-\u2603.gme"),
            ("ascii", "[OK]", "[ERROR]", "[WARNING]", "-", r"book-\u2603.gme"),
            ("utf-8", "\u2714", "\u2718", "\u26a0", "\u2014", "book-\u2603.gme"),
        ):
            with (
                self.subTest(encoding=encoding),
                io.TextIOWrapper(io.BytesIO(), encoding=encoding) as out,
                patch("sys.stdout", out),
                patch.object(bw, "fetch_catalog", return_value=products),
                patch("builtins.input", side_effect=inputs),
                patch.object(bw, "download_gme", side_effect=[Path("book-\u2603.gme"), OSError("disk full")]) as download,
            ):
                self.assertEqual(bw._run_interactive(), bw.EXIT_OK)
                out.seek(0)
                output = out.read()

                self.assertIn(f"{success} Saved to {filename}", output)
                self.assertEqual(output.count("Download failed:"), 1)
                self.assertIn(f"{failure} Download failed: disk full", output)
                self.assertIn(f"{warning} Skipped {dash} example.invalid", output)
                self.assertEqual(download.call_count, 2)

    def test_empty_catalog_fails_without_searching_when_retry_declined(self):
        for answer in ("n", "", EOFError):
            with (
                self.subTest(answer=answer),
                patch.object(bw, "fetch_catalog", return_value=[]) as fetch,
                patch("builtins.input", side_effect=[answer]) as prompt,
                patch("sys.stdout", new_callable=io.StringIO) as out,
            ):
                code = bw._run_interactive()

            self.assertEqual(code, bw.EXIT_FAILURE)
            fetch.assert_called_once()
            prompt.assert_called_once_with("  Retry loading the catalog? [y/N]: ")
            self.assertIn("Error fetching catalog: no products could be loaded.", out.getvalue())
            self.assertNotIn("Catalog loaded", out.getvalue())
            self.assertNotIn("No results found", out.getvalue())

    def test_empty_catalog_can_be_retried_until_products_are_loaded(self):
        products = [{"title": "Book", "number": "12345", "gme": "https://ravensburger.cloud/book.gme"}]
        with (
            patch.object(bw, "fetch_catalog", side_effect=[[], [], products]) as fetch,
            patch("builtins.input", side_effect=["y", "Y", "book", "b", "q"]) as prompt,
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            code = bw._run_interactive()

        self.assertEqual(code, bw.EXIT_OK)
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(prompt.call_count, 5)
        self.assertEqual(out.getvalue().count("no products could be loaded"), 2)
        self.assertEqual(out.getvalue().count("Catalog loaded"), 1)
        self.assertIn("Found 1 result(s):", out.getvalue())

    def test_retry_prompt_keyboard_interrupt_exits_with_interrupted_code(self):
        with (
            patch.object(bw, "fetch_catalog", return_value=[]),
            patch("builtins.input", side_effect=KeyboardInterrupt),
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            code = bw._run_interactive()

        self.assertEqual(code, bw.EXIT_INTERRUPTED)

    def test_no_categories_or_all_failed_categories_produce_startup_failure(self):
        categories = [{"title": "Missing", "url": "https://service.ravensburger.de/missing"}]
        for found_categories in ([], categories):
            with (
                self.subTest(categories=found_categories),
                patch.object(catalog, "_fetch_categories", return_value=found_categories),
                patch.object(catalog, "_fetch_products_from_category", side_effect=requests.RequestException("network down")),
                patch("builtins.input", return_value="n") as prompt,
                patch("sys.stdout", new_callable=io.StringIO) as out,
            ):
                code = bw._run_interactive()

            self.assertEqual(code, bw.EXIT_FAILURE)
            prompt.assert_called_once_with("  Retry loading the catalog? [y/N]: ")
            self.assertIn("Error fetching catalog: no products could be loaded.", out.getvalue())
            self.assertNotIn("Catalog loaded", out.getvalue())
            if found_categories:
                self.assertIn("Warning: Skipping category 'Missing': network down", out.getvalue())

    def test_partial_catalog_remains_searchable_after_category_failure(self):
        categories = [
            {"title": "Book", "url": "https://service.ravensburger.de/book"},
            {"title": "Missing", "url": "https://service.ravensburger.de/missing"},
        ]
        products = [{"title": "Book", "number": "12345", "gme": "https://ravensburger.cloud/book.gme"}]

        def fetch_category(session, category):
            if category["title"] == "Missing":
                raise requests.RequestException("network down")
            return products

        with (
            patch.object(catalog, "_fetch_categories", return_value=categories),
            patch.object(catalog, "_fetch_products_from_category", side_effect=fetch_category),
            patch("builtins.input", side_effect=["book", "b", "q"]),
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            code = bw._run_interactive()

        self.assertEqual(code, bw.EXIT_OK)
        self.assertIn("Warning: Skipping category 'Missing': network down", out.getvalue())
        self.assertIn("Catalog loaded", out.getvalue())
        self.assertIn("Found 1 result(s):", out.getvalue())
        self.assertNotIn("Error fetching catalog", out.getvalue())

    def test_quit_command_exits_cleanly(self):
        out = io.StringIO()
        products = [{"title": "Book", "number": "12345", "gme": "https://ravensburger.cloud/book.gme"}]

        with patch.object(bw, "_load_catalog", return_value=products):
            with patch("builtins.input", side_effect=["q"]):
                with patch("sys.stdout", new=out):
                    code = bw._run_interactive()

        self.assertEqual(code, 0)
        self.assertIn("Bye!", out.getvalue())

    def test_eof_at_each_prompt_exits_with_bye(self):
        products = [{"title": "Book", "number": "12345", "gme": "https://ravensburger.cloud/files/book.gme"}]
        for inputs in ([EOFError], ["book", EOFError], ["book", "1", EOFError]):
            with self.subTest(inputs=inputs):
                with (
                    patch.object(bw, "_load_catalog", return_value=products),
                    patch("builtins.input", side_effect=inputs),
                    patch("sys.stdout", new_callable=io.StringIO) as out,
                ):
                    code = bw._run_interactive()

                self.assertEqual(code, 0)
                self.assertIn("Bye!", out.getvalue())

    def test_keyboard_interrupt_at_search_prompt_exits_with_bye(self):
        out = io.StringIO()
        products = [{"title": "Book", "number": "12345", "gme": "https://ravensburger.cloud/book.gme"}]

        with patch.object(bw, "_load_catalog", return_value=products):
            with patch("builtins.input", side_effect=KeyboardInterrupt):
                with patch("sys.stdout", new=out):
                    code = bw._run_interactive()

        self.assertEqual(code, bw.EXIT_INTERRUPTED)
        self.assertIn("Bye!", out.getvalue())

    def test_keyboard_interrupt_at_selection_exits_gracefully(self):
        out = io.StringIO()
        products = [{"title": "Book", "number": "12345", "gme": "https://ravensburger.cloud/files/book.gme"}]

        with patch.object(bw, "_load_catalog", return_value=products):
            with patch("builtins.input", side_effect=["book", KeyboardInterrupt]):
                with patch("sys.stdout", new=out):
                    code = bw._run_interactive()

        self.assertEqual(code, bw.EXIT_INTERRUPTED)
        self.assertIn("Found 1 result(s):", out.getvalue())
        self.assertIn("Bye!", out.getvalue())

    def test_keyboard_interrupt_at_confirmation_exits_gracefully(self):
        out = io.StringIO()
        products = [{"title": "Book", "number": "12345", "gme": "https://ravensburger.cloud/files/book.gme"}]

        with patch.object(bw, "_load_catalog", return_value=products):
            with patch.object(bw, "is_official_source", return_value=True):
                with patch.object(bw, "download_gme") as mock_download:
                    with patch("builtins.input", side_effect=["book", "1", KeyboardInterrupt]):
                        with patch("sys.stdout", new=out):
                            code = bw._run_interactive()

        self.assertEqual(code, bw.EXIT_INTERRUPTED)
        self.assertIn("Selected: Book (12345)", out.getvalue())
        self.assertIn("Bye!", out.getvalue())
        mock_download.assert_not_called()

    def test_keyboard_interrupt_during_download_exits_with_130(self):
        url = "https://ravensburger.cloud/files/book.gme"
        products = [{"title": "Book", "number": "12345", "gme": url}]
        with (
            patch.object(bw, "_load_catalog", return_value=products),
            patch("builtins.input", side_effect=["book", "1", "y"]),
            patch.object(bw, "download_gme", side_effect=KeyboardInterrupt) as download,
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            code = bw.main([])

        download.assert_called_once_with(url, bw.DEFAULT_OUTPUT_DIR)
        self.assertEqual(code, 130)
        self.assertIn("Bye!", out.getvalue())

    def test_invalid_numeric_selection_prints_message_and_returns_to_search_loop(self):
        out = io.StringIO()
        products = [{"title": "Book", "number": "12345", "gme": "https://ravensburger.cloud/files/book.gme"}]

        with patch.object(bw, "_load_catalog", return_value=products):
            with patch.object(bw, "download_gme") as mock_download:
                with patch("builtins.input", side_effect=["book", "999", "q"]):
                    with patch("sys.stdout", new=out):
                        code = bw._run_interactive()

        self.assertEqual(code, 0)
        self.assertIn("Invalid selection.", out.getvalue())
        self.assertIn("Bye!", out.getvalue())
        mock_download.assert_not_called()

    def test_invalid_non_numeric_selection_prints_message_and_returns_to_search_loop(self):
        out = io.StringIO()
        products = [{"title": "Book", "number": "12345", "gme": "https://ravensburger.cloud/files/book.gme"}]

        with patch.object(bw, "_load_catalog", return_value=products):
            with patch.object(bw, "download_gme") as mock_download:
                with patch("builtins.input", side_effect=["book", "banana", "q"]):
                    with patch("sys.stdout", new=out):
                        code = bw._run_interactive()

        self.assertEqual(code, 0)
        self.assertIn("Invalid selection.", out.getvalue())
        self.assertIn("Bye!", out.getvalue())
        mock_download.assert_not_called()

    def test_cancelled_download_prints_message_and_skips_download(self):
        out = io.StringIO()
        products = [{"title": "Book", "number": "12345", "gme": "https://ravensburger.cloud/files/book.gme"}]

        with patch.object(bw, "_load_catalog", return_value=products):
            with patch.object(bw, "is_official_source", return_value=True):
                with patch.object(bw, "download_gme") as mock_download:
                    with patch("builtins.input", side_effect=["book", "1", "n", "q"]):
                        with patch("sys.stdout", new=out):
                            code = bw._run_interactive()

        self.assertEqual(code, 0)
        self.assertIn("URL:      https://ravensburger.cloud/files/book.gme", out.getvalue())
        self.assertIn("Download cancelled.", out.getvalue())
        self.assertIn("Bye!", out.getvalue())
        mock_download.assert_not_called()

    def test_rejected_source_shows_only_host_and_skips_download(self):
        out = io.StringIO()
        products = [{"title": "Book", "number": "12345", "gme": "https://example.invalid/book.gme?data=tracking"}]

        with patch.object(bw, "_load_catalog", return_value=products):
            with patch.object(bw, "download_gme") as mock_download:
                with patch("builtins.input", side_effect=["book", "1", "q"]):
                    with patch("sys.stdout", new=out):
                        code = bw._run_interactive()

        self.assertEqual(code, 0)
        self.assertIn(
            "Skipped \u2014 example.invalid is not an official Ravensburger domain.", out.getvalue()
        )
        self.assertNotIn("tracking", out.getvalue())
        mock_download.assert_not_called()


if __name__ == "__main__":
    unittest.main()