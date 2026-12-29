#!/usr/bin/env python3
"""Create and populate the synthetic electricity meter dataset."""
from __future__ import annotations

import argparse
import sys
import time

from common import SQL, psql, read_sql, scalar, valid_rows
from verify import verify


def seed(rows: int, reset: bool) -> None:
    valid_rows(rows)
    exists = scalar("SELECT to_regnamespace('perf_lab') IS NOT NULL;") == "t"
    if exists:
        if not reset:
            raise RuntimeError("perf_lab already exists; use seed --reset to rebuild it")
        psql("DROP SCHEMA perf_lab CASCADE;")
    start = time.monotonic()
    psql(read_sql(SQL / "01_schema.sql"))
    psql(read_sql(SQL / "02_seed.sql"), variables={"rows": rows})
    print(f"Seeded {rows:,} readings in {time.monotonic() - start:.1f}s.")
    verify()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=5_000_000)
    parser.add_argument("--reset", action="store_true",
                        help="Drop and recreate only perf_lab")
    args = parser.parse_args()
    try:
        seed(args.rows, args.reset)
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
