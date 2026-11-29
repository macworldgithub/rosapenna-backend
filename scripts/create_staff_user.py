"""Create a staff account from the server console (use it once to create the first admin).

Usage:
  python scripts/create_staff_user.py --email you@example.com --role admin

The password is typed at a hidden prompt. It is never passed on the command line or logged.
After the first admin exists, create other staff from the website staff page.
"""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

backend_root = Path(__file__).resolve().parents[1]
if str(backend_root) not in sys.path:
    sys.path.insert(0, str(backend_root))

from rosapenna_backend.database import connect_database  # noqa: E402
from rosapenna_backend.services.staff_accounts import StaffAccountError, StaffAccountService  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a Rosapenna staff account")
    parser.add_argument("--email", required=True)
    parser.add_argument("--role", choices=["admin", "staff"], default="staff")
    args = parser.parse_args()

    password = getpass.getpass("Password (12+ characters): ")
    if password != getpass.getpass("Repeat password: "):
        print("Passwords do not match.")
        return 1
    client, db = connect_database()
    try:
        user = StaffAccountService(db).create_user(args.email, password, args.role, created_by="console")
    except StaffAccountError as exc:
        print(f"Not created: {exc}")
        return 1
    finally:
        client.close()
    print(f"Created {user['role']} account for {user['email']}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
