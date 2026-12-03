"""Create a new local administrator with a prompted password; never imports users."""
from __future__ import annotations

import argparse
from getpass import getpass
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.auth import Store


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", required=True, type=Path, help="Explicit independent data directory")
    parser.add_argument("--username", required=True)
    args = parser.parse_args(argv)
    password = getpass("New password (at least 12 characters): ")
    confirmation = getpass("Confirm password: ")
    if password != confirmation:
        parser.error("Passwords do not match; no account was created.")
    if len(password) < 12 or not args.username.strip():
        parser.error("A username and a password of at least 12 characters are required.")
    try:
        Store(args.data_root).create_user(args.username, password, "super_admin")
    except sqlite3.IntegrityError:
        parser.error("That username already exists; this helper never replaces accounts.")
    print(f"Administrator created in {args.data_root.expanduser().resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
