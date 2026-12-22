"""Run TipToi-Bookworm from the repository root without installation."""

import sys
from pathlib import Path


def _ensure_src_on_path() -> None:
    # This script shares its name with the src/bookworm package, so src must come
    # before the script's directory for 'import bookworm' to find the package.
    src_path = str(Path(__file__).resolve().parent / "src")
    sys.path[:] = [src_path, *(entry for entry in sys.path if entry != src_path)]


if __name__ == "__main__":
    _ensure_src_on_path()
    from bookworm.cli import main

    raise SystemExit(main())
