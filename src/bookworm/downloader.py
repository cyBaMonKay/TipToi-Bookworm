"""Downloads .gme files from the official Ravensburger CDN with a progress bar."""

import logging
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from tqdm import tqdm

from bookworm.http_session import build_session

ALLOWED_HOSTS = ("ravensburger.cloud", "ravensburger.de", "ravensburger.info")
ALLOWED_SCHEME = "https"
MAX_REDIRECTS = 5
REQUEST_TIMEOUT = 30
STREAM_CHUNK_SIZE = 8192
PROGRESS_UNIT_DIVISOR = 1024
PROGRESS_BAR_FORMAT = "{l_bar}{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}, {rate_fmt}]"

_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    "COM1",
    "COM2",
    "COM3",
    "COM4",
    "COM5",
    "COM6",
    "COM7",
    "COM8",
    "COM9",
    "LPT1",
    "LPT2",
    "LPT3",
    "LPT4",
    "LPT5",
    "LPT6",
    "LPT7",
    "LPT8",
    "LPT9",
}


def _cleanup_partial_download(temp_path: Path, fd: int | None = None) -> None:
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass

    try:
        temp_path.unlink()
    except FileNotFoundError:
        pass


def _sanitize_filename(filename: str) -> str:
    filename = re.sub(r'[<>:"/\\|?*]', "_", filename)
    filename = "".join(ch if ord(ch) >= 32 else "_" for ch in filename)
    filename = filename.strip(" .")
    if not filename:
        return ""

    stem, dot, suffix = filename.partition(".")
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        stem = f"_{stem}"
    return f"{stem}{dot}{suffix}" if dot else stem


def _derive_safe_filename(url: str) -> str:
    path = urlsplit(url).path
    filename = Path(path).name
    filename = requests.utils.unquote(filename)
    filename = Path(filename).name
    filename = _sanitize_filename(filename)
    return filename or "download.gme"


def _validate_gme_filename(filename: str) -> None:
    if Path(filename).suffix.lower() != ".gme":
        raise ValueError(f"Refusing download: expected a .gme file, got {filename!r}")


def _is_official_host(host: str) -> bool:
    return any(host == allowed or host.endswith("." + allowed) for allowed in ALLOWED_HOSTS)


def is_official_source(url: str) -> bool:
    """Return True if *url* uses HTTPS on an official Ravensburger domain."""
    parts = urlsplit(url)
    return parts.scheme == ALLOWED_SCHEME and _is_official_host(parts.hostname or "")


def _require_allowed_url(url: str, refusal: str) -> None:
    parts = urlsplit(url)
    if not _is_official_host(parts.hostname or ""):
        raise ValueError(f"{refusal} non-official host: {parts.hostname or url}")
    if parts.scheme != ALLOWED_SCHEME:
        raise ValueError(f"{refusal} non-HTTPS URL: {url}")


def _open_download_stream(session: requests.Session, url: str) -> requests.Response:
    """GET *url*, following at most MAX_REDIRECTS redirects manually.

    Each redirect target is validated before it is requested, so a disallowed
    host or scheme is never contacted.
    """
    current_url = url
    for _ in range(MAX_REDIRECTS + 1):
        resp = session.get(
            current_url, stream=True, timeout=REQUEST_TIMEOUT, allow_redirects=False
        )
        location = session.get_redirect_target(resp)
        if location is None:
            return resp

        resp.close()
        current_url = urljoin(current_url, location)
        _require_allowed_url(current_url, "Refusing redirect to")

    raise requests.TooManyRedirects(f"Exceeded {MAX_REDIRECTS} redirects")


def _progress_total(content_length: str | None) -> int | None:
    if content_length is None:
        return None

    # Allow up to 20 significant digits (enough for a 64-bit byte count).
    match = re.fullmatch(r"0*([0-9]{1,20})", content_length.strip(" \t"))
    if match:
        return int(match[1])

    logging.getLogger(__name__).warning("Ignoring invalid Content-Length; download size unknown.")
    return None


def download_destination(url: str, target_dir: Path) -> Path:
    """Return the validated local path without starting a download."""
    _require_allowed_url(url, "Refusing download from")

    filename = _derive_safe_filename(url)
    _validate_gme_filename(filename)
    dest = (target_dir / filename).resolve()
    if not dest.is_relative_to(target_dir.resolve()):
        raise ValueError(f"Refusing to write outside target directory: {dest}")
    return dest


def download_gme(url: str, target_dir: Path) -> Path:
    """Download a .gme file to *target_dir* and return the resulting path.

    *target_dir* is created if needed. The URL and every redirect target must
    use HTTPS on an official host. Requests that fail before the transfer starts
    are retried with backoff (see bookworm.http_session); a transfer that breaks
    off midway is not.
    """
    dest = download_destination(url, target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    fd, temp_path_str = tempfile.mkstemp(
        dir=str(target_dir.resolve()),
        prefix=f".{dest.name}.",
        suffix=".part",
    )
    temp_path = Path(temp_path_str)
    fd_to_close: int | None = fd
    cleanup_needed = True

    try:
        with build_session() as session, _open_download_stream(session, url) as resp:
            resp.raise_for_status()
            total = _progress_total(resp.headers.get("content-length"))

            with os.fdopen(fd_to_close, "wb") as f, tqdm(
                desc=dest.name,
                total=total,
                unit="B",
                unit_scale=True,
                unit_divisor=PROGRESS_UNIT_DIVISOR,
                bar_format=PROGRESS_BAR_FORMAT if total is not None else None,
            ) as bar:
                fd_to_close = None
                for chunk in resp.iter_content(chunk_size=STREAM_CHUNK_SIZE):
                    written = f.write(chunk)
                    bar.update(written)

        os.replace(temp_path, dest)
        cleanup_needed = False
    except requests.RequestException:
        _cleanup_partial_download(temp_path, fd_to_close)
        cleanup_needed = False
        raise
    except OSError:
        _cleanup_partial_download(temp_path, fd_to_close)
        cleanup_needed = False
        raise
    finally:
        if cleanup_needed:
            _cleanup_partial_download(temp_path, fd_to_close)

    return dest
