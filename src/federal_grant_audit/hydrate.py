"""Deterministic API hydration and fail-closed SHA-256 verification for official federal grant sources."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
import time
import urllib.error
import urllib.request
from typing import Any

from .sources import (
    ASSISTANCE_AWARD_TYPE_CODES,
    FISCAL_YEARS,
    INSTITUTIONS,
    InstitutionSpec,
    NIH_INCLUDE_FIELDS,
    NIH_REPORTER_ENDPOINT,
    USASPENDING_ENDPOINT,
    USASPENDING_FIELDS,
    USASPENDING_WINDOW_END,
    USASPENDING_WINDOW_START,
    USER_AGENT,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RAW_DIR = REPO_ROOT / "data/raw"
DEFAULT_MANIFEST = REPO_ROOT / "data/source_manifest.json"
DEFAULT_PROVENANCE_MD = REPO_ROOT / "data/PROVENANCE.md"

REQUIRED_MANIFEST_KEYS = {"schema_version", "license_notice", "sources"}
REQUIRED_SOURCE_KEYS = {
    "source_id",
    "system",
    "institution_slug",
    "uei",
    "endpoint",
    "request_payload_sha256",
    "relative_path",
    "sha256",
    "byte_size",
    "row_count",
    "retrieved_utc",
    "http_date",
}


class ManifestError(ValueError):
    """Raised when source_manifest.json is malformed or fails verification."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _post_json(url: str, payload: dict[str, Any], retries: int = 4) -> tuple[dict[str, Any], str]:
    body = json.dumps(payload, sort_keys=True).encode("utf-8")
    last_err: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                raw = resp.read().decode("utf-8")
                http_date = resp.headers.get("Date", "")
                return json.loads(raw), http_date
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_err = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"POST {url} failed after {retries} attempts: {last_err}")


def fetch_nih_institution(inst: InstitutionSpec) -> tuple[list[dict[str, Any]], dict[str, Any], str]:
    """Fetch all FY 2022–2025 NIH RePORTER projects for one institution, paginated by fiscal year."""
    all_rows: dict[int, dict[str, Any]] = {}
    last_http_date = ""
    canonical_request = {
        "criteria": {
            "fiscal_years": list(FISCAL_YEARS),
            "org_names": [inst.nih_org_name],
        },
        "include_fields": list(NIH_INCLUDE_FIELDS),
        "sort_field": "appl_id",
        "sort_order": "asc",
    }
    # Paginate per fiscal year so offset never approaches NIH RePORTER's 14,999 offset cap.
    for fy in FISCAL_YEARS:
        offset = 0
        limit = 500
        while True:
            payload = {
                "criteria": {"fiscal_years": [fy], "org_names": [inst.nih_org_name]},
                "include_fields": list(NIH_INCLUDE_FIELDS),
                "offset": offset,
                "limit": limit,
                "sort_field": "appl_id",
                "sort_order": "asc",
            }
            data, http_date = _post_json(NIH_REPORTER_ENDPOINT, payload)
            if http_date:
                last_http_date = http_date
            batch = data.get("results") or []
            total = int((data.get("meta") or {}).get("total") or 0)
            for row in batch:
                appl_id = int(row["appl_id"])
                all_rows[appl_id] = row
            offset += len(batch)
            if not batch or offset >= total:
                break
            time.sleep(0.15)
    ordered = [all_rows[k] for k in sorted(all_rows)]
    return ordered, canonical_request, last_http_date


def fetch_usaspending_institution(
    inst: InstitutionSpec,
) -> tuple[list[dict[str, Any]], dict[str, Any], str]:
    """Fetch all USASpending HHS/NIH federal assistance awards (FY22–FY25) for one UEI."""
    all_rows: dict[str, dict[str, Any]] = {}
    last_http_date = ""
    base_filters = {
        "award_type_codes": list(ASSISTANCE_AWARD_TYPE_CODES),
        "time_period": [
            {"start_date": USASPENDING_WINDOW_START, "end_date": USASPENDING_WINDOW_END}
        ],
        "agencies": [
            {
                "type": "awarding",
                "tier": "subtier",
                "name": "National Institutes of Health",
                "toptier_name": "Department of Health and Human Services",
            }
        ],
        "recipient_search_text": [inst.uei],
    }
    canonical_request = {
        "fields": list(USASPENDING_FIELDS),
        "filters": base_filters,
        "sort": "Award Amount",
        "order": "desc",
    }
    # Partition by fiscal year to stay cleanly inside USASpending's 10,000-row search pagination ceiling.
    fy_windows = [
        ("2021-10-01", "2022-09-30"),
        ("2022-10-01", "2023-09-30"),
        ("2023-10-01", "2024-09-30"),
        ("2024-10-01", "2025-09-30"),
    ]
    for start_d, end_d in fy_windows:
        page = 1
        while True:
            fy_filters = dict(base_filters)
            fy_filters["time_period"] = [{"start_date": start_d, "end_date": end_d}]
            payload = {
                "fields": list(USASPENDING_FIELDS),
                "filters": fy_filters,
                "limit": 100,
                "page": page,
                "sort": "Award ID",
                "order": "asc",
            }
            data, http_date = _post_json(USASPENDING_ENDPOINT, payload)
            if http_date:
                last_http_date = http_date
            batch = data.get("results") or []
            for row in batch:
                key = str(row.get("generated_internal_id") or row.get("Award ID") or "")
                if key:
                    all_rows[key] = row
            meta = data.get("page_metadata") or {}
            if not batch or not meta.get("hasNext"):
                break
            page += 1
            time.sleep(0.1)
    ordered = [all_rows[k] for k in sorted(all_rows)]
    return ordered, canonical_request, last_http_date


def _write_canonical_jsonl(path: Path, rows: list[dict[str, Any]]) -> tuple[str, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(r, sort_keys=True, ensure_ascii=False) for r in rows]
    content = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    path.write_bytes(content)
    return sha256_bytes(content), len(content)


def validate_manifest_structure(manifest: Any) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise ManifestError("Manifest root must be a JSON object.")
    missing_root = REQUIRED_MANIFEST_KEYS - set(manifest.keys())
    if missing_root:
        raise ManifestError(f"Manifest missing required keys: {sorted(missing_root)}")
    sources = manifest.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ManifestError("Manifest 'sources' must be a non-empty list.")
    seen_ids: set[str] = set()
    for idx, entry in enumerate(sources):
        if not isinstance(entry, dict):
            raise ManifestError(f"Manifest source[{idx}] must be an object.")
        missing = REQUIRED_SOURCE_KEYS - set(entry.keys())
        if missing:
            raise ManifestError(f"Manifest source[{idx}] missing keys: {sorted(missing)}")
        sid = entry["source_id"]
        if not isinstance(sid, str) or not sid or sid in seen_ids:
            raise ManifestError(f"Invalid or duplicate source_id: {sid!r}")
        seen_ids.add(sid)
        rel = entry["relative_path"]
        if not isinstance(rel, str) or rel.startswith("/") or ".." in Path(rel).parts:
            raise ManifestError(f"Unsafe relative_path in {sid}: {rel!r}")
        if not isinstance(entry["sha256"], str) or len(entry["sha256"]) != 64:
            raise ManifestError(f"Invalid sha256 in {sid}")
        if not isinstance(entry["row_count"], int) or entry["row_count"] < 0:
            raise ManifestError(f"Invalid row_count in {sid}")
        if not isinstance(entry["byte_size"], int) or entry["byte_size"] < 0:
            raise ManifestError(f"Invalid byte_size in {sid}")
    return manifest


def write_provenance_markdown(manifest: dict[str, Any], out_path: Path = DEFAULT_PROVENANCE_MD) -> None:
    lines = [
        "# Source Provenance Ledger",
        "",
        "All 12 raw data extracts are official U.S. federal public-domain datasets (`17 U.S.C. § 105`) retrieved directly from NIH RePORTER API v2 and USASpending.gov API v2 without API keys or synthetic records.",
        "",
        "Timestamps below distinguish **UTC retrieval timestamp** and **observed HTTP `Date` header**; agency first-publication dates for individual grant records are not inferred where the API does not provide them.",
        "",
        "| Source ID | System | Institution | UEI | Rows | Bytes | SHA-256 (first 16) | Retrieved UTC |",
        "|---|---|---|---|---:|---:|---|---|",
    ]
    for s in manifest["sources"]:
        lines.append(
            f"| `{s['source_id']}` | {s['system']} | {s['institution_slug']} | `{s['uei']}` | "
            f"{s['row_count']:,} | {s['byte_size']:,} | `{s['sha256'][:16]}` | `{s['retrieved_utc']}` |"
        )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def hydrate_all(
    raw_dir: Path = DEFAULT_RAW_DIR,
    manifest_path: Path = DEFAULT_MANIFEST,
    write_manifest: bool = False,
) -> dict[str, Any]:
    raw_dir = raw_dir.resolve()
    entries: list[dict[str, Any]] = []
    for inst in INSTITUTIONS:
        # 1. NIH RePORTER
        nih_rows, nih_req, nih_http_date = fetch_nih_institution(inst)
        nih_rel = f"nih_reporter_{inst.slug}_fy22_25.jsonl"
        nih_path = raw_dir / nih_rel
        nih_sha, nih_bytes = _write_canonical_jsonl(nih_path, nih_rows)
        entries.append(
            {
                "source_id": f"nih_reporter_{inst.slug}",
                "system": "NIH RePORTER API v2",
                "institution_slug": inst.slug,
                "institution_name": inst.display_name,
                "uei": inst.uei,
                "endpoint": NIH_REPORTER_ENDPOINT,
                "request_payload_sha256": sha256_bytes(
                    json.dumps(nih_req, sort_keys=True).encode("utf-8")
                ),
                "relative_path": nih_rel,
                "sha256": nih_sha,
                "byte_size": nih_bytes,
                "row_count": len(nih_rows),
                "retrieved_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "http_date": nih_http_date,
                "fiscal_years": list(FISCAL_YEARS),
            }
        )
        print(f"Hydrated {nih_rel}: {len(nih_rows):,} rows ({nih_bytes:,} bytes)")

        # 2. USASpending.gov
        usa_rows, usa_req, usa_http_date = fetch_usaspending_institution(inst)
        usa_rel = f"usaspending_{inst.slug}_fy22_25.jsonl"
        usa_path = raw_dir / usa_rel
        usa_sha, usa_bytes = _write_canonical_jsonl(usa_path, usa_rows)
        entries.append(
            {
                "source_id": f"usaspending_{inst.slug}",
                "system": "USASpending.gov API v2",
                "institution_slug": inst.slug,
                "institution_name": inst.display_name,
                "uei": inst.uei,
                "endpoint": USASPENDING_ENDPOINT,
                "request_payload_sha256": sha256_bytes(
                    json.dumps(usa_req, sort_keys=True).encode("utf-8")
                ),
                "relative_path": usa_rel,
                "sha256": usa_sha,
                "byte_size": usa_bytes,
                "row_count": len(usa_rows),
                "retrieved_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "http_date": usa_http_date,
                "action_window": [USASPENDING_WINDOW_START, USASPENDING_WINDOW_END],
            }
        )
        print(f"Hydrated {usa_rel}: {len(usa_rows):,} rows ({usa_bytes:,} bytes)")

    manifest = validate_manifest_structure(
        {
            "schema_version": "1.0.0",
            "license_notice": "Official U.S. government public-domain data (17 U.S.C. § 105) from NIH RePORTER and USASpending.gov; zero synthetic data.",
            "cohort_institutions": [inst.slug for inst in INSTITUTIONS],
            "sources": entries,
        }
    )
    if write_manifest:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        write_provenance_markdown(manifest, manifest_path.parent / "PROVENANCE.md")
    return manifest


def verify_raw_sources(
    raw_dir: Path = DEFAULT_RAW_DIR,
    manifest_path: Path = DEFAULT_MANIFEST,
) -> dict[str, Any]:
    raw_dir = raw_dir.resolve()
    if not manifest_path.exists():
        raise ManifestError(f"Manifest not found: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ManifestError(f"Manifest JSON invalid: {exc}") from exc
    validate_manifest_structure(manifest)

    for entry in manifest["sources"]:
        target = (raw_dir / entry["relative_path"]).resolve()
        if not target.is_relative_to(raw_dir):
            raise ManifestError(f"Path escapes raw_dir: {entry['relative_path']}")
        if not target.exists():
            raise ManifestError(f"Missing pinned raw file: {target}")
        actual_bytes = target.stat().st_size
        if actual_bytes != entry["byte_size"]:
            raise ManifestError(
                f"Byte-size mismatch for {entry['source_id']}: expected {entry['byte_size']}, got {actual_bytes}"
            )
        actual_sha = sha256_file(target)
        if actual_sha != entry["sha256"]:
            raise ManifestError(
                f"SHA-256 mismatch for {entry['source_id']}: expected {entry['sha256']}, got {actual_sha}"
            )
        with target.open("r", encoding="utf-8") as fh:
            row_count = sum(1 for line in fh if line.strip())
        if row_count != entry["row_count"]:
            raise ManifestError(
                f"Row-count mismatch for {entry['source_id']}: expected {entry['row_count']}, got {row_count}"
            )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Hydrate or verify pinned federal grant sources.")
    parser.add_argument("command", choices=["hydrate", "verify"])
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--write-manifest", action="store_true")
    args = parser.parse_args()
    if args.command == "hydrate":
        hydrate_all(raw_dir=args.raw_dir, manifest_path=args.manifest, write_manifest=args.write_manifest)
    else:
        m = verify_raw_sources(raw_dir=args.raw_dir, manifest_path=args.manifest)
        print(f"Verified {len(m['sources'])} pinned federal grant sources in {args.raw_dir.resolve()}.")


if __name__ == "__main__":
    main()
