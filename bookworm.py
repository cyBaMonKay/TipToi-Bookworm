"""Run TipToi-Bookworm from repository root without installation."""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path
from typing import Literal, NamedTuple, TypedDict
from urllib.parse import unquote, urlsplit

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_INTERRUPTED = 130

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


def _ensure_src_on_path() -> None:
    repo_root = Path(__file__).resolve().parent
    src_dir = repo_root / "src"
    src_path = str(src_dir)
    if src_path not in sys.path:
        sys.path.insert(0, src_path)


_ensure_src_on_path()

# When imported as the module named 'bookworm', sys.modules['bookworm'] already
# points here before any bookworm.* submodule imports can resolve (because this
# .py file shadows the src/bookworm/ package).  Temporarily step aside so that
# the package in src/ is found, then restore ourselves.
if __name__ != "__main__":
    _self = sys.modules.pop(__name__, None)
    try:
        from bookworm.catalog import fetch_catalog
        from bookworm.downloader import ALLOWED_SCHEME, download_destination, download_gme, is_official_source
        from bookworm.types import Product
    finally:
        if _self is not None:
            sys.modules[__name__] = _self
    del _self
else:
    from bookworm.catalog import fetch_catalog
    from bookworm.downloader import ALLOWED_SCHEME, download_destination, download_gme, is_official_source
    from bookworm.types import Product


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


def _confirm_and_download(chosen: Product, label: str) -> bool:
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
        target_dir = Path.cwd()
        destination = download_destination(chosen["gme"], target_dir)
        prompt = "  Download? [y/N]: "
        if destination.is_file():
            print(f"  Warning: {_stdout_text(str(destination))} already exists and will be overwritten.")
            prompt = "  Overwrite? [y/N]: "

        if input(prompt).strip().lower() != CONFIRM_DOWNLOAD:
            print(DOWNLOAD_CANCELLED_MESSAGE)
            return True

        destination = download_gme(chosen["gme"], target_dir)
    except (requests.RequestException, OSError, ValueError) as exc:
        marker = _stdout_text("\u2718", "[ERROR]")
        print(f"\n  {marker} Download failed: {_stdout_text(str(exc))}\n")
    else:
        marker = _stdout_text("\u2714", "[OK]")
        print(f"\n  {marker} Saved to {_stdout_text(str(destination))}\n")
    return True


def _run_interactive() -> int:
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
            _confirm_and_download(results[selected_index], labels[selected_index])
        except EOFError:
            print(f"\n{BYE_MESSAGE}")
            return EXIT_OK
        except KeyboardInterrupt:
            print(f"\n{BYE_MESSAGE}")
            return EXIT_INTERRUPTED


def main() -> int:
    _ensure_src_on_path()

    # Keep a safe help mode for uninstalled repo execution.
    if len(sys.argv) > 1 and sys.argv[1] in {"-h", "--help"}:
        print("TipToi-Bookworm repository launcher")
        print("Run the interactive downloader directly from this checkout.")
        print()
        print("Usage:")
        print("  python bookworm.py [--help]")
        print()
        print("Options:")
        print("  -h, --help    Show this help message and exit")
        print()
        print("Exit codes:")
        print("  0   success (--help, q, or end of input)")
        print("  130 interrupted (Ctrl+C)")
        print("  1   launcher or runtime startup failure")
        return EXIT_OK

    try:
        result = _run_interactive()
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)

    if isinstance(result, int):
        return result
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())