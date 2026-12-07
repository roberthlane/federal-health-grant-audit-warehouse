"""End-to-end offline build pipeline: verify raw pins -> DuckDB warehouse -> SQL tests -> analytics & Excel workpaper."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

from .analytics import DEFAULT_ARTIFACTS_DIR, export_audit_artifacts
from .hydrate import DEFAULT_MANIFEST, DEFAULT_RAW_DIR
from .warehouse import DEFAULT_DB_PATH, build_warehouse, run_warehouse_tests


def run_pipeline(
    raw_dir: Path = DEFAULT_RAW_DIR,
    manifest_path: Path = DEFAULT_MANIFEST,
    db_path: Path = DEFAULT_DB_PATH,
    artifacts_dir: Path = DEFAULT_ARTIFACTS_DIR,
) -> dict:
    conn, manifest = build_warehouse(raw_dir=raw_dir, manifest_path=manifest_path, db_path=db_path)
    try:
        tests = run_warehouse_tests(conn)
        failed = [t for t in tests if not t.passed]
        for t in tests:
            status = "PASS" if t.passed else "FAIL"
            print(f"[{status}] {t.name}: {t.detail}")
        if failed:
            raise RuntimeError(f"{len(failed)} warehouse SQL test(s) failed.")
        summary = export_audit_artifacts(conn, manifest, tests, artifacts_dir=artifacts_dir)
        print(
            f"Built warehouse and exported artifacts to {artifacts_dir} "
            f"({summary['warehouse_scale']['total_raw_rows']:,} raw rows, "
            f"{summary['reconciliation_totals']['total_unique_fains']:,} unique FAINs)."
        )
        return summary
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run full federal grant audit warehouse pipeline offline.")
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--artifacts-dir", type=Path, default=DEFAULT_ARTIFACTS_DIR)
    args = parser.parse_args()
    try:
        run_pipeline(
            raw_dir=args.raw_dir,
            manifest_path=args.manifest,
            db_path=args.db_path,
            artifacts_dir=args.artifacts_dir,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
