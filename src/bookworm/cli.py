"""Interactive command-line interface of TipToi-Bookworm."""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from pathlib import Path
from typing import Literal, NamedTuple, TypedDict
from urllib.parse import unquote, urlsplit

from bookworm.catalog import fetch_catalog
from bookworm.downloader import ALLOWED_SCHEME, download_destination, download_gme, is_official_source
from bookworm.types import Product

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2  # argparse's exit status for invalid command-line arguments
EXIT_INTERRUPTED = 130

PROG = "python bookworm.py"
DESCRIPTION = "Search the official Ravensburger catalog and download TipToi audio files (.gme)."
EXIT_CODES_HELP = f"""\
exit codes:
  {EXIT_OK:<4} success (--help, q, or end of input)
  {EXIT_FAILURE:<4} launcher or runtime startup failure
  {EXIT_USAGE:<4} invalid command-line arguments
  {EXIT_INTERRUPTED:<4} interrupted (Ctrl+C)
"""
# Relative, so downloads go to the working directory current at download time.
DEFAULT_OUTPUT_DIR = Path()

QUIT_COMMAND = "q"
BACK_COMMAND = "b"
CONFIRM_DOWNLOAD = "y"

BYE_MESSAGE = "  Bye!"
INVALID_SELECTION_MESSAGE = "  Invalid selection.\n"
DOWNLOAD_CANCELLED_MESSAGE = "  Download cancelled.\n"

BANNER = r"""
 _____ _     _____     _   ___            _
|_   _(_)_ _|_   _|__ (_) | _ ) ___  ___ | |____ __ _____ _ _ _ __
  | | | | '_ \| |/ _ \| | | _ \/ _ \/ _ \| / /\ V  V / _ \ '_| '  \
  |_| |_| .__/|_|\___/|_| |___/\___/\___/|_\_\\_/\_/\___/_| |_|_|_|
        |_|
"""


class QueryPromptResult(TypedDict):
    action: Literal["quit", "continue", "search"]
    query: str


class SelectionParseResult(TypedDict):
    action: Literal["back", "invalid", "selected"]
    index: int | None


class _SourceInfo(NamedTuple):
    official: bool
    host: str | None
    filename: str
    non_https: bool = False


def _normalize_exit_code(code: object) -> int:
    if code is None:
        return EXIT_OK
    if isinstance(code, int):
        return code
    return EXIT_FAILURE


def _stdout_text(text: str, fallback: str | None = None) -> str:
    encoding = getattr(sys.stdout, "encoding", None)
    if not encoding:
        return text
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        if fallback is not None:
            return fallback
        return text.encode(encoding, errors="backslashreplace").decode(encoding)
    return text


def _load_catalog() -> list[Product]:
    ellipsis = _stdout_text("\u2026", "...")
    print(f"  Fetching product catalog from Ravensburger {ellipsis}")
    print()

    products = fetch_catalog(
        on_progress=lambda cur, tot: print(
            f"\r  Loading catalog {ellipsis} {cur}/{tot} categories", end="", flush=True
        ),
        on_warning=lambda msg: print(f"\n  Warning: {_stdout_text(msg)}"),
    )

    if not products:
        return products

    file_count = len({product["gme"] for product in products})
    dash = _stdout_text("\u2014", "-")
    print(f"\r  Catalog loaded {dash} {file_count} audio files available.          ")
    print()
    return products


def _search(products: list[Product], term: str) -> list[Product]:
    term_lower = term.lower()
    matches: dict[str, Product] = {}
    for product in products:
        if term_lower in product["title"].lower() or term_lower in product.get("number", "").lower():
            matches.setdefault(product["gme"], product)
    return list(matches.values())


def _source_info(url: str) -> _SourceInfo:
    try:
        parts = urlsplit(url)
        host = parts.hostname
        official = is_official_source(url)
    except ValueError:
        return _SourceInfo(False, None, "")
    filename = unquote(parts.path.rsplit("/", 1)[-1])
    return _SourceInfo(official, host, filename, parts.scheme != ALLOWED_SCHEME)


def _result_labels(results: list[Product]) -> list[str]:
    labels = [
        f"{item['title']} ({item['number']})" if item["number"] else item["title"]
        for item in results
    ]
    label_counts = Counter(labels)
    sources = [_source_info(item["gme"]) for item in results]
    filename_counts = Counter((labels[i], source.filename) for i, source in enumerate(sources))
    for i, source in enumerate(sources):
        label = labels[i]
        name = source.filename
        if source.non_https:
            detail = f"non-HTTPS link {i + 1}"
        elif label_counts[label] == 1:
            continue
        elif not source.official:
            host = source.host or "Unknown host"
            detail = f"{host} (unofficial link {i + 1})"
        elif name and name.isprintable() and filename_counts[label, name] == 1:
            detail = name
        else:
            detail = results[i]["gme"]
        labels[i] = f"{label} \u2014 {detail}"
    return labels


def _prompt_query() -> QueryPromptResult:
    query = input(f"  Enter search term (or '{QUIT_COMMAND}' to quit): ").strip()

    if query.lower() == QUIT_COMMAND:
        return {"action": "quit", "query": ""}
    if not query:
        return {"action": "continue", "query": ""}
    return {"action": "search", "query": query}


def _prompt_selection() -> str:
    return input(f"  Select a number to download (or '{BACK_COMMAND}' to go back): ").strip()


def _parse_selection(selection: str, result_count: int) -> SelectionParseResult:
    if selection.lower() == BACK_COMMAND:
        return {"action": "back", "index": None}

    try:
        index = int(selection) - 1
        if index < 0 or index >= result_count:
            raise ValueError
    except ValueError:
        return {"action": "invalid", "index": None}

    return {"action": "selected", "index": index}


def _confirm_and_download(chosen: Product, label: str, output_dir: Path) -> bool:
    import requests

    print(f"\n  Selected: {_stdout_text(label)}")

    source = _source_info(chosen["gme"])
    if not source.official:
        host = source.host or "This URL"
        warning = _stdout_text("\u26a0", "[WARNING]")
        dash = _stdout_text("\u2014", "-")
        if source.non_https:
            print(f"  {warning} Skipped {dash} downloads require HTTPS.\n")
        else:
            print(f"  {warning} Skipped {dash} {_stdout_text(host)} is not an official Ravensburger domain.\n")
        return True

    print(f"  URL:      {_stdout_text(chosen['gme'])}")

    try:
        destination = download_destination(chosen["gme"], output_dir)
        prompt = "  Download? [y/N]: "
        if destination.is_file():
            print(f"  Warning: {_stdout_text(str(destination))} already exists and will be overwritten.")
            prompt = "  Overwrite? [y/N]: "

        if input(prompt).strip().lower() != CONFIRM_DOWNLOAD:
            print(DOWNLOAD_CANCELLED_MESSAGE)
            return True

        destination = download_gme(chosen["gme"], output_dir)
    except (requests.RequestException, OSError, ValueError) as exc:
        marker = _stdout_text("\u2718", "[ERROR]")
        print(f"\n  {marker} Download failed: {_stdout_text(str(exc))}\n")
    else:
        marker = _stdout_text("\u2714", "[OK]")
        print(f"\n  {marker} Saved to {_stdout_text(str(destination))}\n")
    return True


def _run_interactive(output_dir: Path = DEFAULT_OUTPUT_DIR) -> int:
    import requests

    print(BANNER)

    while True:
        try:
            products = _load_catalog()
        except (requests.RequestException, OSError, ValueError) as exc:
            print(f"\n  Error fetching catalog: {_stdout_text(str(exc))}")
            return EXIT_FAILURE

        if products:
            break

        print("\n  Error fetching catalog: no products could be loaded.")
        try:
            retry = input("  Retry loading the catalog? [y/N]: ").strip().lower()
        except EOFError:
            return EXIT_FAILURE
        except KeyboardInterrupt:
            print(f"\n{BYE_MESSAGE}")
            return EXIT_INTERRUPTED
        if retry != "y":
            return EXIT_FAILURE

    while True:
        try:
            query_result = _prompt_query()
            if query_result["action"] == "quit":
                print(BYE_MESSAGE)
                return EXIT_OK
            if query_result["action"] == "continue":
                continue

            results = _search(products, query_result["query"])

            if not results:
                print("  No results found.\n")
                continue

            print(f"\n  Found {len(results)} result(s):\n")
            labels = _result_labels(results)
            for index, label in enumerate(labels, 1):
                print(f"    [{index}] {_stdout_text(label)}")
            print()

            selection = _prompt_selection()
            selection_result = _parse_selection(selection, len(results))

            if selection_result["action"] == "back":
                print()
                continue

            if selection_result["action"] == "invalid":
                print(INVALID_SELECTION_MESSAGE)
                continue

            selected_index = selection_result["index"]
            if selected_index is None:
                print(INVALID_SELECTION_MESSAGE)
                continue
            _confirm_and_download(results[selected_index], labels[selected_index], output_dir)
        except EOFError:
            print(f"\n{BYE_MESSAGE}")
            return EXIT_OK
        except KeyboardInterrupt:
            print(f"\n{BYE_MESSAGE}")
            return EXIT_INTERRUPTED


def _output_dir(value: str) -> Path:
    # Unlike Path.expanduser, os.path.expanduser leaves an unknown "~user" unchanged instead of raising.
    path = Path(os.path.expanduser(value))
    if path.exists() and not path.is_dir():
        raise argparse.ArgumentTypeError(f"not a directory: {value}")
    return path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=DESCRIPTION,
        epilog=EXIT_CODES_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=_output_dir,
        default=DEFAULT_OUTPUT_DIR,
        metavar="DIR",
        help="save downloads to DIR, created if needed (default: current directory)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the interactive downloader with *argv* (default: sys.argv[1:]) and return the exit code."""
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:
        # --help, or a usage error that argparse already reported on stderr.
        return _normalize_exit_code(exc.code)

    try:
        result = _run_interactive(args.output_dir)
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)

    if isinstance(result, int):
        return result
    return EXIT_OK
