#!/usr/bin/env python3
"""Rebuild dads.sqlite, verify it, and run golden checks against it."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPOSITORY_ROOT / "scripts"
BACKEND_DIR = REPOSITORY_ROOT / "Backend"
DEFAULT_OUTPUT = REPOSITORY_ROOT / "data" / "exports" / "dads.sqlite"
GOLDEN_CASES = REPOSITORY_ROOT / "tests" / "golden" / "cases.json"
DATABASE_CONFIG = BACKEND_DIR / "database.ini"
DEFAULT_PORT = 5055
HEALTH_TIMEOUT_SECONDS = 60
METADATA_KEYS = (
    "schema_version",
    "data_version",
    "built_at",
    "source_dump_sha256",
)

SQLITE_BACKEND_CODE = (
    "import sys\n"
    "from dads.app import create_app\n"
    "create_app().run(host='127.0.0.1', port=int(sys.argv[1]))\n"
)


def parse_arguments() -> argparse.Namespace:
    """Read the command-line options."""
    parser = argparse.ArgumentParser(
        description=(
            "Rebuild the offline dads.sqlite file, verify it against "
            "Postgres, and run the golden API checks against a backend "
            "that reads it."
        )
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"SQLite output path (default: {DEFAULT_OUTPUT})",
    )
    parser.add_argument(
        "--data-version",
        default=None,
        metavar="VERSION",
        help="metadata data_version for build_sqlite.py (YYYY.M.N)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=(
            "port for the temporary SQLite-backed backend "
            f"(default: {DEFAULT_PORT})"
        ),
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help=(
            "run golden checks against an already running backend at this "
            "URL instead of starting a SQLite-backed one"
        ),
    )
    parser.add_argument(
        "--skip-case",
        action="append",
        default=[],
        metavar="NAME",
        help=(
            "leave one golden case out (repeatable); only for known, "
            "approved differences, which are listed in the summary"
        ),
    )
    parser.add_argument(
        "--skip-golden",
        action="store_true",
        help="only build and verify; do not run check_golden.py",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the steps without running them",
    )
    return parser.parse_args()


def run_step(title: str, command: list[str], *, dry_run: bool) -> bool:
    """Print and run one step; return whether it exited with code 0."""
    print(f"\n==> {title}")
    print("    " + " ".join(command))
    if dry_run:
        return True
    completed = subprocess.run(command, cwd=REPOSITORY_ROOT, check=False)
    return completed.returncode == 0


def golden_case_arguments(skipped: list[str]) -> list[str] | None:
    """Return --case arguments without the skipped cases.

    Returns None if a skipped name is not a known case.
    """
    if not skipped:
        return []
    with GOLDEN_CASES.open(encoding="utf-8") as handle:
        names = [case["name"] for case in json.load(handle)]
    unknown = sorted(set(skipped) - set(names))
    if unknown:
        print(
            f"Error: unknown golden case(s): {', '.join(unknown)}",
            file=sys.stderr,
        )
        return None
    arguments: list[str] = []
    for name in names:
        if name not in skipped:
            arguments += ["--case", name]
    return arguments


def golden_command(base_url: str, case_arguments: list[str]) -> list[str]:
    """Build the check_golden.py command for one backend URL."""
    return [
        sys.executable,
        str(SCRIPTS_DIR / "check_golden.py"),
        "--base-url",
        base_url,
    ] + case_arguments


def backend_healthy(base_url: str) -> bool:
    """Return whether /health reports the backend and its database are up."""
    try:
        with urllib.request.urlopen(base_url + "/health", timeout=5) as reply:
            payload = json.loads(reply.read().decode("utf-8"))
    except (urllib.error.URLError, json.JSONDecodeError, OSError):
        return False
    return payload.get("status") == "ok" and payload.get("db") is True


def start_sqlite_backend(sqlite_path: Path, port: int) -> subprocess.Popen:
    """Start the Flask backend reading sqlite_path through DADS_SQLITE_PATH."""
    environment = dict(os.environ)
    environment["DADS_SQLITE_PATH"] = str(sqlite_path.resolve())
    return subprocess.Popen(  # pylint: disable=consider-using-with
        [sys.executable, "-c", SQLITE_BACKEND_CODE, str(port)],
        cwd=BACKEND_DIR,
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def wait_until_healthy(base_url: str, process: subprocess.Popen) -> bool:
    """Poll /health until it is up, the process exits, or time runs out."""
    deadline = time.monotonic() + HEALTH_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        if backend_healthy(base_url):
            return True
        time.sleep(0.5)
    return False


def stop_backend(process: subprocess.Popen) -> None:
    """Stop the temporary backend, killing it if it does not exit."""
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def run_golden_on_sqlite(
    sqlite_path: Path, port: int, case_arguments: list[str]
) -> bool:
    """Run the golden checks against a temporary backend reading the file."""
    base_url = f"http://127.0.0.1:{port}"
    if backend_healthy(base_url):
        print(
            f"Error: something is already answering on {base_url}. "
            "Pick a free port with --port.",
            file=sys.stderr,
        )
        return False

    print(f"\n==> Starting a SQLite-backed backend on {base_url}")
    process = start_sqlite_backend(sqlite_path, port)
    try:
        if not wait_until_healthy(base_url, process):
            print(
                "Error: the SQLite-backed backend did not become healthy.",
                file=sys.stderr,
            )
            return False
        return run_step(
            "Golden API checks (SQLite)",
            golden_command(base_url, case_arguments),
            dry_run=False,
        )
    finally:
        stop_backend(process)


def run_golden_on_running_backend(
    base_url: str, case_arguments: list[str]
) -> bool:
    """Run the golden checks against a backend someone already started."""
    if not backend_healthy(base_url):
        print(
            f"Error: no healthy backend at {base_url}/health.",
            file=sys.stderr,
        )
        return False
    return run_step(
        f"Golden API checks ({base_url})",
        golden_command(base_url, case_arguments),
        dry_run=False,
    )


def read_metadata(sqlite_path: Path) -> dict[str, str]:
    """Return the metadata table of the built file as a dict."""
    uri = f"file:{sqlite_path.resolve().as_posix()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        rows = connection.execute("SELECT key, value FROM metadata")
        return dict(rows.fetchall())
    finally:
        connection.close()


def print_handoff_summary(
    sqlite_path: Path, golden_note: str, skipped: list[str]
) -> None:
    """Print what the installer owner needs to know about the file."""
    metadata = read_metadata(sqlite_path)
    size_mb = sqlite_path.stat().st_size / (1024 * 1024)
    print("\nrefresh_snapshot: all steps passed.")
    print(f"  {'file:':<20}{sqlite_path.resolve()}")
    print(f"  {'size:':<20}{size_mb:.1f} MB")
    for key in METADATA_KEYS:
        print(f"  {key + ':':<20}{metadata.get(key, 'MISSING')}")
    print(f"  {'golden:':<20}{golden_note}")
    if skipped:
        print(
            f"  {'skipped cases:':<20}{', '.join(skipped)} "
            "(include these in the handoff note)"
        )


def build_and_verify(args: argparse.Namespace) -> bool:
    """Build the SQLite file and compare it with Postgres."""
    python = sys.executable
    build = [
        python, str(SCRIPTS_DIR / "build_sqlite.py"), "--out", str(args.out),
    ]
    if args.data_version is not None:
        build += ["--data-version", args.data_version]
    if not run_step("Build dads.sqlite from Postgres", build,
                    dry_run=args.dry_run):
        print("\nrefresh_snapshot: build failed.", file=sys.stderr)
        return False

    verify = [
        python,
        str(SCRIPTS_DIR / "verify_sqlite_export.py"),
        "--sqlite",
        str(args.out),
    ]
    if not run_step("Verify the export against Postgres", verify,
                    dry_run=args.dry_run):
        print(
            "\nrefresh_snapshot: verify failed. Do not hand off this file.",
            file=sys.stderr,
        )
        return False
    return True


def run_golden(
    args: argparse.Namespace, case_arguments: list[str]
) -> str | None:
    """Run the golden step; return a summary note, or None if it failed."""
    if args.skip_golden:
        return "skipped (--skip-golden)"
    if args.base_url:
        base_url = args.base_url.rstrip("/")
        if not run_golden_on_running_backend(base_url, case_arguments):
            print("\nrefresh_snapshot: golden check failed.", file=sys.stderr)
            return None
        return f"passed against {base_url}"
    if not run_golden_on_sqlite(args.out, args.port, case_arguments):
        print(
            "\nrefresh_snapshot: golden check on the SQLite file failed. "
            "Do not hand off this file.",
            file=sys.stderr,
        )
        return None
    return "passed against a backend reading this file"


def main() -> int:
    """Run build, verify, and golden in order; stop at the first failure."""
    args = parse_arguments()

    case_arguments = golden_case_arguments(args.skip_case)
    if case_arguments is None:
        return 1

    if not args.dry_run and not DATABASE_CONFIG.is_file():
        print(
            f"Error: missing {DATABASE_CONFIG}. Copy database.ini.example "
            "and start Postgres (see docs/local-database.md).",
            file=sys.stderr,
        )
        return 1

    if not build_and_verify(args):
        return 1

    if args.dry_run:
        if not args.skip_golden:
            target = args.base_url or f"a SQLite-backed backend on {args.port}"
            print(f"\n==> Golden API checks against {target}")
        print("\nrefresh_snapshot: dry run complete.")
        return 0

    golden_note = run_golden(args, case_arguments)
    if golden_note is None:
        return 1
    print_handoff_summary(args.out, golden_note, args.skip_case)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
