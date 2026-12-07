"""Deterministic API hydration, atomic snapshot promotion, and fail-closed SHA-256 verification."""
from __future__ import annotations

import argparse
from collections.abc import Callable
import datetime as dt
from email.utils import parsedate_to_datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any

from .sources import (
    ASSISTANCE_AWARD_TYPE_CODES,
    DAIMS_ASSISTANCE_AWARD_TYPE_CODES,
    FISCAL_YEARS,
    INSTITUTIONS,
    INSTITUTIONS_BY_SLUG,
    InstitutionSpec,
    LEGACY_ASSISTANCE_AWARD_TYPE_CODES,
    NIH_INCLUDE_FIELDS,
    NIH_PAGE_LIMIT,
    NIH_REPORTER_ENDPOINT,
    USASPENDING_ALLOWED_AWARD_TYPES,
    USASPENDING_COUNT_ENDPOINT,
    USASPENDING_DAIMS_AWARD_TYPES,
    USASPENDING_ENDPOINT,
    USASPENDING_EXPECTED_AGENCY,
    USASPENDING_EXPECTED_SUB_AGENCY,
    USASPENDING_FIELDS,
    USASPENDING_FY_WINDOWS,
    USASPENDING_LEGACY_AWARD_TYPES,
    USASPENDING_PAGE_LIMIT,
    USASPENDING_WINDOW_END,
    USASPENDING_WINDOW_START,
    USER_AGENT,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RAW_DIR = REPO_ROOT / "data/raw"
DEFAULT_MANIFEST = REPO_ROOT / "data/source_manifest.json"
DEFAULT_PROVENANCE_MD = REPO_ROOT / "data/PROVENANCE.md"

MANIFEST_SCHEMA_VERSION = "2.0.0"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

REQUIRED_MANIFEST_KEYS = {
    "schema_version",
    "license_notice",
    "cohort_institutions",
    "daims_award_type_comparison",
    "sources",
}
REQUIRED_SOURCE_KEYS = {
    "source_id",
    "system",
    "institution_slug",
    "institution_name",
    "uei",
    "endpoint",
    "paginated_request_spec",
    "request_payload_sha256",
    "relative_path",
    "sha256",
    "byte_size",
    "row_count",
    "retrieved_utc",
    "http_date",
    "http_date_status",
    "agency_publication_date",
}


class ManifestError(ValueError):
    """Raised when source_manifest.json, raw row contents, or API pagination fails fail-closed validation."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_nonneg_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _parse_iso_utc(value: Any, field_name: str, source_id: str) -> dt.datetime:
    if not isinstance(value, str) or not ISO_UTC_RE.match(value):
        raise ManifestError(f"Invalid {field_name} in {source_id}: {value!r}")
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError as exc:
        raise ManifestError(f"Invalid calendar date in {field_name} for {source_id}: {value!r}") from exc


def _validate_http_date_fields(
    http_date: Any,
    http_date_status: Any,
    source_id: str,
) -> None:
    if http_date_status not in ("observed", "missing"):
        raise ManifestError(
            f"Invalid http_date_status in {source_id}: {http_date_status!r} (expected 'observed' or 'missing')"
        )
    if http_date_status == "missing":
        if http_date is not None:
            raise ManifestError(f"http_date must be null when http_date_status is 'missing' in {source_id}")
        return
    if not isinstance(http_date, str) or not http_date.strip():
        raise ManifestError(f"http_date must be a valid HTTP-date string when status is 'observed' in {source_id}")
    try:
        parsed = parsedate_to_datetime(http_date)
    except (TypeError, ValueError) as exc:
        raise ManifestError(f"Malformed HTTP Date header in {source_id}: {http_date!r}") from exc
    if parsed is None or parsed.tzinfo is None:
        raise ManifestError(f"HTTP Date header missing timezone in {source_id}: {http_date!r}")


def _validate_nih_row(
    row: Any,
    *,
    slug: str,
    seen_appl_ids: set[int],
    expected_fy: int | None = None,
) -> int:
    if not isinstance(row, dict) or row.get("appl_id") is None:
        raise ManifestError(f"NIH RePORTER malformed row without appl_id for {slug}")
    raw_appl = row.get("appl_id")
    if isinstance(raw_appl, bool):
        raise ManifestError(f"NIH RePORTER boolean appl_id for {slug}: {raw_appl!r}")
    try:
        appl_id = int(raw_appl)
    except (TypeError, ValueError) as exc:
        raise ManifestError(f"NIH RePORTER non-integer appl_id for {slug}: {raw_appl!r}") from exc
    if appl_id in seen_appl_ids:
        raise ManifestError(f"NIH RePORTER duplicate appl_id={appl_id} across/within partitions for {slug}")

    raw_fy = row.get("fiscal_year")
    if isinstance(raw_fy, bool) or raw_fy is None:
        raise ManifestError(f"NIH RePORTER missing/invalid fiscal_year for {slug} appl_id={appl_id}: {raw_fy!r}")
    try:
        fy_val = int(raw_fy)
    except (TypeError, ValueError) as exc:
        raise ManifestError(f"NIH RePORTER non-integer fiscal_year for {slug} appl_id={appl_id}: {raw_fy!r}") from exc

    if expected_fy is not None and fy_val != expected_fy:
        raise ManifestError(
            f"NIH RePORTER off-year row in {slug}: partition FY{expected_fy} returned appl_id={appl_id} with fiscal_year={fy_val}"
        )
    if fy_val not in FISCAL_YEARS:
        raise ManifestError(
            f"NIH RePORTER out-of-window fiscal_year={fy_val} for {slug} appl_id={appl_id} (expected {FISCAL_YEARS})"
        )

    seen_appl_ids.add(appl_id)
    return appl_id


def _validate_usaspending_row(row: Any, *, inst: InstitutionSpec) -> tuple[str, str]:
    """Validate USASpending row scope (UEI, agency, subagency, award type) and return (key, award_type)."""
    if not isinstance(row, dict):
        raise ManifestError(f"USASpending malformed non-object row for {inst.slug}")
    key = str(row.get("generated_internal_id") or row.get("Award ID") or "").strip()
    if not key:
        raise ManifestError(f"USASpending row missing Award ID and generated_internal_id for {inst.slug}")

    row_uei = str(row.get("Recipient UEI") or "").strip().upper()
    if row_uei != inst.uei:
        raise ManifestError(
            f"USASpending row Recipient UEI mismatch in {inst.slug} ({key}): expected {inst.uei}, got {row_uei!r}"
        )

    agency = str(row.get("Awarding Agency") or "").strip()
    if agency != USASPENDING_EXPECTED_AGENCY:
        raise ManifestError(
            f"USASpending out-of-scope Awarding Agency in {inst.slug} ({key}): "
            f"expected {USASPENDING_EXPECTED_AGENCY!r}, got {agency!r}"
        )

    sub_agency = str(row.get("Awarding Sub Agency") or "").strip()
    if sub_agency != USASPENDING_EXPECTED_SUB_AGENCY:
        raise ManifestError(
            f"USASpending out-of-scope Awarding Sub Agency in {inst.slug} ({key}): "
            f"expected {USASPENDING_EXPECTED_SUB_AGENCY!r}, got {sub_agency!r}"
        )

    award_type = str(row.get("Award Type") or "").strip()
    if award_type not in USASPENDING_ALLOWED_AWARD_TYPES:
        raise ManifestError(
            f"USASpending out-of-scope Award Type in {inst.slug} ({key}): {award_type!r} "
            f"(allowed: {sorted(USASPENDING_ALLOWED_AWARD_TYPES)})"
        )
    return key, award_type


def build_nih_request_spec(inst: InstitutionSpec) -> dict[str, Any]:
    """Return the exact paginated request specification executed by fetch_nih_institution."""
    return {
        "endpoint": NIH_REPORTER_ENDPOINT,
        "pagination_strategy": "per_fiscal_year_offset",
        "limit": NIH_PAGE_LIMIT,
        "sort_field": "appl_id",
        "sort_order": "asc",
        "include_fields": list(NIH_INCLUDE_FIELDS),
        "partitions": [
            {"criteria": {"fiscal_years": [fy], "org_names": [inst.nih_org_name]}}
            for fy in FISCAL_YEARS
        ],
    }


def build_usaspending_request_spec(inst: InstitutionSpec) -> dict[str, Any]:
    """Return the exact paginated request specification executed by fetch_usaspending_institution."""
    return {
        "endpoint": USASPENDING_ENDPOINT,
        "pagination_strategy": "per_fiscal_year_page",
        "limit": USASPENDING_PAGE_LIMIT,
        "sort": "Award ID",
        "order": "asc",
        "fields": list(USASPENDING_FIELDS),
        "base_filters": {
            "award_type_codes": list(ASSISTANCE_AWARD_TYPE_CODES),
            "agencies": [
                {
                    "type": "awarding",
                    "tier": "subtier",
                    "name": USASPENDING_EXPECTED_SUB_AGENCY,
                    "toptier_name": USASPENDING_EXPECTED_AGENCY,
                }
            ],
            "recipient_search_text": [inst.uei],
        },
        "partitions": [
            {"time_period": [{"start_date": start_d, "end_date": end_d}]}
            for start_d, end_d in USASPENDING_FY_WINDOWS
        ],
    }


def expected_request_payload_sha256(spec: dict[str, Any]) -> str:
    return sha256_bytes(json.dumps(spec, sort_keys=True).encode("utf-8"))


def _post_json(url: str, payload: dict[str, Any], retries: int = 4) -> tuple[Any, str | None]:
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
                raw_date = resp.headers.get("Date")
                http_date = raw_date.strip() if isinstance(raw_date, str) and raw_date.strip() else None
                return json.loads(raw), http_date
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_err = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"POST {url} failed after {retries} attempts: {last_err}")


def fetch_nih_institution(
    inst: InstitutionSpec,
    post_fn=_post_json,
) -> tuple[list[dict[str, Any]], dict[str, Any], str | None]:
    """Fetch all FY 2022–2025 NIH RePORTER projects for one institution with fail-closed partition & uniqueness checks."""
    all_rows: dict[int, dict[str, Any]] = {}
    seen_all_appl_ids: set[int] = set()
    last_http_date: str | None = None
    request_spec = build_nih_request_spec(inst)

    for fy in FISCAL_YEARS:
        offset = 0
        expected_total: int | None = None
        fy_count = 0
        while True:
            payload = {
                "criteria": {"fiscal_years": [fy], "org_names": [inst.nih_org_name]},
                "include_fields": list(NIH_INCLUDE_FIELDS),
                "offset": offset,
                "limit": NIH_PAGE_LIMIT,
                "sort_field": "appl_id",
                "sort_order": "asc",
            }
            data, http_date = post_fn(NIH_REPORTER_ENDPOINT, payload)
            if not isinstance(data, dict):
                raise ManifestError(f"NIH RePORTER returned non-object payload for {inst.slug} FY{fy} offset={offset}")
            if "results" not in data or not isinstance(data["results"], list):
                raise ManifestError(f"NIH RePORTER missing list 'results' for {inst.slug} FY{fy} offset={offset}")
            meta = data.get("meta")
            if not isinstance(meta, dict) or not _is_nonneg_int(meta.get("total")):
                raise ManifestError(f"NIH RePORTER missing non-negative integer meta.total for {inst.slug} FY{fy} offset={offset}")
            total = int(meta["total"])
            if expected_total is None:
                expected_total = total
            elif total != expected_total:
                raise ManifestError(
                    f"NIH RePORTER meta.total drifted mid-pagination for {inst.slug} FY{fy}: {expected_total} -> {total}"
                )

            if http_date is not None:
                _validate_http_date_fields(http_date, "observed", f"nih_reporter_{inst.slug}")
                last_http_date = http_date

            batch = data["results"]
            if len(batch) > NIH_PAGE_LIMIT:
                raise ManifestError(
                    f"NIH RePORTER returned batch size {len(batch)} > limit {NIH_PAGE_LIMIT} for {inst.slug} FY{fy}"
                )
            if total > 0 and len(batch) == 0 and offset < total:
                raise ManifestError(
                    f"NIH RePORTER incomplete pagination for {inst.slug} FY{fy}: empty batch at offset={offset} < total={total}"
                )

            for row in batch:
                appl_id = _validate_nih_row(
                    row, slug=inst.slug, seen_appl_ids=seen_all_appl_ids, expected_fy=fy
                )
                all_rows[appl_id] = row
                fy_count += 1

            offset += len(batch)
            if offset > total:
                raise ManifestError(
                    f"NIH RePORTER returned more rows ({offset}) than meta.total ({total}) for {inst.slug} FY{fy}"
                )
            if offset == total:
                break
            time.sleep(0.15)

        if fy_count != (expected_total or 0):
            raise ManifestError(
                f"NIH RePORTER row count mismatch for {inst.slug} FY{fy}: "
                f"received={fy_count} vs meta.total={expected_total}"
            )

    if not all_rows:
        raise ManifestError(f"NIH RePORTER returned zero rows across FY22-25 for {inst.slug}")

    ordered = [all_rows[k] for k in sorted(all_rows)]
    return ordered, request_spec, last_http_date


def fetch_usaspending_count(
    inst: InstitutionSpec,
    award_type_codes: tuple[str, ...],
    start_date: str = USASPENDING_WINDOW_START,
    end_date: str = USASPENDING_WINDOW_END,
    post_fn=_post_json,
) -> tuple[int, str | None]:
    """Fetch official USASpending grants count for an institution, date range, and award-type set."""
    payload = {
        "filters": {
            "award_type_codes": list(award_type_codes),
            "time_period": [{"start_date": start_date, "end_date": end_date}],
            "agencies": [
                {
                    "type": "awarding",
                    "tier": "subtier",
                    "name": USASPENDING_EXPECTED_SUB_AGENCY,
                    "toptier_name": USASPENDING_EXPECTED_AGENCY,
                }
            ],
            "recipient_search_text": [inst.uei],
        }
    }
    data, http_date = post_fn(USASPENDING_COUNT_ENDPOINT, payload)
    if not isinstance(data, dict) or not isinstance(data.get("results"), dict):
        raise ManifestError(f"USASpending count API returned malformed payload for {inst.slug}")
    grants = data["results"].get("grants")
    if not _is_nonneg_int(grants):
        raise ManifestError(f"USASpending count API missing non-negative integer grants for {inst.slug}: {grants!r}")
    if http_date is not None:
        _validate_http_date_fields(http_date, "observed", f"usaspending_count_{inst.slug}")
    return int(grants), http_date


def fetch_usaspending_institution(
    inst: InstitutionSpec,
    post_fn=_post_json,
    verify_combined_count: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any], str | None]:
    """Fetch all USASpending HHS/NIH assistance awards (FY22–FY25) for one UEI with strict row-scope checks."""
    all_rows: dict[str, dict[str, Any]] = {}
    last_http_date: str | None = None
    request_spec = build_usaspending_request_spec(inst)
    base_filters = request_spec["base_filters"]

    expected_combined_count: int | None = None
    if verify_combined_count:
        expected_combined_count, count_http_date = fetch_usaspending_count(
            inst, ASSISTANCE_AWARD_TYPE_CODES, post_fn=post_fn
        )
        if count_http_date is not None:
            last_http_date = count_http_date

    for start_d, end_d in USASPENDING_FY_WINDOWS:
        page = 1
        while True:
            fy_filters = dict(base_filters)
            fy_filters["time_period"] = [{"start_date": start_d, "end_date": end_d}]
            payload = {
                "fields": list(USASPENDING_FIELDS),
                "filters": fy_filters,
                "limit": USASPENDING_PAGE_LIMIT,
                "page": page,
                "sort": "Award ID",
                "order": "asc",
            }
            data, http_date = post_fn(USASPENDING_ENDPOINT, payload)
            if not isinstance(data, dict):
                raise ManifestError(f"USASpending returned non-object payload for {inst.slug} {start_d}..{end_d} p={page}")
            if "results" not in data or not isinstance(data["results"], list):
                raise ManifestError(f"USASpending missing list 'results' for {inst.slug} {start_d}..{end_d} p={page}")
            meta = data.get("page_metadata")
            if not isinstance(meta, dict):
                raise ManifestError(f"USASpending missing page_metadata for {inst.slug} {start_d}..{end_d} p={page}")
            if not isinstance(meta.get("hasNext"), bool):
                raise ManifestError(f"USASpending missing boolean page_metadata.hasNext for {inst.slug} p={page}")
            meta_page = meta.get("page")
            if not _is_nonneg_int(meta_page) or meta_page != page:
                raise ManifestError(
                    f"USASpending page_metadata.page mismatch for {inst.slug}: expected {page}, got {meta_page!r}"
                )

            if http_date is not None:
                _validate_http_date_fields(http_date, "observed", f"usaspending_{inst.slug}")
                last_http_date = http_date

            batch = data["results"]
            if len(batch) > USASPENDING_PAGE_LIMIT:
                raise ManifestError(
                    f"USASpending batch size {len(batch)} > limit {USASPENDING_PAGE_LIMIT} for {inst.slug} p={page}"
                )
            if meta["hasNext"] and len(batch) == 0:
                raise ManifestError(
                    f"USASpending incomplete pagination for {inst.slug} {start_d}..{end_d}: empty batch with hasNext=True at p={page}"
                )

            for row in batch:
                key, _ = _validate_usaspending_row(row, inst=inst)
                all_rows[key] = row

            if not meta["hasNext"]:
                break
            page += 1
            time.sleep(0.1)

    if not all_rows:
        raise ManifestError(f"USASpending returned zero rows across FY22-25 for {inst.slug}")

    if expected_combined_count is not None and len(all_rows) != expected_combined_count:
        raise ManifestError(
            f"USASpending row count mismatch for {inst.slug}: paginated unique={len(all_rows)} "
            f"vs spending_by_award_count={expected_combined_count}"
        )

    ordered = [all_rows[k] for k in sorted(all_rows)]
    return ordered, request_spec, last_http_date


def fetch_daims_comparison(post_fn=_post_json) -> dict[str, Any]:
    """Capture a dated official USASpending award-count comparison of legacy (02-05) vs DAIMS (F001/F002)."""
    rows: list[dict[str, Any]] = []
    last_http_date: str | None = None
    for inst in INSTITUTIONS:
        legacy_n, d1 = fetch_usaspending_count(inst, LEGACY_ASSISTANCE_AWARD_TYPE_CODES, post_fn=post_fn)
        daims_n, d2 = fetch_usaspending_count(inst, DAIMS_ASSISTANCE_AWARD_TYPE_CODES, post_fn=post_fn)
        combined_n, d3 = fetch_usaspending_count(inst, ASSISTANCE_AWARD_TYPE_CODES, post_fn=post_fn)
        for d in (d1, d2, d3):
            if d is not None:
                last_http_date = d
        if legacy_n + daims_n != combined_n:
            raise ManifestError(
                f"USASpending DAIMS count additivity mismatch for {inst.slug}: "
                f"legacy({legacy_n}) + daims({daims_n}) != combined({combined_n})"
            )
        rows.append(
            {
                "institution_slug": inst.slug,
                "institution_name": inst.display_name,
                "uei": inst.uei,
                "legacy_02_05_awards": legacy_n,
                "daims_f001_f002_awards": daims_n,
                "combined_awards": combined_n,
                "daims_share_pct": round(100.0 * daims_n / max(combined_n, 1), 2),
            }
        )
    tot_legacy = sum(r["legacy_02_05_awards"] for r in rows)
    tot_daims = sum(r["daims_f001_f002_awards"] for r in rows)
    tot_combined = sum(r["combined_awards"] for r in rows)
    return {
        "endpoint": USASPENDING_COUNT_ENDPOINT,
        "action_window": [USASPENDING_WINDOW_START, USASPENDING_WINDOW_END],
        "legacy_codes": list(LEGACY_ASSISTANCE_AWARD_TYPE_CODES),
        "daims_codes": list(DAIMS_ASSISTANCE_AWARD_TYPE_CODES),
        "combined_codes": list(ASSISTANCE_AWARD_TYPE_CODES),
        "retrieved_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "http_date": last_http_date,
        "http_date_status": "observed" if last_http_date is not None else "missing",
        "agency_publication_date": None,
        "total_legacy_02_05_awards": tot_legacy,
        "total_daims_f001_f002_awards": tot_daims,
        "total_combined_awards": tot_combined,
        "daims_share_pct": round(100.0 * tot_daims / max(tot_combined, 1), 2),
        "by_institution": rows,
    }


def _write_canonical_jsonl(path: Path, rows: list[dict[str, Any]]) -> tuple[str, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(r, sort_keys=True, ensure_ascii=False) for r in rows]
    content = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    path.write_bytes(content)
    return sha256_bytes(content), len(content)


def _validate_daims_metadata(daims: Any) -> dict[str, dict[str, int]]:
    """Strictly validate DAIMS institution identities, non-negative subgroup counts, additivity, totals, and shares."""
    if not isinstance(daims, dict):
        raise ManifestError("Manifest daims_award_type_comparison must be an object.")
    if daims.get("endpoint") != USASPENDING_COUNT_ENDPOINT:
        raise ManifestError(f"Invalid DAIMS comparison endpoint: {daims.get('endpoint')!r}")
    if daims.get("action_window") != [USASPENDING_WINDOW_START, USASPENDING_WINDOW_END]:
        raise ManifestError(f"Invalid DAIMS comparison action_window: {daims.get('action_window')!r}")
    if daims.get("legacy_codes") != list(LEGACY_ASSISTANCE_AWARD_TYPE_CODES):
        raise ManifestError("Invalid DAIMS legacy_codes")
    if daims.get("daims_codes") != list(DAIMS_ASSISTANCE_AWARD_TYPE_CODES):
        raise ManifestError("Invalid DAIMS daims_codes")
    if daims.get("combined_codes") != list(ASSISTANCE_AWARD_TYPE_CODES):
        raise ManifestError("Invalid DAIMS combined_codes")
    _parse_iso_utc(daims.get("retrieved_utc"), "retrieved_utc", "daims_award_type_comparison")
    _validate_http_date_fields(
        daims.get("http_date"), daims.get("http_date_status"), "daims_award_type_comparison"
    )
    if daims.get("agency_publication_date") is not None:
        raise ManifestError("daims_award_type_comparison.agency_publication_date must be null (API does not supply it)")

    daims_insts = daims.get("by_institution")
    if not isinstance(daims_insts, list) or len(daims_insts) != len(INSTITUTIONS):
        raise ManifestError("daims_award_type_comparison.by_institution must cover all 6 institutions")

    expected_cohort = [inst.slug for inst in INSTITUTIONS]
    if [r.get("institution_slug") if isinstance(r, dict) else None for r in daims_insts] != expected_cohort:
        raise ManifestError("daims_award_type_comparison.by_institution slugs mismatch configured cohort")

    by_slug: dict[str, dict[str, int]] = {}
    sum_legacy = 0
    sum_daims = 0
    sum_combined = 0
    for rec in daims_insts:
        if not isinstance(rec, dict):
            raise ManifestError("daims_award_type_comparison.by_institution entries must be objects")
        slug = rec["institution_slug"]
        inst = INSTITUTIONS_BY_SLUG[slug]
        if rec.get("institution_name") != inst.display_name:
            raise ManifestError(f"DAIMS institution_name mismatch for {slug}: {rec.get('institution_name')!r}")
        if rec.get("uei") != inst.uei:
            raise ManifestError(f"DAIMS UEI mismatch for {slug}: expected {inst.uei}, got {rec.get('uei')!r}")

        leg = rec.get("legacy_02_05_awards")
        dms = rec.get("daims_f001_f002_awards")
        cmb = rec.get("combined_awards")
        if not (_is_nonneg_int(leg) and _is_nonneg_int(dms) and _is_nonneg_int(cmb)):
            raise ManifestError(
                f"DAIMS counts must be non-negative integers for {slug}: legacy={leg!r}, daims={dms!r}, combined={cmb!r}"
            )
        if leg + dms != cmb:
            raise ManifestError(
                f"DAIMS additivity mismatch for {slug}: legacy({leg}) + daims({dms}) != combined({cmb})"
            )
        exp_share = round(100.0 * dms / max(cmb, 1), 2)
        act_share = rec.get("daims_share_pct")
        if not isinstance(act_share, (int, float)) or isinstance(act_share, bool) or abs(float(act_share) - exp_share) > 1e-6:
            raise ManifestError(
                f"DAIMS daims_share_pct mismatch for {slug}: expected {exp_share}, got {act_share!r}"
            )
        sum_legacy += leg
        sum_daims += dms
        sum_combined += cmb
        by_slug[slug] = {"legacy": leg, "daims": dms, "combined": cmb}

    tot_leg = daims.get("total_legacy_02_05_awards")
    tot_dms = daims.get("total_daims_f001_f002_awards")
    tot_cmb = daims.get("total_combined_awards")
    if not (_is_nonneg_int(tot_leg) and _is_nonneg_int(tot_dms) and _is_nonneg_int(tot_cmb)):
        raise ManifestError("DAIMS top-level totals must be non-negative integers")
    if tot_leg != sum_legacy or tot_dms != sum_daims or tot_cmb != sum_combined or (tot_leg + tot_dms != tot_cmb):
        raise ManifestError(
            f"DAIMS top-level totals disagree with institution sums: "
            f"reported=({tot_leg}, {tot_dms}, {tot_cmb}) vs sum=({sum_legacy}, {sum_daims}, {sum_combined})"
        )
    exp_tot_share = round(100.0 * tot_dms / max(tot_cmb, 1), 2)
    act_tot_share = daims.get("daims_share_pct")
    if not isinstance(act_tot_share, (int, float)) or isinstance(act_tot_share, bool) or abs(float(act_tot_share) - exp_tot_share) > 1e-6:
        raise ManifestError(
            f"DAIMS top-level daims_share_pct mismatch: expected {exp_tot_share}, got {act_tot_share!r}"
        )

    return by_slug


def validate_manifest_structure(manifest: Any) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise ManifestError("Manifest root must be a JSON object.")
    missing_root = REQUIRED_MANIFEST_KEYS - set(manifest.keys())
    if missing_root:
        raise ManifestError(f"Manifest missing required keys: {sorted(missing_root)}")
    if manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise ManifestError(
            f"Unsupported manifest schema_version: {manifest.get('schema_version')!r} (expected {MANIFEST_SCHEMA_VERSION!r})"
        )
    expected_cohort = [inst.slug for inst in INSTITUTIONS]
    if manifest.get("cohort_institutions") != expected_cohort:
        raise ManifestError(
            f"Manifest cohort_institutions mismatch: got {manifest.get('cohort_institutions')!r}, expected {expected_cohort!r}"
        )

    daims_by_slug = _validate_daims_metadata(manifest.get("daims_award_type_comparison"))

    sources = manifest.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ManifestError("Manifest 'sources' must be a non-empty list.")

    expected_source_ids = {
        *(f"nih_reporter_{inst.slug}" for inst in INSTITUTIONS),
        *(f"usaspending_{inst.slug}" for inst in INSTITUTIONS),
    }
    seen_ids: set[str] = set()

    for idx, entry in enumerate(sources):
        if not isinstance(entry, dict):
            raise ManifestError(f"Manifest source[{idx}] must be an object.")
        missing = REQUIRED_SOURCE_KEYS - set(entry.keys())
        if missing:
            raise ManifestError(f"Manifest source[{idx}] missing keys: {sorted(missing)}")
        sid = entry["source_id"]
        if not isinstance(sid, str) or sid not in expected_source_ids or sid in seen_ids:
            raise ManifestError(f"Unexpected or duplicate source_id: {sid!r}")
        seen_ids.add(sid)

        slug = entry["institution_slug"]
        if slug not in INSTITUTIONS_BY_SLUG:
            raise ManifestError(f"Unknown institution_slug in {sid}: {slug!r}")
        inst = INSTITUTIONS_BY_SLUG[slug]
        if entry["institution_name"] != inst.display_name:
            raise ManifestError(f"institution_name mismatch in {sid}: {entry['institution_name']!r}")
        if entry["uei"] != inst.uei:
            raise ManifestError(f"UEI mismatch in {sid}: expected {inst.uei}, got {entry['uei']!r}")

        rel = entry["relative_path"]
        if not isinstance(rel, str) or rel.startswith("/") or ".." in Path(rel).parts:
            raise ManifestError(f"Unsafe relative_path in {sid}: {rel!r}")

        is_nih = sid == f"nih_reporter_{slug}"
        if is_nih:
            expected_system = "NIH RePORTER API v2"
            expected_endpoint = NIH_REPORTER_ENDPOINT
            expected_rel = f"nih_reporter_{slug}_fy22_25.jsonl"
            expected_spec = build_nih_request_spec(inst)
            if entry.get("fiscal_years") != list(FISCAL_YEARS):
                raise ManifestError(f"fiscal_years mismatch in {sid}: {entry.get('fiscal_years')!r}")
        else:
            if sid != f"usaspending_{slug}":
                raise ManifestError(f"source_id {sid} does not match institution_slug {slug}")
            expected_system = "USASpending.gov API v2"
            expected_endpoint = USASPENDING_ENDPOINT
            expected_rel = f"usaspending_{slug}_fy22_25.jsonl"
            expected_spec = build_usaspending_request_spec(inst)
            if entry.get("action_window") != [USASPENDING_WINDOW_START, USASPENDING_WINDOW_END]:
                raise ManifestError(f"action_window mismatch in {sid}: {entry.get('action_window')!r}")
            if entry.get("award_type_codes") != list(ASSISTANCE_AWARD_TYPE_CODES):
                raise ManifestError(f"award_type_codes mismatch in {sid}: {entry.get('award_type_codes')!r}")
            if entry["row_count"] != daims_by_slug[slug]["combined"]:
                raise ManifestError(
                    f"Row count in {sid} ({entry['row_count']}) disagrees with daims_award_type_comparison "
                    f"({daims_by_slug[slug]['combined']})"
                )

        if entry["system"] != expected_system:
            raise ManifestError(f"System mismatch in {sid}: expected {expected_system!r}, got {entry['system']!r}")
        if entry["endpoint"] != expected_endpoint:
            raise ManifestError(f"Endpoint mismatch in {sid}: expected {expected_endpoint!r}, got {entry['endpoint']!r}")
        if rel != expected_rel:
            raise ManifestError(f"Unexpected relative_path in {sid}: expected {expected_rel!r}, got {rel!r}")
        if entry["paginated_request_spec"] != expected_spec:
            raise ManifestError(f"paginated_request_spec mismatch in {sid} vs canonical fetcher spec")
        exp_req_sha = expected_request_payload_sha256(expected_spec)
        if entry["request_payload_sha256"] != exp_req_sha:
            raise ManifestError(
                f"request_payload_sha256 mismatch in {sid}: expected {exp_req_sha}, got {entry['request_payload_sha256']!r}"
            )

        if not isinstance(entry["sha256"], str) or not HEX64_RE.match(entry["sha256"]):
            raise ManifestError(f"Invalid sha256 in {sid}: {entry['sha256']!r}")
        if not _is_nonneg_int(entry["row_count"]) or entry["row_count"] == 0:
            raise ManifestError(f"Invalid positive row_count in {sid}: {entry['row_count']!r}")
        if not _is_nonneg_int(entry["byte_size"]) or entry["byte_size"] == 0:
            raise ManifestError(f"Invalid positive byte_size in {sid}: {entry['byte_size']!r}")

        _parse_iso_utc(entry["retrieved_utc"], "retrieved_utc", sid)
        _validate_http_date_fields(entry["http_date"], entry["http_date_status"], sid)
        if entry["agency_publication_date"] is not None:
            raise ManifestError(f"agency_publication_date must be null in {sid} (API does not supply it)")

    missing_sources = expected_source_ids - seen_ids
    if missing_sources:
        raise ManifestError(
            f"Manifest missing required cohort sources ({len(seen_ids)}/{len(expected_source_ids)}): {sorted(missing_sources)}"
        )

    return manifest


def write_provenance_markdown(manifest: dict[str, Any], out_path: Path = DEFAULT_PROVENANCE_MD) -> None:
    daims = manifest["daims_award_type_comparison"]
    lines = [
        "# Source Provenance Ledger",
        "",
        "All 12 raw data extracts are official U.S. federal public-domain datasets (`17 U.S.C. § 105`) retrieved directly from NIH RePORTER API v2 and USASpending.gov API v2 without API keys or synthetic records.",
        "",
        "Timestamps below explicitly distinguish **UTC retrieval timestamp** and **observed HTTP `Date` header** (`missing` if omitted by the server). Agency first-publication dates for individual grant records are left unset (`null` in `source_manifest.json`) because neither API supplies an authoritative record-level first-publication timestamp.",
        "",
        "| Source ID | System | Institution | UEI | Rows | Bytes | SHA-256 (first 16) | Retrieved UTC | Observed HTTP Date |",
        "|---|---|---|---|---:|---:|---|---|---|",
    ]
    for s in manifest["sources"]:
        http_disp = f"`{s['http_date']}`" if s["http_date_status"] == "observed" else "`missing`"
        lines.append(
            f"| `{s['source_id']}` | {s['system']} | {s['institution_slug']} | `{s['uei']}` | "
            f"{s['row_count']:,} | {s['byte_size']:,} | `{s['sha256'][:16]}` | `{s['retrieved_utc']}` | {http_disp} |"
        )
    daims_http = f"`{daims['http_date']}`" if daims["http_date_status"] == "observed" else "`missing`"
    lines.extend(
        [
            "",
            "## USASpending.gov Legacy (`02`–`05`) vs. DAIMS (`F001`/`F002`) Award Count Evidence",
            "",
            f"- **Endpoint:** `{daims['endpoint']}`",
            f"- **Action window:** `{daims['action_window'][0]}` to `{daims['action_window'][1]}`",
            f"- **Retrieved UTC:** `{daims['retrieved_utc']}` · **Observed HTTP Date:** {daims_http} · **Agency publication date:** unset (`null`)",
            "",
            "| Institution | UEI | Legacy `02`–`05` | DAIMS `F001`/`F002` | Combined (`02`–`05`, `F001`/`F002`) | DAIMS Share |",
            "|---|---|---:|---:|---:|---:|",
        ]
    )
    for r in daims["by_institution"]:
        lines.append(
            f"| {r['institution_name']} | `{r['uei']}` | {r['legacy_02_05_awards']:,} | "
            f"{r['daims_f001_f002_awards']:,} | {r['combined_awards']:,} | {r['daims_share_pct']:.2f}% |"
        )
    lines.append(
        f"| **TOTAL (6 AMCs)** | — | **{daims['total_legacy_02_05_awards']:,}** | "
        f"**{daims['total_daims_f001_f002_awards']:,}** | **{daims['total_combined_awards']:,}** | **{daims['daims_share_pct']:.2f}%** |"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _activate_verified_generation(
    *,
    stage_raw: Path,
    stage_manifest: Path,
    stage_prov: Path,
    raw_dir: Path,
    manifest_path: Path,
    prov_path: Path,
    write_manifest: bool,
    on_promote_step: Callable[[str], None] | None = None,
) -> None:
    """Atomically swap a fully verified staged generation into place, rolling back completely on any error."""
    raw_dir.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)

    # Prepare sibling next-generation raw directory on the same filesystem for atomic directory swap
    next_raw = Path(tempfile.mkdtemp(prefix=".raw_next_", dir=raw_dir.parent))
    backup_dir = Path(tempfile.mkdtemp(prefix=".snapshot_backup_", dir=manifest_path.parent))
    prev_raw_stash = raw_dir.parent / f".raw_prev_{os.getpid()}_{time.time_ns()}"

    had_raw_dir = raw_dir.exists()
    had_manifest = manifest_path.exists()
    had_prov = prov_path.exists()
    swapped_raw = False
    wrote_manifest_file = False
    wrote_prov_file = False

    try:
        # Copy verified staged files into same-filesystem next_raw
        for src_file in sorted(stage_raw.iterdir()):
            shutil.copy2(src_file, next_raw / src_file.name)

        if had_manifest:
            shutil.copy2(manifest_path, backup_dir / "source_manifest.json")
        if had_prov:
            shutil.copy2(prov_path, backup_dir / "PROVENANCE.md")

        if on_promote_step:
            on_promote_step("before_raw_swap")

        # 1. Single directory swap for raw_dir
        if had_raw_dir:
            os.replace(raw_dir, prev_raw_stash)
        os.replace(next_raw, raw_dir)
        swapped_raw = True

        if on_promote_step:
            on_promote_step("after_raw_swap")

        if write_manifest:
            # 2. Promote manifest atomically
            tmp_man = manifest_path.parent / f".{manifest_path.name}.tmp.{os.getpid()}"
            shutil.copy2(stage_manifest, tmp_man)
            os.replace(tmp_man, manifest_path)
            wrote_manifest_file = True

            if on_promote_step:
                on_promote_step("after_manifest_swap")

            # 3. Promote provenance ledger atomically
            tmp_prov = prov_path.parent / f".{prov_path.name}.tmp.{os.getpid()}"
            shutil.copy2(stage_prov, tmp_prov)
            os.replace(tmp_prov, prov_path)
            wrote_prov_file = True

            if on_promote_step:
                on_promote_step("after_provenance_swap")

        # Clean up previous snapshot only after every piece of the new generation is live
        if prev_raw_stash.exists():
            shutil.rmtree(prev_raw_stash)
    except BaseException:
        # Guaranteed rollback to previously installed verified generation
        if wrote_prov_file:
            if had_prov and (backup_dir / "PROVENANCE.md").exists():
                shutil.copy2(backup_dir / "PROVENANCE.md", prov_path)
            elif prov_path.exists():
                prov_path.unlink()
        if wrote_manifest_file:
            if had_manifest and (backup_dir / "source_manifest.json").exists():
                shutil.copy2(backup_dir / "source_manifest.json", manifest_path)
            elif manifest_path.exists():
                manifest_path.unlink()
        if swapped_raw:
            failed_raw = raw_dir.parent / f".raw_failed_{os.getpid()}_{time.time_ns()}"
            if raw_dir.exists():
                os.replace(raw_dir, failed_raw)
            if had_raw_dir and prev_raw_stash.exists():
                os.replace(prev_raw_stash, raw_dir)
            if failed_raw.exists():
                shutil.rmtree(failed_raw, ignore_errors=True)
        raise
    finally:
        if next_raw.exists():
            shutil.rmtree(next_raw, ignore_errors=True)
        if backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)


def hydrate_all(
    raw_dir: Path = DEFAULT_RAW_DIR,
    manifest_path: Path = DEFAULT_MANIFEST,
    write_manifest: bool = False,
    post_fn=_post_json,
    on_promote_step: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Hydrate all 12 extracts into staging, validate against existing pin (default) or new manifest (--write-manifest), and activate atomically."""
    raw_dir = raw_dir.resolve()
    manifest_path = manifest_path.resolve()
    prov_path = manifest_path.parent / "PROVENANCE.md"

    if not write_manifest and not manifest_path.exists():
        raise ManifestError(
            f"Pinned manifest not found at {manifest_path}. "
            "Default hydrate verifies live extracts against an existing pin; pass --write-manifest to create or re-pin a new snapshot."
        )

    with tempfile.TemporaryDirectory(prefix="grant_hydrate_stage_") as tmp_str:
        stage_raw = Path(tmp_str) / "raw"
        stage_raw.mkdir(parents=True, exist_ok=True)
        stage_manifest = Path(tmp_str) / "source_manifest.json"
        stage_prov = Path(tmp_str) / "PROVENANCE.md"

        daims_comparison = fetch_daims_comparison(post_fn=post_fn)
        entries: list[dict[str, Any]] = []

        for inst in INSTITUTIONS:
            # 1. NIH RePORTER
            nih_rows, nih_spec, nih_http_date = fetch_nih_institution(inst, post_fn=post_fn)
            nih_rel = f"nih_reporter_{inst.slug}_fy22_25.jsonl"
            nih_sha, nih_bytes = _write_canonical_jsonl(stage_raw / nih_rel, nih_rows)
            entries.append(
                {
                    "source_id": f"nih_reporter_{inst.slug}",
                    "system": "NIH RePORTER API v2",
                    "institution_slug": inst.slug,
                    "institution_name": inst.display_name,
                    "uei": inst.uei,
                    "endpoint": NIH_REPORTER_ENDPOINT,
                    "paginated_request_spec": nih_spec,
                    "request_payload_sha256": expected_request_payload_sha256(nih_spec),
                    "relative_path": nih_rel,
                    "sha256": nih_sha,
                    "byte_size": nih_bytes,
                    "row_count": len(nih_rows),
                    "retrieved_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "http_date": nih_http_date,
                    "http_date_status": "observed" if nih_http_date is not None else "missing",
                    "agency_publication_date": None,
                    "fiscal_years": list(FISCAL_YEARS),
                }
            )
            print(f"Hydrated {nih_rel}: {len(nih_rows):,} rows ({nih_bytes:,} bytes)")

            # 2. USASpending.gov
            usa_rows, usa_spec, usa_http_date = fetch_usaspending_institution(inst, post_fn=post_fn)
            usa_rel = f"usaspending_{inst.slug}_fy22_25.jsonl"
            usa_sha, usa_bytes = _write_canonical_jsonl(stage_raw / usa_rel, usa_rows)
            entries.append(
                {
                    "source_id": f"usaspending_{inst.slug}",
                    "system": "USASpending.gov API v2",
                    "institution_slug": inst.slug,
                    "institution_name": inst.display_name,
                    "uei": inst.uei,
                    "endpoint": USASPENDING_ENDPOINT,
                    "paginated_request_spec": usa_spec,
                    "request_payload_sha256": expected_request_payload_sha256(usa_spec),
                    "relative_path": usa_rel,
                    "sha256": usa_sha,
                    "byte_size": usa_bytes,
                    "row_count": len(usa_rows),
                    "retrieved_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "http_date": usa_http_date,
                    "http_date_status": "observed" if usa_http_date is not None else "missing",
                    "agency_publication_date": None,
                    "action_window": [USASPENDING_WINDOW_START, USASPENDING_WINDOW_END],
                    "award_type_codes": list(ASSISTANCE_AWARD_TYPE_CODES),
                }
            )
            print(f"Hydrated {usa_rel}: {len(usa_rows):,} rows ({usa_bytes:,} bytes)")

        candidate_manifest = validate_manifest_structure(
            {
                "schema_version": MANIFEST_SCHEMA_VERSION,
                "license_notice": "Official U.S. government public-domain data (17 U.S.C. § 105) from NIH RePORTER and USASpending.gov; zero synthetic data.",
                "cohort_institutions": [inst.slug for inst in INSTITUTIONS],
                "daims_award_type_comparison": daims_comparison,
                "sources": entries,
            }
        )
        stage_manifest.write_text(json.dumps(candidate_manifest, indent=2) + "\n", encoding="utf-8")
        write_provenance_markdown(candidate_manifest, stage_prov)

        # Fail-closed verification on the complete staged generation first
        verify_raw_sources(raw_dir=stage_raw, manifest_path=stage_manifest)

        if not write_manifest:
            # Default mode: candidate extracts MUST match the existing installed pin before installing anything
            try:
                installed_manifest = verify_raw_sources(raw_dir=stage_raw, manifest_path=manifest_path)
            except ManifestError as exc:
                raise ManifestError(
                    f"Live API snapshot differs from pinned manifest at {manifest_path} ({exc}). "
                    "Installed snapshot left untouched; re-run with --write-manifest to explicitly re-pin a new snapshot."
                ) from exc
            _activate_verified_generation(
                stage_raw=stage_raw,
                stage_manifest=stage_manifest,
                stage_prov=stage_prov,
                raw_dir=raw_dir,
                manifest_path=manifest_path,
                prov_path=prov_path,
                write_manifest=False,
                on_promote_step=on_promote_step,
            )
            return installed_manifest

        # Explicit re-pin mode: atomically activate raw extracts, manifest, and provenance together
        _activate_verified_generation(
            stage_raw=stage_raw,
            stage_manifest=stage_manifest,
            stage_prov=stage_prov,
            raw_dir=raw_dir,
            manifest_path=manifest_path,
            prov_path=prov_path,
            write_manifest=True,
            on_promote_step=on_promote_step,
        )
        return candidate_manifest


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

    daims_by_slug = {
        r["institution_slug"]: r for r in manifest["daims_award_type_comparison"]["by_institution"]
    }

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

        inst = INSTITUTIONS_BY_SLUG[entry["institution_slug"]]
        is_nih = entry["system"] == "NIH RePORTER API v2"
        seen_nih_appl_ids: set[int] = set()
        seen_usa_keys: set[str] = set()
        observed_legacy_n = 0
        observed_daims_n = 0
        row_count = 0

        with target.open("r", encoding="utf-8") as fh:
            for line_num, line in enumerate(fh, start=1):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ManifestError(
                        f"Malformed JSONL line {line_num} in {entry['source_id']}: {exc}"
                    ) from exc
                if not isinstance(obj, dict):
                    raise ManifestError(f"Non-object JSONL line {line_num} in {entry['source_id']}")
                if is_nih:
                    _validate_nih_row(obj, slug=inst.slug, seen_appl_ids=seen_nih_appl_ids)
                else:
                    key, award_type = _validate_usaspending_row(obj, inst=inst)
                    if key in seen_usa_keys:
                        raise ManifestError(f"Duplicate USASpending award key {key} in {entry['source_id']}")
                    seen_usa_keys.add(key)
                    if award_type in USASPENDING_DAIMS_AWARD_TYPES:
                        observed_daims_n += 1
                    elif award_type in USASPENDING_LEGACY_AWARD_TYPES:
                        observed_legacy_n += 1
                row_count += 1

        if row_count != entry["row_count"]:
            raise ManifestError(
                f"Row-count mismatch for {entry['source_id']}: expected {entry['row_count']}, got {row_count}"
            )
        if not is_nih:
            d_rec = daims_by_slug[inst.slug]
            if observed_legacy_n != d_rec["legacy_02_05_awards"] or observed_daims_n != d_rec["daims_f001_f002_awards"]:
                raise ManifestError(
                    f"DAIMS metadata disagrees with pinned Award Type distribution for {inst.slug}: "
                    f"manifest=(legacy={d_rec['legacy_02_05_awards']}, daims={d_rec['daims_f001_f002_awards']}) "
                    f"vs pinned_rows=(legacy={observed_legacy_n}, daims={observed_daims_n})"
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
