"""Runs the real command line in a subprocess, the way a user would, on whatever OS runs the tests."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def cli(args: list[str], tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if k != "TRADING_MODE"}
    full_env = {**base, "PYTHONPATH": str(REPO), "DB_PATH": str(tmp_path / "cli.sqlite3"), **env}
    # cwd=tmp_path so a developer's own .env is not picked up.
    return subprocess.run(
        [sys.executable, "-m", "autobot", *args],
        cwd=tmp_path,
        env=full_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_run_simulated_then_kill_and_unkill(tmp_path):
    r = cli(["run", "--simulate", "--steps", "3"], tmp_path, POLL_SECONDS="1")
    assert r.returncode == 0, r.stderr
    db_file = tmp_path / "cli.sqlite3"
    assert db_file.is_file()
    con = sqlite3.connect(db_file)
    try:
        assert con.execute("SELECT count(*) FROM prices").fetchone()[0] == 3
    finally:
        con.close()

    r = cli(["kill", "testing"], tmp_path)
    assert r.returncode == 0 and "ON" in r.stdout, r.stderr
    r = cli(["unkill"], tmp_path)
    assert r.returncode == 0 and "off" in r.stdout, r.stderr


def test_live_mode_refused_from_cli(tmp_path):
    r = cli(["run", "--simulate", "--steps", "1"], tmp_path, TRADING_MODE="live")
    assert r.returncode == 1
    assert "not supported" in r.stderr


def test_output_is_plain_ascii(tmp_path):
    """Old Windows consoles cannot print every Unicode character; keep CLI output ASCII."""
    r = cli(["run", "--simulate", "--steps", "1"], tmp_path, POLL_SECONDS="1")
    assert r.returncode == 0, r.stderr
    assert r.stdout.isascii(), r.stdout
