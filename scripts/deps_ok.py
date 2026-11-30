"""Used by start.bat / start.sh, run with the .venv's Python.

Exit 0 if the virtual environment has every library autobot needs AND pyproject.toml has not
changed since the last install. Otherwise print why and exit 1, so the launcher reinstalls.
`--write` records the current pyproject.toml fingerprint after a successful install.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAMP = Path(sys.prefix) / "autobot-deps.sha256"


def fingerprint() -> str:
    return hashlib.sha256((ROOT / "pyproject.toml").read_bytes()).hexdigest()


def main() -> int:
    if sys.prefix == sys.base_prefix:
        print("not running inside a virtual environment")
        return 1
    if sys.argv[1:] == ["--write"]:
        STAMP.write_text(fingerprint(), encoding="ascii")
        return 0
    try:
        import dotenv  # noqa: F401
        import eth_abi  # noqa: F401
        import fastapi  # noqa: F401
        import uvicorn  # noqa: F401
        from eth_utils import keccak

        keccak(b"")  # fails if the keccak backend (pycryptodome) is missing

        import autobot.__main__  # noqa: F401  (only importable once `pip install -e .` has run)
    except Exception as exc:  # noqa: BLE001  any import problem means: reinstall
        print(f"missing library: {exc}")
        return 1
    if not STAMP.is_file() or STAMP.read_text(encoding="ascii").strip() != fingerprint():
        print("library list changed since the last install")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
