import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from support import (
    FakeDownloadResponse,
    ScriptedTransport,
    ensure_src_on_path,
    payload_route,
    redirect_route,
)

ensure_src_on_path()

import bookworm.downloader as downloader
import bookworm.http_session as http_session
from bookworm.downloader import download_gme, is_official_source

OFFICIAL_URL = "https://ravensburger.cloud/files/game.gme"


class DownloadFilenameSafetyTests(unittest.TestCase):
    def test_official_source_validation_matrix(self):
        cases = [
            ("https://ravensburger.cloud/files/game.gme", True, "exact host match"),
            ("https://cdn.ravensburger.de/files/game.gme", True, "subdomain match"),
            ("http://ravensburger.cloud/files/game.gme", False, "plaintext URL"),
            ("//cdn.ravensburger.de/files/game.gme", False, "missing scheme"),
            ("https://RAVENSBURGER.CLOUD/files/game.gme", True, "uppercase host handling"),
            ("https://ravensburger.cloud./files/game.gme", False, "trailing-dot host behavior"),
            ("https://evilravensburger.cloud/files/game.gme", False, "disallowed lookalike"),
            ("not a url", False, "malformed URL"),
            ("https://", False, "malformed URL with empty host"),
        ]

        for url, expected, scenario in cases:
            with self.subTest(scenario=scenario, url=url):
                self.assertEqual(is_official_source(url), expected)

    @patch("bookworm.downloader.requests.Session.get")
    def test_uses_path_basename_not_query_or_fragment(self, mock_get):
        mock_get.return_value = FakeDownloadResponse()
        with tempfile.TemporaryDirectory() as tmp:
            dest = download_gme(
                "https://ravensburger.cloud/files/game%20name.gme?file=evil.txt#frag",
                Path(tmp),
            )
        self.assertEqual(dest.name, "game name.gme")

    @patch("bookworm.downloader.requests.Session.get")
    def test_sanitizes_windows_invalid_characters(self, mock_get):
        mock_get.return_value = FakeDownloadResponse()
        with tempfile.TemporaryDirectory() as tmp:
            dest = download_gme(
                "https://ravensburger.cloud/files/ba%3Cd%3E%3Aname%3F.gme",
                Path(tmp),
            )
        self.assertEqual(dest.name, "ba_d__name_.gme")

    @patch("bookworm.downloader.requests.Session.get")
    def test_fallback_filename_when_path_basename_empty(self, mock_get):
        mock_get.return_value = FakeDownloadResponse()
        with tempfile.TemporaryDirectory() as tmp:
            dest = download_gme("https://ravensburger.cloud/?x=1", Path(tmp))
        self.assertEqual(dest.name, "download.gme")

    @patch("bookworm.downloader.requests.Session.get")
    def test_rejects_non_official_hosts(self, mock_get):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "non-official host"):
                download_gme("https://example.test/files/game.gme", Path(tmp))
        mock_get.assert_not_called()

    @patch("bookworm.downloader.requests.Session.get")
    def test_rejects_non_gme_paths_on_official_hosts(self, mock_get):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, r"expected a \.gme file"):
                download_gme("https://ravensburger.cloud/files/game.txt", Path(tmp))
        mock_get.assert_not_called()

    @patch("bookworm.downloader.requests.Session.get")
    def test_rejects_sibling_directory_with_same_prefix(self, mock_get):
        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp) / "b"
            filename = str(Path("..") / "bc" / "game.gme")
            with patch.object(downloader, "_derive_safe_filename", return_value=filename):
                with self.assertRaisesRegex(ValueError, "outside target directory"):
                    download_gme(OFFICIAL_URL, target_dir)
            self.assertFalse(target_dir.exists())
        mock_get.assert_not_called()

    @patch("bookworm.downloader.requests.Session.get")
    def test_allows_official_subdomains(self, mock_get):
        mock_get.return_value = FakeDownloadResponse()
        with tempfile.TemporaryDirectory() as tmp:
            dest = download_gme("https://cdn.ravensburger.de/files/game.gme", Path(tmp))
        self.assertEqual(dest.name, "game.gme")

    @patch("bookworm.downloader.requests.Session.get")
    def test_closes_response_when_request_fails(self, mock_get):
        response = FakeDownloadResponse(status_error=requests.HTTPError("boom"))
        mock_get.return_value = response

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(requests.HTTPError):
                download_gme("https://ravensburger.cloud/files/game.gme", Path(tmp))

        self.assertTrue(response.closed)

    @patch("bookworm.downloader.requests.Session.get")
    def test_skips_keep_alive_empty_chunks_without_error(self, mock_get):
        mock_get.return_value = FakeDownloadResponse(chunks=[b"ab", b"", b"c", b""])

        with tempfile.TemporaryDirectory() as tmp:
            dest = download_gme("https://ravensburger.cloud/files/game.gme", Path(tmp))
            self.assertEqual(dest.read_bytes(), b"abc")

    @patch("bookworm.downloader.tqdm")
    @patch("bookworm.downloader.requests.Session.get")
    def test_uses_elapsed_and_remaining_time_progress_format(self, mock_get, mock_tqdm):
        mock_get.return_value = FakeDownloadResponse(chunks=[b"ab", b"c"])
        mock_tqdm.return_value.__enter__.return_value = Mock()

        with tempfile.TemporaryDirectory() as tmp:
            download_gme("https://ravensburger.cloud/files/game.gme", Path(tmp))

        self.assertEqual(mock_tqdm.call_args.kwargs["total"], 3)
        self.assertEqual(
            mock_tqdm.call_args.kwargs["bar_format"],
            downloader.PROGRESS_BAR_FORMAT,
        )
        self.assertIn("{remaining}", downloader.PROGRESS_BAR_FORMAT)

    @patch("bookworm.downloader.tqdm")
    @patch("bookworm.downloader.requests.Session.get")
    def test_missing_content_length_is_distinct_from_zero(self, mock_get, mock_tqdm):
        for headers, body, total in [({}, b"abc", None), ({"content-length": "0"}, b"", 0)]:
            with self.subTest(headers=headers), tempfile.TemporaryDirectory() as tmp:
                response = FakeDownloadResponse(body=body)
                response.headers = headers
                mock_get.return_value = response

                dest = download_gme(OFFICIAL_URL, Path(tmp))

                self.assertEqual(mock_tqdm.call_args.kwargs["total"], total)
                self.assertEqual(dest.read_bytes(), body)

    @patch("bookworm.downloader.tqdm")
    @patch("bookworm.downloader.requests.Session.get")
    def test_malformed_content_length_warns_and_streams_without_total(self, mock_get, mock_tqdm):
        for value in ("oops", "", "-1", "1_000", "9" * 5000):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp:
                response = FakeDownloadResponse(chunks=[b"ab", b"c"])
                response.headers["content-length"] = value
                mock_get.return_value = response

                with self.assertLogs(downloader.__name__, level="WARNING") as logs:
                    dest = download_gme(OFFICIAL_URL, Path(tmp))

                self.assertIn("Content-Length", logs.output[0])
                self.assertIsNone(mock_tqdm.call_args.kwargs["total"])
                self.assertIsNone(mock_tqdm.call_args.kwargs["bar_format"])
                self.assertEqual(dest.read_bytes(), b"abc")

    @patch("bookworm.downloader.requests.Session.get")
    def test_interrupted_stream_never_leaves_final_or_temp_file(self, mock_get):
        # Simulate mid-stream failure and assert cleanup of both final and temp artifacts.
        response = FakeDownloadResponse(
            chunks=[b"abc"],
            iter_error=requests.ConnectionError("stream interrupted"),
        )
        mock_get.return_value = response

        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp)
            expected_dest = target_dir / "game.gme"

            with self.assertRaisesRegex(requests.ConnectionError, "interrupted"):
                download_gme("https://ravensburger.cloud/files/game.gme", target_dir)

            self.assertFalse(expected_dest.exists())
            self.assertEqual(list(target_dir.glob(".game.gme.*.part")), [])

        self.assertTrue(response.closed)

    @patch("bookworm.downloader.requests.Session.get")
    def test_successful_download_uses_atomic_replace_into_final_name(self, mock_get):
        # Verify we write via temp file and publish with a single atomic replace.
        mock_get.return_value = FakeDownloadResponse(chunks=[b"ab", b"cd"])

        with tempfile.TemporaryDirectory() as tmp:
            with patch("bookworm.downloader.os.replace", wraps=downloader.os.replace) as mock_replace:
                dest = download_gme("https://ravensburger.cloud/files/game.gme", Path(tmp))

            self.assertTrue(dest.exists())
            self.assertEqual(dest.read_bytes(), b"abcd")
            self.assertEqual(mock_replace.call_count, 1)

            source_tmp, destination = mock_replace.call_args.args
            self.assertEqual(Path(destination), dest)
            self.assertTrue(Path(source_tmp).name.startswith(".game.gme."))
            self.assertEqual(Path(source_tmp).suffix, ".part")
            self.assertFalse(Path(source_tmp).exists())

    @patch("bookworm.downloader.os.fdopen", side_effect=OSError("disk full"))
    @patch("bookworm.downloader.requests.Session.get")
    def test_raises_filesystem_error_when_write_fails(self, mock_get, mock_fdopen):
        mock_get.return_value = FakeDownloadResponse()

        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp)
            with self.assertRaisesRegex(OSError, "disk full"):
                download_gme("https://ravensburger.cloud/files/game.gme", target_dir)

            self.assertFalse((target_dir / "game.gme").exists())
            self.assertEqual(list(target_dir.glob(".game.gme.*.part")), [])

        mock_fdopen.assert_called_once()

    @patch("bookworm.downloader.os.replace", side_effect=OSError("replace failed"))
    @patch("bookworm.downloader.requests.Session.get")
    def test_replace_failure_removes_partial_temp_file(self, mock_get, mock_replace):
        mock_get.return_value = FakeDownloadResponse(chunks=[b"abc"])

        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp)
            with self.assertRaisesRegex(OSError, "replace failed"):
                download_gme("https://ravensburger.cloud/files/game.gme", target_dir)

            self.assertFalse((target_dir / "game.gme").exists())
            self.assertEqual(list(target_dir.glob(".game.gme.*.part")), [])

        mock_replace.assert_called_once()

    @patch("bookworm.downloader.requests.Session.get", side_effect=requests.Timeout("timed out"))
    def test_raises_network_error_when_request_fails_before_response(self, mock_get):
        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp)
            with self.assertRaisesRegex(requests.Timeout, "timed out"):
                download_gme("https://ravensburger.cloud/files/game.gme", target_dir)

            self.assertFalse((target_dir / "game.gme").exists())
            self.assertEqual(list(target_dir.glob(".game.gme.*.part")), [])

        mock_get.assert_called_once()


class DownloadTransportPolicyTests(unittest.TestCase):
    """Run requests' real session logic over a scripted, offline HTTPAdapter."""

    def _download(self, transport, url, target_dir):
        with patch("requests.adapters.HTTPAdapter.send", new=transport.send):
            return download_gme(url, target_dir)

    def test_follows_official_redirects_resolving_relative_locations(self):
        transport = ScriptedTransport({
            OFFICIAL_URL: redirect_route("../cdn/v2/game.gme", status=301),
            "https://ravensburger.cloud/cdn/v2/game.gme": redirect_route(
                "//cdn.ravensburger.de/blob?id=7", status=307
            ),
            "https://cdn.ravensburger.de/blob?id=7": payload_route(b"GAME"),
        })

        with tempfile.TemporaryDirectory() as tmp:
            dest = self._download(transport, OFFICIAL_URL, Path(tmp))
            self.assertEqual(dest.name, "game.gme")
            self.assertEqual(dest.read_bytes(), b"GAME")

        self.assertEqual(
            transport.calls,
            [
                OFFICIAL_URL,
                "https://ravensburger.cloud/cdn/v2/game.gme",
                "https://cdn.ravensburger.de/blob?id=7",
            ],
        )

    def test_rejects_disallowed_targets_without_contacting_them_or_touching_files(self):
        plaintext_url = "http://ravensburger.cloud/files/game.gme"
        cases = [
            (
                "off-domain redirect",
                OFFICIAL_URL,
                {OFFICIAL_URL: redirect_route("https://example.invalid/payload.gme")},
                "redirect to non-official host: example.invalid",
                [OFFICIAL_URL],
            ),
            (
                "HTTPS-to-HTTP redirect downgrade",
                OFFICIAL_URL,
                {OFFICIAL_URL: redirect_route(plaintext_url)},
                "redirect to non-HTTPS URL",
                [OFFICIAL_URL],
            ),
            (
                "plaintext initial URL",
                plaintext_url,
                {},
                "download from non-HTTPS URL",
                [],
            ),
        ]

        for scenario, url, routes, error, expected_calls in cases:
            with self.subTest(scenario=scenario):
                transport = ScriptedTransport(routes)
                with tempfile.TemporaryDirectory() as tmp:
                    target_dir = Path(tmp)
                    existing = target_dir / "game.gme"
                    existing.write_bytes(b"OLD")

                    with self.assertRaisesRegex(ValueError, error):
                        self._download(transport, url, target_dir)

                    self.assertEqual(existing.read_bytes(), b"OLD")
                    self.assertEqual(list(target_dir.iterdir()), [existing])
                self.assertEqual(transport.calls, expected_calls)

    def test_redirect_count_is_bounded(self):
        def hop_url(hop):
            return f"https://ravensburger.cloud/hop{hop}.gme"

        for redirects, should_succeed in [
            (downloader.MAX_REDIRECTS, True),
            (downloader.MAX_REDIRECTS + 1, False),
        ]:
            with self.subTest(redirects=redirects):
                routes = {hop_url(hop): redirect_route(f"/hop{hop + 1}.gme") for hop in range(redirects)}
                routes[hop_url(redirects)] = payload_route(b"GAME")
                transport = ScriptedTransport(routes)

                with tempfile.TemporaryDirectory() as tmp:
                    target_dir = Path(tmp)
                    if should_succeed:
                        dest = self._download(transport, hop_url(0), target_dir)
                        self.assertEqual(dest.read_bytes(), b"GAME")
                    else:
                        with self.assertRaises(requests.TooManyRedirects):
                            self._download(transport, hop_url(0), target_dir)
                        self.assertEqual(list(target_dir.iterdir()), [])

                self.assertEqual(len(transport.calls), downloader.MAX_REDIRECTS + 1)


class _StatusSequenceHandler(BaseHTTPRequestHandler):
    """Answers each GET with the server's next status; 200 carries a payload."""

    def do_GET(self):
        self.server.paths.append(self.path)
        status = self.server.statuses.pop(0)
        body = b"GAME" if status == 200 else b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class DownloadRetryTests(unittest.TestCase):
    """Run the real urllib3 retry logic against a local server."""

    def _serve(self, *statuses):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _StatusSequenceHandler)
        server.statuses = list(statuses)
        server.paths = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        for patcher in (
            patch.multiple(downloader, ALLOWED_HOSTS=("127.0.0.1",), ALLOWED_SCHEME="http"),
            patch.dict(os.environ, {"no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return server, f"http://127.0.0.1:{server.server_port}/files/game.gme"

    def test_retries_transient_server_error(self):
        server, url = self._serve(503, 200)

        with tempfile.TemporaryDirectory() as tmp:
            dest = download_gme(url, Path(tmp))
            self.assertEqual(dest.read_bytes(), b"GAME")

        self.assertEqual(server.paths, ["/files/game.gme"] * 2)

    def test_gives_up_after_max_retries_without_leaving_files(self):
        server, url = self._serve(503, 503)

        with (
            patch.object(http_session, "MAX_RETRIES", 1),
            tempfile.TemporaryDirectory() as tmp,
        ):
            with self.assertRaises(requests.exceptions.RetryError):
                download_gme(url, Path(tmp))
            self.assertEqual(list(Path(tmp).iterdir()), [])

        self.assertEqual(len(server.paths), 2)


if __name__ == "__main__":
    unittest.main()
