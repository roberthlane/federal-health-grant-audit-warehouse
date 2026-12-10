"""DuckDB relational warehouse, project-year agency & instrument scope alignment, and automated SQL tie-out controls."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import math
from pathlib import Path
from typing import Any

import duckdb

from .hydrate import (
    DEFAULT_MANIFEST,
    DEFAULT_RAW_DIR,
    ManifestError,
    ResolvedSnapshot,
    _json_loads_strict,
    open_pinned_snapshot,
    verify_raw_sources,
)
from .sources import (
    INSTITUTIONS,
    INSTITUTIONS_BY_SLUG,
    NIH_CONTRACT_ACTIVITY_CODES,
    NIH_ELIGIBLE_GRANT_COOP_ACTIVITY_CODES,
    NIH_IC_CODES,
    NIH_NON_ASSISTANCE_OTHER_ACTIVITY_CODES,
    NIH_OTHER_TRANSACTION_ACTIVITY_CODES,
    NON_NIH_REPORTER_IC_TO_AGENCY,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = REPO_ROOT / "data/warehouse/grant_audit.duckdb"

# Cutoff for clean FY 2022+ Treasury DATA Act outlay reporting
CLEAN_FY2022_START = "2021-10-01"
# Project-defined triage cutoff (June 30, 2026): ~160 days prior to Dec 2026 retrieval, adding a ~40-day
# reporting-lag buffer beyond the standard 2 CFR 200.344 120-day prime-recipient closeout period.
PAST_END_CUTOFF = "2026-06-30"
AGED_ZERO_OUTLAY_START_CUTOFF = "2024-09-30"
# Project's exploratory review threshold on reported indirect/direct costs (under NIH GPS 8% of MTDC
# policy for institutional training and career development; individual fellowships F30-F33 follow
# separate institutional-allowance policy and report $0 indirect costs).
FA_SCREENING_THRESHOLD_PCT = 8.05
NIH_GPS_POLICY_URL = "https://grants.nih.gov/grants/policy/nihgps/nihgps_2024.pdf#page=169"

INSTITUTIONAL_TRAINING_CODES: tuple[str, ...] = ("T32", "T34", "T35", "T90", "TL1")
INDIVIDUAL_FELLOWSHIP_CODES: tuple[str, ...] = ("F30", "F31", "F32", "F33")
CAREER_DEVELOPMENT_CODES: tuple[str, ...] = (
    "K01", "K08", "K12", "K22", "K23", "K24", "K25", "K99", "KL2",
)
TRAINING_CAREER_CODES: tuple[str, ...] = (
    *INSTITUTIONAL_TRAINING_CODES,
    *INDIVIDUAL_FELLOWSHIP_CODES,
    *CAREER_DEVELOPMENT_CODES,
)
RESEARCH_STANDARD_CODES: tuple[str, ...] = (
    "R01", "R21", "R35", "R37", "R03",
    "U01", "U19", "U54", "P01", "P30", "P50",
    "UM1", "UL1", "UG3", "UH3", "RM1", "DP1", "DP2",
)


@dataclass(frozen=True)
class SqlTestResult:
    name: str
    passed: bool
    detail: str


@dataclass(frozen=True)
class AgencyClassification:
    admin_ic_code: str | None
    admin_agency_group: str
    funding_ic_codes: str
    funding_agency_groups: str
    has_nih_funding: bool
    has_non_nih_funding: bool
    has_unknown_funding: bool
    agency_scope: str


def _parse_iso_date(val: Any) -> str | None:
    if not val:
        return None
    s = str(val).strip()
    if len(s) >= 10:
        return s[:10]
    return None


def _safe_float(val: Any, field_name: str = "numeric_field") -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise ManifestError(f"Boolean not allowed for {field_name}: {val!r}")
    out = float(val)
    if not math.isfinite(out):
        raise ManifestError(f"Non-finite or overflowed monetary value for {field_name}: {val!r}")
    return out


def _norm_upper(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip().upper()
    return s if s else None


def classify_reporter_instrument_scope(activity_code: str | None) -> str:
    """Enforce versioned, source-backed NIH activity-code catalog eligibility (https://grants.nih.gov/funding/activity-codes).

    - Blank/missing activity code -> OUT_OF_SCOPE_INSTRUMENT_UNKNOWN
    - Documented NIH R&D contracts (N01, N02, N43, N44) -> OUT_OF_SCOPE_INSTRUMENT_CONTRACT
    - Documented NIH Other Transactions (OT1, OT2, OT3) -> OUT_OF_SCOPE_INSTRUMENT_OT
    - Documented NIH extramural grant & cooperative-agreement assistance codes -> COMPARABLE_GRANT_OR_COOP_INSTRUMENT
    - Documented non-assistance & intramural-only mechanisms (SI2, FI2, Z*, loan repayment L*, IAA Y*, X*) -> OUT_OF_SCOPE_INSTRUMENT_NON_ASSISTANCE
    - Any unrecognized code (e.g. RZZ) -> OUT_OF_SCOPE_INSTRUMENT_UNRECOGNIZED_REVIEW (never admitted to comparable cohort)
    """
    code = _norm_upper(activity_code)
    if not code:
        return "OUT_OF_SCOPE_INSTRUMENT_UNKNOWN"
    if code in NIH_CONTRACT_ACTIVITY_CODES:
        return "OUT_OF_SCOPE_INSTRUMENT_CONTRACT"
    if code in NIH_OTHER_TRANSACTION_ACTIVITY_CODES:
        return "OUT_OF_SCOPE_INSTRUMENT_OT"
    if code in NIH_ELIGIBLE_GRANT_COOP_ACTIVITY_CODES:
        return "COMPARABLE_GRANT_OR_COOP_INSTRUMENT"
    if code in NIH_NON_ASSISTANCE_OTHER_ACTIVITY_CODES:
        return "OUT_OF_SCOPE_INSTRUMENT_NON_ASSISTANCE"
    return "OUT_OF_SCOPE_INSTRUMENT_UNRECOGNIZED_REVIEW"


def extract_reporter_funding_codes(fundings_raw: Any) -> tuple[list[str], bool]:
    """Extract all funding IC codes while explicitly flagging any missing, non-object, or uncoded entry."""
    if not isinstance(fundings_raw, list) or len(fundings_raw) == 0:
        return [], True
    codes: list[str] = []
    has_uncoded = False
    for item in fundings_raw:
        if not isinstance(item, dict):
            has_uncoded = True
            continue
        code = _norm_upper(item.get("code"))
        if not code:
            has_uncoded = True
            continue
        codes.append(code)
    return codes, has_uncoded


def map_reporter_ic_to_agency(code: str | None) -> str:
    """Map a 2-letter RePORTER IC code to 'NIH', a documented non-NIH agency name, or 'UNKNOWN'."""
    norm = _norm_upper(code)
    if not norm:
        return "UNKNOWN"
    if norm in NIH_IC_CODES:
        return "NIH"
    if norm in NON_NIH_REPORTER_IC_TO_AGENCY:
        return NON_NIH_REPORTER_IC_TO_AGENCY[norm]
    return "UNKNOWN"


def classify_reporter_project_year_agency(
    admin_ic_code: str | None,
    funding_ic_codes: list[str | None] | tuple[str | None, ...],
    *,
    has_uncoded_funding_entry: bool = False,
) -> AgencyClassification:
    """Classify one RePORTER project-year's agency scope keeping administering and funding fields distinct.

    Preserves incomplete funding evidence (any uncoded/blank entry alongside a valid code) as unknown
    so rows with partial agency metadata are never silently treated as exclusively NIH-funded.
    """
    norm_admin = _norm_upper(admin_ic_code)
    admin_group = map_reporter_ic_to_agency(norm_admin)

    clean_fund_codes_set: set[str] = set()
    saw_blank_code = has_uncoded_funding_entry
    for raw in funding_ic_codes:
        norm_c = _norm_upper(raw)
        if not norm_c:
            saw_blank_code = True
        else:
            clean_fund_codes_set.add(norm_c)

    clean_fund_codes = sorted(clean_fund_codes_set)
    fund_groups_set = {map_reporter_ic_to_agency(c) for c in clean_fund_codes}
    if saw_blank_code or len(clean_fund_codes) == 0:
        fund_groups_set.add("UNKNOWN")
    fund_groups = sorted(fund_groups_set)

    has_nih_funding = "NIH" in fund_groups_set
    has_non_nih_funding = any(g not in ("NIH", "UNKNOWN") for g in fund_groups_set)
    has_unknown_funding = (len(clean_fund_codes) == 0) or saw_blank_code or ("UNKNOWN" in fund_groups_set)

    admin_is_nih = admin_group == "NIH"
    admin_is_non_nih = admin_group not in ("NIH", "UNKNOWN")

    if (admin_is_nih and has_non_nih_funding) or (admin_is_non_nih and has_nih_funding) or (
        has_nih_funding and has_non_nih_funding
    ):
        scope = "MIXED_AGENCY_REVIEW"
    elif admin_group == "UNKNOWN" or has_unknown_funding:
        scope = "UNKNOWN_AGENCY_REVIEW"
    elif admin_is_nih and has_nih_funding and not has_non_nih_funding:
        scope = "NIH_ADMIN_AND_FUNDED"
    elif admin_is_non_nih and has_non_nih_funding and not has_nih_funding:
        scope = "NON_NIH_AGENCY"
    else:
        scope = "UNKNOWN_AGENCY_REVIEW"

    return AgencyClassification(
        admin_ic_code=norm_admin,
        admin_agency_group=admin_group,
        funding_ic_codes=",".join(clean_fund_codes),
        funding_agency_groups=",".join(fund_groups) if fund_groups else "UNKNOWN",
        has_nih_funding=has_nih_funding,
        has_non_nih_funding=has_non_nih_funding,
        has_unknown_funding=has_unknown_funding,
        agency_scope=scope,
    )


def build_warehouse(
    raw_dir: Path = DEFAULT_RAW_DIR,
    manifest_path: Path = DEFAULT_MANIFEST,
    db_path: Path = DEFAULT_DB_PATH,
    *,
    on_resolved_snapshot: Callable[[ResolvedSnapshot], None] | None = None,
    on_verified_snapshot: Callable[[ResolvedSnapshot, dict[str, Any]], None] | None = None,
    on_after_raw_fd_open: Callable[[ResolvedSnapshot], None] | None = None,
) -> tuple[duckdb.DuckDBPyConnection, dict[str, Any]]:
    """Pin active snapshot once (manifest bytes + raw dir FD), verify SHA-256 manifest, ingest all 12 files from that exact FD, align agency/instrument scope, and materialize marts."""
    nih_buffer: list[tuple[Any, ...]] = []
    usa_buffer: list[tuple[Any, ...]] = []

    with open_pinned_snapshot(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        on_after_raw_fd_open=on_after_raw_fd_open,
    ) as pin:
        if on_resolved_snapshot is not None:
            on_resolved_snapshot(pin.snapshot)
        manifest = verify_raw_sources(
            raw_dir=pin.snapshot.raw_dir,
            manifest_path=pin.snapshot.manifest_path,
            _pinned_snapshot=pin,
        )
        if on_verified_snapshot is not None:
            on_verified_snapshot(pin.snapshot, manifest)

        for entry in manifest["sources"]:
            rel = entry["relative_path"]
            slug = entry["institution_slug"]
            exp_uei = entry["uei"].strip().upper()
            exp_org = INSTITUTIONS_BY_SLUG[slug].nih_org_name.strip().upper()
            sid = entry["source_id"]
            hasher = hashlib.sha256()
            actual_bytes = 0

            if entry["system"] == "NIH RePORTER API v2":
                with pin.open_raw_binary(rel) as bfh:
                    for raw_line in bfh:
                        hasher.update(raw_line)
                        actual_bytes += len(raw_line)
                        line = raw_line.decode("utf-8")
                        if not line.strip():
                            continue
                        row = _json_loads_strict(line)
                        org = row.get("organization") or {}
                        ic = row.get("agency_ic_admin") or {}
                        funding_codes, has_uncoded_funding = extract_reporter_funding_codes(
                            row.get("agency_ic_fundings")
                        )
                        agency_cls = classify_reporter_project_year_agency(
                            ic.get("code") if isinstance(ic, dict) else None,
                            funding_codes,
                            has_uncoded_funding_entry=has_uncoded_funding,
                        )
                        inst_scope = classify_reporter_instrument_scope(row.get("activity_code"))
                        row_uei = _norm_upper(org.get("primary_uei"))
                        row_org_name = org.get("org_name")
                        row_org_upper = _norm_upper(row_org_name)
                        uei_ok = (row_uei == exp_uei) and (row_org_upper == exp_org)
                        nih_buffer.append(
                            (
                                sid,
                                slug,
                                exp_uei,
                                row_uei,
                                row_org_name,
                                org.get("org_city"),
                                org.get("org_state"),
                                uei_ok,
                                int(row["appl_id"]),
                                row.get("project_num"),
                                row.get("core_project_num"),
                                row.get("activity_code"),
                                int(row["fiscal_year"]) if row.get("fiscal_year") is not None else None,
                                _safe_float(row.get("award_amount"), "award_amount"),
                                _safe_float(row.get("direct_cost_amt"), "direct_cost_amt"),
                                _safe_float(row.get("indirect_cost_amt"), "indirect_cost_amt"),
                                _parse_iso_date(row.get("project_start_date")),
                                _parse_iso_date(row.get("project_end_date")),
                                _parse_iso_date(row.get("budget_start")),
                                _parse_iso_date(row.get("budget_end")),
                                _parse_iso_date(row.get("award_notice_date")),
                                bool(row["is_active"]) if row.get("is_active") is not None else None,
                                str(row["subproject_id"]) if row.get("subproject_id") is not None else None,
                                org.get("dept_type"),
                                (ic.get("abbreviation") or ic.get("code")) if isinstance(ic, dict) else None,
                                agency_cls.admin_ic_code,
                                ic.get("name") if isinstance(ic, dict) else None,
                                agency_cls.admin_agency_group,
                                agency_cls.funding_ic_codes,
                                agency_cls.funding_agency_groups,
                                agency_cls.has_nih_funding,
                                agency_cls.has_non_nih_funding,
                                agency_cls.has_unknown_funding,
                                agency_cls.agency_scope,
                                inst_scope,
                                row.get("project_title"),
                            )
                        )
            else:
                with pin.open_raw_binary(rel) as bfh:
                    for raw_line in bfh:
                        hasher.update(raw_line)
                        actual_bytes += len(raw_line)
                        line = raw_line.decode("utf-8")
                        if not line.strip():
                            continue
                        row = _json_loads_strict(line)
                        gid = str(row.get("generated_internal_id") or row.get("Award ID") or "")
                        row_uei = _norm_upper(row.get("Recipient UEI"))
                        uei_ok = row_uei == exp_uei
                        usa_buffer.append(
                            (
                                sid,
                                slug,
                                exp_uei,
                                row_uei,
                                uei_ok,
                                gid,
                                row.get("Award ID"),
                                row.get("Award Type"),
                                row.get("Recipient Name"),
                                _parse_iso_date(row.get("Start Date")),
                                _parse_iso_date(row.get("End Date")),
                                _safe_float(row.get("Award Amount"), "Award Amount"),
                                _safe_float(row.get("Total Outlays"), "Total Outlays"),
                                row.get("Awarding Agency"),
                                row.get("Awarding Sub Agency"),
                                row.get("Description"),
                            )
                        )

            if actual_bytes != entry["byte_size"] or hasher.hexdigest() != entry["sha256"]:
                raise ManifestError(
                    f"Ingested extract {sid} drifted from verified manifest (expected {entry['byte_size']} bytes / {entry['sha256']}, "
                    f"read {actual_bytes} bytes / {hasher.hexdigest()})"
                )

    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    conn = duckdb.connect(str(db_path))

    # 1. Dimension table: 6 Academic Medical Centers
    conn.execute(
        """
        CREATE TABLE dim_institution (
            institution_slug VARCHAR PRIMARY KEY,
            display_name VARCHAR NOT NULL,
            nih_org_name VARCHAR NOT NULL,
            uei VARCHAR NOT NULL UNIQUE,
            state VARCHAR NOT NULL,
            peer_group VARCHAR NOT NULL
        );
        """
    )
    conn.executemany(
        "INSERT INTO dim_institution VALUES (?, ?, ?, ?, ?, ?);",
        [
            (i.slug, i.display_name, i.nih_org_name, i.uei, i.state, i.peer_group)
            for i in INSTITUTIONS
        ],
    )

    # 2. Raw RePORTER landing table (retains raw organization/UEI + distinct administering & funding agency evidence)
    conn.execute(
        """
        CREATE TABLE raw_nih_projects (
            source_id VARCHAR NOT NULL,
            source_institution_slug VARCHAR NOT NULL,
            source_expected_uei VARCHAR NOT NULL,
            row_primary_uei VARCHAR,
            row_org_name VARCHAR,
            row_org_city VARCHAR,
            row_org_state VARCHAR,
            uei_matches_cohort BOOLEAN NOT NULL,
            appl_id BIGINT NOT NULL,
            project_num VARCHAR,
            core_project_num VARCHAR,
            activity_code VARCHAR,
            fiscal_year INTEGER,
            award_amount DOUBLE,
            direct_cost_amt DOUBLE,
            indirect_cost_amt DOUBLE,
            project_start_date DATE,
            project_end_date DATE,
            budget_start DATE,
            budget_end DATE,
            award_notice_date DATE,
            is_active BOOLEAN,
            subproject_id VARCHAR,
            dept_type VARCHAR,
            admin_ic VARCHAR,
            admin_ic_code VARCHAR,
            admin_ic_name VARCHAR,
            admin_agency_group VARCHAR NOT NULL,
            funding_ic_codes VARCHAR NOT NULL,
            funding_agency_groups VARCHAR NOT NULL,
            has_nih_funding BOOLEAN NOT NULL,
            has_non_nih_funding BOOLEAN NOT NULL,
            has_unknown_funding BOOLEAN NOT NULL,
            agency_scope VARCHAR NOT NULL,
            instrument_scope VARCHAR NOT NULL,
            project_title VARCHAR
        );
        """
    )

    # 3. Raw USASpending landing table (retains raw Recipient UEI & Award Type for provenance)
    conn.execute(
        """
        CREATE TABLE raw_usaspending_awards (
            source_id VARCHAR NOT NULL,
            source_institution_slug VARCHAR NOT NULL,
            source_expected_uei VARCHAR NOT NULL,
            row_recipient_uei VARCHAR,
            uei_matches_cohort BOOLEAN NOT NULL,
            generated_internal_id VARCHAR NOT NULL,
            award_id VARCHAR,
            award_type VARCHAR,
            recipient_name VARCHAR,
            start_date DATE,
            end_date DATE,
            award_amount DOUBLE,
            total_outlays DOUBLE,
            awarding_agency VARCHAR,
            awarding_sub_agency VARCHAR,
            description VARCHAR
        );
        """
    )

    conn.executemany(
        "INSERT INTO raw_nih_projects VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
        nih_buffer,
    )
    conn.executemany(
        "INSERT INTO raw_usaspending_awards VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
        usa_buffer,
    )

    # 3b. Quarantine tables for rows whose row-level UEI/organization disagrees with the configured 6-AMC cohort
    conn.execute(
        """
        CREATE TABLE quarantine_out_of_cohort_nih AS
        SELECT
            source_id,
            source_institution_slug,
            source_expected_uei,
            row_primary_uei,
            row_org_name,
            row_org_city,
            row_org_state,
            appl_id,
            project_num,
            UPPER(TRIM(COALESCE(core_project_num, ''))) AS fain,
            activity_code,
            fiscal_year,
            award_amount,
            direct_cost_amt,
            indirect_cost_amt,
            (subproject_id IS NOT NULL) AS is_subproject,
            project_title,
            'NIH org_names query returned distinct campus/UEI outside configured 6-AMC cohort' AS quarantine_reason
        FROM raw_nih_projects
        WHERE NOT uei_matches_cohort
        ORDER BY source_institution_slug, appl_id;
        """
    )
    conn.execute(
        """
        CREATE TABLE quarantine_out_of_cohort_usaspending AS
        SELECT
            source_id,
            source_institution_slug,
            source_expected_uei,
            row_recipient_uei,
            recipient_name,
            generated_internal_id,
            award_id,
            award_type,
            award_amount,
            total_outlays,
            'USASpending row Recipient UEI does not match configured 6-AMC cohort' AS quarantine_reason
        FROM raw_usaspending_awards
        WHERE NOT uei_matches_cohort
        ORDER BY source_institution_slug, generated_internal_id;
        """
    )

    inst_train_in = ", ".join(f"'{c}'" for c in INSTITUTIONAL_TRAINING_CODES)
    fellow_in = ", ".join(f"'{c}'" for c in INDIVIDUAL_FELLOWSHIP_CODES)
    career_in = ", ".join(f"'{c}'" for c in CAREER_DEVELOPMENT_CODES)
    train_in = ", ".join(f"'{c}'" for c in TRAINING_CAREER_CODES)
    res_in = ", ".join(f"'{c}'" for c in RESEARCH_STANDARD_CODES)

    # 4. Staged RePORTER project-years (verified in-cohort rows with mutually exclusive project-year comparison_scope)
    # Non-overlapping precedence at project-year grain:
    #   1. Instrument exclusions: N01/N02 contracts, OT2 Other Transactions
    #   2. Non-NIH awarding/funding agency exclusions (AHRQ, CDC, FDA, ATSDR, etc.)
    #   3. Mixed NIH + non-NIH agency review exclusions
    #   4. Missing/unknown agency review exclusions
    #   5. Comparable NIH grant/cooperative-agreement project-years
    conn.execute(
        f"""
        CREATE TABLE stg_nih_projects AS
        WITH dedup AS (
            SELECT *,
                   ROW_NUMBER() OVER (PARTITION BY appl_id ORDER BY source_id) AS rn
            FROM raw_nih_projects
            WHERE uei_matches_cohort
        )
        SELECT
            appl_id,
            source_institution_slug AS institution_slug,
            row_primary_uei AS recipient_uei,
            row_org_name,
            UPPER(TRIM(COALESCE(core_project_num, ''))) AS fain,
            project_num,
            COALESCE(NULLIF(UPPER(TRIM(COALESCE(activity_code, ''))), ''), 'UNKNOWN') AS activity_code,
            CASE
                WHEN UPPER(TRIM(COALESCE(activity_code, ''))) IN ({train_in}) THEN 'TRAINING_CAREER_8PCT_CAP'
                WHEN UPPER(TRIM(COALESCE(activity_code, ''))) IN ({res_in}) THEN 'RESEARCH_STANDARD'
                ELSE 'OTHER'
            END AS mechanism_class,
            CASE
                WHEN UPPER(TRIM(COALESCE(activity_code, ''))) IN ({inst_train_in}) THEN 'INSTITUTIONAL_TRAINING_T'
                WHEN UPPER(TRIM(COALESCE(activity_code, ''))) IN ({career_in}) THEN 'CAREER_DEVELOPMENT_K'
                WHEN UPPER(TRIM(COALESCE(activity_code, ''))) IN ({fellow_in}) THEN 'INDIVIDUAL_FELLOWSHIP_F'
                ELSE 'OTHER'
            END AS fa_policy_subgroup,
            admin_ic_code,
            admin_ic_name,
            admin_agency_group,
            funding_ic_codes,
            funding_agency_groups,
            has_nih_funding,
            has_non_nih_funding,
            has_unknown_funding,
            agency_scope,
            instrument_scope,
            CASE
                WHEN instrument_scope <> 'COMPARABLE_GRANT_OR_COOP_INSTRUMENT' THEN instrument_scope
                WHEN agency_scope = 'NON_NIH_AGENCY' THEN 'OUT_OF_SCOPE_NON_NIH_AGENCY'
                WHEN agency_scope = 'MIXED_AGENCY_REVIEW' THEN 'OUT_OF_SCOPE_MIXED_AGENCY'
                WHEN agency_scope = 'UNKNOWN_AGENCY_REVIEW' THEN 'OUT_OF_SCOPE_UNKNOWN_AGENCY'
                ELSE 'COMPARABLE_NIH_GRANT_OR_COOP'
            END AS comparison_scope,
            CASE
                WHEN instrument_scope <> 'COMPARABLE_GRANT_OR_COOP_INSTRUMENT' THEN 'OUT_OF_SCOPE_INSTRUMENT'
                WHEN agency_scope = 'NON_NIH_AGENCY' THEN 'OUT_OF_SCOPE_NON_NIH_AGENCY'
                WHEN agency_scope IN ('MIXED_AGENCY_REVIEW', 'UNKNOWN_AGENCY_REVIEW') THEN 'OUT_OF_SCOPE_MIXED_OR_UNKNOWN_AGENCY'
                ELSE 'COMPARABLE_NIH_GRANT_OR_COOP'
            END AS exclusion_category,
            fiscal_year,
            award_amount,
            direct_cost_amt,
            indirect_cost_amt,
            CASE
                WHEN direct_cost_amt IS NOT NULL AND indirect_cost_amt IS NOT NULL AND award_amount IS NOT NULL
                THEN ROUND(award_amount - (direct_cost_amt + indirect_cost_amt), 2)
                ELSE NULL
            END AS direct_plus_indirect_diff,
            CASE
                WHEN direct_cost_amt > 0 AND indirect_cost_amt IS NOT NULL
                THEN ROUND(100.0 * indirect_cost_amt / direct_cost_amt, 4)
                ELSE NULL
            END AS effective_fa_direct_pct,
            (subproject_id IS NOT NULL) AS is_subproject,
            COALESCE(NULLIF(TRIM(dept_type), ''), 'UNSPECIFIED') AS dept_type,
            COALESCE(NULLIF(TRIM(admin_ic), ''), 'UNSPECIFIED') AS admin_ic,
            project_start_date,
            project_end_date,
            budget_start,
            budget_end,
            award_notice_date,
            is_active,
            project_title
        FROM dedup
        WHERE rn = 1;
        """
    )

    # 5a. Full in-cohort RePORTER core award fact (preserves full source conservation across all in-cohort project-years)
    conn.execute(
        f"""
        CREATE TABLE fct_nih_core_award_fy22_25 AS
        SELECT
            recipient_uei,
            institution_slug,
            fain,
            COUNT(*) AS n_nih_records,
            COUNT(*) FILTER (WHERE NOT is_subproject) AS n_parent_records,
            COUNT(*) FILTER (WHERE is_subproject) AS n_subproject_records,
            MIN(fiscal_year) AS min_fy,
            MAX(fiscal_year) AS max_fy,
            ANY_VALUE(activity_code) AS primary_activity_code,
            ANY_VALUE(mechanism_class) AS primary_mechanism_class,
            ANY_VALUE(admin_agency_group) AS primary_admin_agency_group,
            ANY_VALUE(admin_ic) AS primary_admin_ic,
            ANY_VALUE(dept_type) AS primary_dept_type,
            MIN(project_start_date) AS nih_project_start_date,
            MAX(project_end_date) AS nih_project_end_date,
            ROUND(COALESCE(SUM(CASE WHEN NOT is_subproject THEN COALESCE(award_amount, 0.0) ELSE 0.0 END), 0.0), 2) AS nih_fy22_25_award_amount,
            ROUND(COALESCE(SUM(CASE WHEN NOT is_subproject THEN COALESCE(direct_cost_amt, 0.0) ELSE 0.0 END), 0.0), 2) AS nih_fy22_25_direct_cost,
            ROUND(COALESCE(SUM(CASE WHEN NOT is_subproject THEN COALESCE(indirect_cost_amt, 0.0) ELSE 0.0 END), 0.0), 2) AS nih_fy22_25_indirect_cost,
            ANY_VALUE(project_title) AS sample_project_title
        FROM stg_nih_projects
        WHERE fain <> ''
        GROUP BY recipient_uei, institution_slug, fain;
        """
    )

    # 5b. Comparable NIH grant & cooperative-agreement fact aggregated STRICTLY from comparable project-years
    conn.execute(
        f"""
        CREATE TABLE fct_nih_comparable_award_fy22_25 AS
        SELECT
            recipient_uei,
            institution_slug,
            fain,
            COUNT(*) AS n_nih_records,
            COUNT(*) FILTER (WHERE NOT is_subproject) AS n_parent_records,
            COUNT(*) FILTER (WHERE is_subproject) AS n_subproject_records,
            MIN(fiscal_year) AS min_fy,
            MAX(fiscal_year) AS max_fy,
            ANY_VALUE(activity_code) AS primary_activity_code,
            ANY_VALUE(mechanism_class) AS primary_mechanism_class,
            ANY_VALUE(admin_agency_group) AS primary_admin_agency_group,
            ANY_VALUE(admin_ic) AS primary_admin_ic,
            ANY_VALUE(dept_type) AS primary_dept_type,
            MIN(project_start_date) AS nih_project_start_date,
            MAX(project_end_date) AS nih_project_end_date,
            ROUND(COALESCE(SUM(CASE WHEN NOT is_subproject THEN COALESCE(award_amount, 0.0) ELSE 0.0 END), 0.0), 2) AS nih_fy22_25_award_amount,
            ROUND(COALESCE(SUM(CASE WHEN NOT is_subproject THEN COALESCE(direct_cost_amt, 0.0) ELSE 0.0 END), 0.0), 2) AS nih_fy22_25_direct_cost,
            ROUND(COALESCE(SUM(CASE WHEN NOT is_subproject THEN COALESCE(indirect_cost_amt, 0.0) ELSE 0.0 END), 0.0), 2) AS nih_fy22_25_indirect_cost,
            CASE
                WHEN SUM(CASE WHEN NOT is_subproject AND direct_cost_amt > 0 AND indirect_cost_amt IS NOT NULL THEN direct_cost_amt ELSE 0.0 END) > 0
                THEN ROUND(
                    100.0 * SUM(CASE WHEN NOT is_subproject AND direct_cost_amt > 0 AND indirect_cost_amt IS NOT NULL THEN indirect_cost_amt ELSE 0.0 END)
                    / SUM(CASE WHEN NOT is_subproject AND direct_cost_amt > 0 AND indirect_cost_amt IS NOT NULL THEN direct_cost_amt ELSE 0.0 END),
                    3
                )
                ELSE NULL
            END AS nih_weighted_fa_direct_pct,
            MAX(CASE WHEN NOT is_subproject AND mechanism_class = 'TRAINING_CAREER_8PCT_CAP' AND effective_fa_direct_pct > {FA_SCREENING_THRESHOLD_PCT} THEN 1 ELSE 0 END) = 1 AS has_8pct_cap_exception,
            ANY_VALUE(project_title) AS sample_project_title
        FROM stg_nih_projects
        WHERE fain <> ''
          AND comparison_scope = 'COMPARABLE_NIH_GRANT_OR_COOP'
        GROUP BY recipient_uei, institution_slug, fain;
        """
    )

    # 5c. Non-overlapping scope exclusions aggregated at (uei, fain, comparison_scope) from excluded project-years
    conn.execute(
        """
        CREATE TABLE nih_out_of_comparison_scope_awards AS
        SELECT
            s.institution_slug,
            d.display_name AS institution_name,
            d.state,
            s.recipient_uei,
            s.fain,
            ANY_VALUE(s.activity_code) AS activity_code,
            s.comparison_scope,
            s.exclusion_category,
            ANY_VALUE(s.admin_agency_group) AS admin_agency_group,
            ANY_VALUE(s.admin_ic) AS admin_ic,
            ANY_VALUE(s.funding_agency_groups) AS funding_agency_groups,
            COUNT(*) FILTER (WHERE NOT s.is_subproject) AS n_parent_records,
            COUNT(*) FILTER (WHERE s.is_subproject) AS n_subproject_records,
            MIN(s.fiscal_year) AS min_fy,
            MAX(s.fiscal_year) AS max_fy,
            ROUND(COALESCE(SUM(CASE WHEN NOT s.is_subproject THEN COALESCE(s.award_amount, 0.0) ELSE 0.0 END), 0.0), 2) AS nih_fy22_25_award_amount,
            ANY_VALUE(s.project_title) AS sample_project_title,
            CASE
                WHEN s.comparison_scope = 'OUT_OF_SCOPE_INSTRUMENT_CONTRACT'
                THEN 'NIH R&D contract (N-series, outside USASpending grant & cooperative-agreement assistance scope 02-05, F001/F002)'
                WHEN s.comparison_scope = 'OUT_OF_SCOPE_INSTRUMENT_OT'
                THEN 'NIH Other Transaction agreement (OT-series, outside USASpending grant & cooperative-agreement assistance scope 02-05, F001/F002)'
                WHEN s.comparison_scope = 'OUT_OF_SCOPE_INSTRUMENT_UNKNOWN'
                THEN 'Missing or blank RePORTER activity code (ineligible for grant & cooperative-agreement comparison)'
                WHEN s.comparison_scope = 'OUT_OF_SCOPE_INSTRUMENT_NON_ASSISTANCE'
                THEN 'Documented NIH non-assistance mechanism (intramural, loan repayment, or interagency; outside grant/coop scope)'
                WHEN s.comparison_scope = 'OUT_OF_SCOPE_INSTRUMENT_UNRECOGNIZED_REVIEW'
                THEN 'Unrecognized RePORTER activity code not in versioned NIH activity-code catalog (routed to review; excluded from comparable grant cohort)'
                WHEN s.comparison_scope = 'OUT_OF_SCOPE_NON_NIH_AGENCY'
                THEN 'Non-NIH RePORTER agency (outside USASpending NIH awarding-subagency filter)'
                WHEN s.comparison_scope = 'OUT_OF_SCOPE_MIXED_AGENCY'
                THEN 'Mixed NIH and non-NIH administering/funding agency evidence (excluded from clean NIH comparison for review)'
                ELSE 'Missing, incomplete, or unmapped RePORTER agency evidence (excluded from clean NIH comparison for review)'
            END AS exclusion_reason
        FROM stg_nih_projects s
        JOIN dim_institution d ON d.institution_slug = s.institution_slug
        WHERE s.fain <> ''
          AND s.comparison_scope <> 'COMPARABLE_NIH_GRANT_OR_COOP'
        GROUP BY s.institution_slug, d.display_name, d.state, s.recipient_uei, s.fain, s.comparison_scope, s.exclusion_category
        ORDER BY s.exclusion_category ASC, s.institution_slug ASC, nih_fy22_25_award_amount DESC, s.fain ASC;
        """
    )

    # 5d. Explicit conservation table for any in-cohort staged RePORTER rows lacking a core_project_num / FAIN key
    conn.execute(
        """
        CREATE TABLE nih_unkeyed_parent_rows AS
        SELECT
            s.appl_id,
            s.institution_slug,
            s.recipient_uei,
            s.project_num,
            s.activity_code,
            s.fiscal_year,
            s.is_subproject,
            s.admin_agency_group,
            s.agency_scope,
            s.instrument_scope,
            ROUND(COALESCE(s.award_amount, 0.0), 2) AS award_amount,
            s.project_title,
            'Blank core_project_num / FAIN on in-cohort RePORTER row (captured for explicit conservation; cannot join on FAIN)' AS unkeyed_reason
        FROM stg_nih_projects s
        WHERE s.fain = ''
        ORDER BY s.institution_slug, s.appl_id;
        """
    )

    # 6. Staged USASpending Awards (verified in-cohort HHS/NIH grant & cooperative-agreement awards)
    conn.execute(
        f"""
        CREATE TABLE stg_usaspending_awards AS
        WITH base AS (
            SELECT
                source_id,
                row_recipient_uei AS recipient_uei,
                source_institution_slug AS institution_slug,
                UPPER(TRIM(COALESCE(award_id, ''))) AS fain,
                generated_internal_id,
                COALESCE(NULLIF(TRIM(award_type), ''), 'UNSPECIFIED') AS award_type,
                recipient_name,
                start_date,
                end_date,
                award_amount,
                total_outlays,
                awarding_agency,
                awarding_sub_agency,
                description,
                ROW_NUMBER() OVER (
                    PARTITION BY generated_internal_id
                    ORDER BY source_id, award_id, award_amount
                ) AS gid_rn
            FROM raw_usaspending_awards
            WHERE uei_matches_cohort
        ),
        dedup_gid AS (
            SELECT * FROM base WHERE gid_rn = 1 AND fain <> ''
        )
        SELECT
            recipient_uei,
            institution_slug,
            fain,
            COUNT(*) AS n_usa_award_rows,
            MIN(generated_internal_id) AS generated_internal_id,
            MIN(award_type) AS award_type,
            ANY_VALUE(recipient_name) AS recipient_name,
            MIN(start_date) AS usa_start_date,
            MAX(end_date) AS usa_end_date,
            ROUND(COALESCE(SUM(COALESCE(award_amount, 0.0)), 0.0), 2) AS usa_award_amount,
            CASE
                WHEN COUNT(total_outlays) > 0 THEN ROUND(SUM(total_outlays), 2)
                ELSE NULL
            END AS usa_total_outlays,
            (COUNT(total_outlays) > 0) AS outlay_reported_flag,
            CASE
                WHEN MIN(start_date) IS NULL THEN 'UNKNOWN_START_DATE'
                WHEN MIN(start_date) >= DATE '{CLEAN_FY2022_START}' THEN 'FY2022_PLUS_CLEAN'
                ELSE 'PRE_FY2022_LEGACY'
            END AS award_cohort_period
        FROM dedup_gid
        GROUP BY recipient_uei, institution_slug, fain;
        """
    )

    # 6b. Explicit conservation table capturing any conflicting duplicate generated_internal_id or blank-FAIN USASpending rows
    conn.execute(
        """
        CREATE TABLE usaspending_conflicting_or_unkeyed_rows AS
        WITH base AS (
            SELECT
                source_id,
                source_institution_slug AS institution_slug,
                row_recipient_uei AS recipient_uei,
                UPPER(TRIM(COALESCE(award_id, ''))) AS fain,
                generated_internal_id,
                award_type,
                ROUND(COALESCE(award_amount, 0.0), 2) AS award_amount,
                ROW_NUMBER() OVER (
                    PARTITION BY generated_internal_id
                    ORDER BY source_id, award_id, award_amount
                ) AS gid_rn
            FROM raw_usaspending_awards
            WHERE uei_matches_cohort
        )
        SELECT
            source_id,
            institution_slug,
            recipient_uei,
            fain,
            generated_internal_id,
            award_type,
            award_amount,
            CASE
                WHEN gid_rn > 1 THEN 'Conflicting duplicate generated_internal_id across or within USASpending extracts'
                ELSE 'Blank Award ID / FAIN on in-cohort USASpending row'
            END AS exclusion_reason
        FROM base
        WHERE gid_rn > 1 OR fain = ''
        ORDER BY source_id, generated_internal_id;
        """
    )

    # 7. Mart 1: Scope-Aligned NIH Grant & Cooperative-Agreement Screening Mart
    # Joins USASpending HHS/NIH grants/coops against comparable NIH-administered & NIH-funded RePORTER grants/coops.
    conn.execute(
        f"""
        CREATE TABLE mart_grant_reconciliation AS
        WITH joined AS (
            SELECT
                COALESCE(u.recipient_uei, n.recipient_uei) AS recipient_uei,
                COALESCE(u.institution_slug, n.institution_slug) AS institution_slug,
                COALESCE(u.fain, n.fain) AS fain,
                (n.fain IS NOT NULL) AS in_nih_reporter,
                (u.fain IS NOT NULL) AS in_usaspending,
                n.primary_activity_code,
                n.primary_mechanism_class,
                n.primary_admin_agency_group,
                n.primary_admin_ic,
                n.primary_dept_type,
                n.n_nih_records,
                n.n_parent_records,
                n.n_subproject_records,
                n.min_fy AS nih_min_fy,
                n.max_fy AS nih_max_fy,
                n.nih_project_start_date,
                n.nih_project_end_date,
                COALESCE(n.nih_fy22_25_award_amount, 0.0) AS nih_fy22_25_award_amount,
                COALESCE(n.nih_fy22_25_direct_cost, 0.0) AS nih_fy22_25_direct_cost,
                COALESCE(n.nih_fy22_25_indirect_cost, 0.0) AS nih_fy22_25_indirect_cost,
                n.nih_weighted_fa_direct_pct,
                COALESCE(n.has_8pct_cap_exception, FALSE) AS has_8pct_cap_exception,
                n.sample_project_title,
                u.generated_internal_id,
                u.award_type,
                u.usa_start_date,
                u.usa_end_date,
                COALESCE(u.usa_award_amount, 0.0) AS usa_award_amount,
                u.usa_total_outlays,
                COALESCE(u.outlay_reported_flag, FALSE) AS outlay_reported_flag,
                COALESCE(u.award_cohort_period,
                    CASE
                        WHEN n.nih_project_start_date IS NULL THEN 'UNKNOWN_START_DATE'
                        WHEN n.nih_project_start_date >= DATE '{CLEAN_FY2022_START}' THEN 'FY2022_PLUS_CLEAN'
                        ELSE 'PRE_FY2022_LEGACY'
                    END
                ) AS award_cohort_period,
                ROUND(COALESCE(u.usa_award_amount, 0.0) - COALESCE(n.nih_fy22_25_award_amount, 0.0), 2) AS usa_minus_nih_diff
            FROM stg_usaspending_awards u
            FULL OUTER JOIN fct_nih_comparable_award_fy22_25 n
                ON u.recipient_uei = n.recipient_uei AND u.fain = n.fain
        )
        SELECT
            j.*,
            d.display_name AS institution_name,
            d.state,
            d.peer_group,
            CASE
                WHEN j.in_nih_reporter AND NOT j.in_usaspending THEN 'REPORTER_ONLY_UNMATCHED'
                WHEN j.in_usaspending AND NOT j.in_nih_reporter THEN 'USASPENDING_ONLY_UNMATCHED'
                WHEN ABS(j.usa_minus_nih_diff) <= GREATEST(100.0, 0.005 * GREATEST(ABS(j.usa_award_amount), ABS(j.nih_fy22_25_award_amount)))
                    THEN 'MATCHED_EXACT_OR_CLOSE'
                WHEN j.award_cohort_period = 'UNKNOWN_START_DATE'
                    THEN 'MATCHED_UNKNOWN_START_DATE_REVIEW'
                WHEN j.award_cohort_period = 'PRE_FY2022_LEGACY' AND j.usa_award_amount > j.nih_fy22_25_award_amount
                    THEN 'MATCHED_POSSIBLE_PRE_FY2022_TIMING'
                WHEN j.award_cohort_period = 'FY2022_PLUS_CLEAN'
                     AND j.usa_award_amount > j.nih_fy22_25_award_amount
                     AND j.usa_end_date > DATE '2025-09-30'
                    THEN 'MATCHED_POSSIBLE_POST_FY2025_TIMING'
                ELSE 'MATCHED_VARIANCE_FOR_REVIEW'
            END AS reconciliation_status,
            CASE
                WHEN j.in_usaspending AND j.outlay_reported_flag AND j.usa_award_amount > 0
                THEN ROUND(100.0 * j.usa_total_outlays / j.usa_award_amount, 2)
                ELSE NULL
            END AS outlay_pct_of_obligation,
            CASE
                WHEN j.in_usaspending AND j.outlay_reported_flag
                THEN ROUND(j.usa_award_amount - j.usa_total_outlays, 2)
                ELSE NULL
            END AS unexpended_obligated_balance,
            CASE
                WHEN NOT j.in_usaspending THEN 'NOT_IN_USASPENDING'
                WHEN j.award_cohort_period = 'UNKNOWN_START_DATE' THEN 'EXCLUDED_UNKNOWN_START_DATE'
                WHEN j.award_cohort_period = 'PRE_FY2022_LEGACY' THEN 'EXCLUDED_PRE_FY2022_DATA_ACT_CUTOFF'
                WHEN NOT j.outlay_reported_flag THEN 'OUTLAY_NOT_REPORTED_NULL'
                WHEN j.usa_total_outlays > j.usa_award_amount + 1.0 THEN 'OVER_OUTLAYED_NEGATIVE_BALANCE'
                WHEN j.usa_award_amount >= 250000.0 AND j.usa_start_date <= DATE '{AGED_ZERO_OUTLAY_START_CUTOFF}' AND j.usa_total_outlays = 0.0
                    THEN 'AGED_ZERO_OUTLAY'
                WHEN j.usa_end_date IS NULL THEN 'MISSING_END_DATE_NO_CUTOFF_TEST'
                WHEN j.usa_end_date < DATE '{PAST_END_CUTOFF}' AND (j.usa_award_amount - j.usa_total_outlays) >= 50000.0
                     AND j.usa_award_amount > 0 AND (j.usa_total_outlays / j.usa_award_amount) < 0.85
                    THEN 'PAST_END_UNLIQUIDATED'
                WHEN j.usa_end_date < DATE '{PAST_END_CUTOFF}' THEN 'PAST_CUTOFF_NO_LIQUIDATION_FLAG'
                ELSE 'END_DATE_ON_OR_AFTER_CUTOFF'
            END AS outlay_audit_status
        FROM joined j
        JOIN dim_institution d ON d.institution_slug = j.institution_slug;
        """
    )

    # 8. Mart 2: NIH F&A Exploratory Screening Mart (aligned strictly to verified NIH-administered & NIH-funded parent rows)
    conn.execute(
        f"""
        CREATE TABLE mart_fa_compliance_audit AS
        SELECT
            s.appl_id,
            s.institution_slug,
            d.display_name AS institution_name,
            d.state,
            s.recipient_uei,
            s.fain,
            s.project_num,
            s.activity_code,
            s.mechanism_class,
            s.fa_policy_subgroup,
            s.agency_scope,
            s.admin_agency_group,
            s.fiscal_year,
            s.dept_type,
            s.admin_ic,
            s.award_amount,
            s.direct_cost_amt,
            s.indirect_cost_amt,
            s.direct_plus_indirect_diff,
            s.effective_fa_direct_pct,
            (s.mechanism_class = 'TRAINING_CAREER_8PCT_CAP' AND s.effective_fa_direct_pct > {FA_SCREENING_THRESHOLD_PCT}) AS exceeds_8pct_direct_benchmark,
            s.project_title
        FROM stg_nih_projects s
        JOIN dim_institution d ON d.institution_slug = s.institution_slug
        WHERE NOT s.is_subproject
          AND s.agency_scope = 'NIH_ADMIN_AND_FUNDED'
          AND s.direct_cost_amt > 0
          AND s.indirect_cost_amt IS NOT NULL;
        """
    )

    return conn, manifest


def run_warehouse_tests(conn: duckdb.DuckDBPyConnection) -> list[SqlTestResult]:
    """Run deterministic SQL integrity, quarantine, instrument+agency scope alignment, and independent $0.00 controls."""
    results: list[SqlTestResult] = []

    def check(name: str, passed: bool, detail: str) -> None:
        results.append(SqlTestResult(name=name, passed=passed, detail=detail))

    # 1. Unique primary keys
    dup_nih = conn.execute("SELECT COUNT(*) - COUNT(DISTINCT appl_id) FROM stg_nih_projects").fetchone()[0]
    check("unique_stg_nih_appl_id", dup_nih == 0, f"duplicate appl_id count={dup_nih}")

    dup_recon = conn.execute(
        "SELECT COUNT(*) - COUNT(DISTINCT recipient_uei || '|' || fain) FROM mart_grant_reconciliation"
    ).fetchone()[0]
    check("unique_mart_reconciliation_pk", dup_recon == 0, f"duplicate (uei, fain) count={dup_recon}")

    # 2. Raw-to-staged + quarantine conservation (RePORTER)
    raw_nih_cnt, raw_nih_parent_usd = conn.execute(
        "SELECT COUNT(*), ROUND(SUM(CASE WHEN subproject_id IS NULL THEN COALESCE(award_amount, 0.0) ELSE 0.0 END), 2) FROM raw_nih_projects"
    ).fetchone()
    stg_nih_cnt, stg_nih_parent_usd = conn.execute(
        "SELECT COUNT(*), ROUND(SUM(CASE WHEN NOT is_subproject THEN COALESCE(award_amount, 0.0) ELSE 0.0 END), 2) FROM stg_nih_projects"
    ).fetchone()
    q_nih_cnt, q_nih_parent_usd = conn.execute(
        "SELECT COUNT(*), ROUND(COALESCE(SUM(CASE WHEN NOT is_subproject THEN COALESCE(award_amount, 0.0) ELSE 0.0 END), 0.0), 2) FROM quarantine_out_of_cohort_nih"
    ).fetchone()
    row_ok = raw_nih_cnt == (stg_nih_cnt + q_nih_cnt)
    usd_diff = abs(round((raw_nih_parent_usd or 0.0) - ((stg_nih_parent_usd or 0.0) + (q_nih_parent_usd or 0.0)), 2))
    check(
        "nih_raw_to_staged_plus_quarantine_conservation",
        row_ok and usd_diff < 0.01,
        f"raw={raw_nih_cnt} == staged({stg_nih_cnt}) + quarantined({q_nih_cnt}); quarantined parent=${q_nih_parent_usd:,.2f}, diff=${usd_diff:,.2f}",
    )

    # 2b. Raw-to-staged + quarantine + conflicting/unkeyed conservation (USASpending)
    raw_usa_cnt, raw_usa_usd = conn.execute(
        "SELECT COUNT(*), ROUND(COALESCE(SUM(COALESCE(award_amount, 0.0)), 0.0), 2) FROM raw_usaspending_awards"
    ).fetchone()
    stg_usa_rows, stg_usa_usd = conn.execute(
        "SELECT COALESCE(SUM(n_usa_award_rows), 0), ROUND(COALESCE(SUM(usa_award_amount), 0.0), 2) FROM stg_usaspending_awards"
    ).fetchone()
    q_usa_cnt, q_usa_usd = conn.execute(
        "SELECT COUNT(*), ROUND(COALESCE(SUM(COALESCE(award_amount, 0.0)), 0.0), 2) FROM quarantine_out_of_cohort_usaspending"
    ).fetchone()
    conf_usa_cnt, conf_usa_usd = conn.execute(
        "SELECT COUNT(*), ROUND(COALESCE(SUM(COALESCE(award_amount, 0.0)), 0.0), 2) FROM usaspending_conflicting_or_unkeyed_rows"
    ).fetchone()
    usa_raw_row_ok = raw_usa_cnt == (stg_usa_rows + q_usa_cnt + conf_usa_cnt)
    usa_raw_usd_diff = abs(
        round((raw_usa_usd or 0.0) - ((stg_usa_usd or 0.0) + (q_usa_usd or 0.0) + (conf_usa_usd or 0.0)), 2)
    )
    check(
        "usaspending_raw_to_staged_plus_quarantine_conservation",
        usa_raw_row_ok and usa_raw_usd_diff < 0.01 and conf_usa_cnt == 0,
        (
            f"raw={raw_usa_cnt} (${raw_usa_usd:,.2f}) == staged({stg_usa_rows}, ${stg_usa_usd:,.2f}) + "
            f"quarantined({q_usa_cnt}, ${q_usa_usd:,.2f}) + conflicting/unkeyed({conf_usa_cnt}, ${conf_usa_usd:,.2f}) "
            f"(diff=${usa_raw_usd_diff:,.2f})"
        ),
    )

    # 3. Full in-cohort RePORTER parent conservation across ALL staged parent rows (including any unkeyed blank-FAIN rows!)
    stg_all_parent_rows, stg_all_parent_usd = conn.execute(
        "SELECT COUNT(*), ROUND(COALESCE(SUM(COALESCE(award_amount, 0.0)), 0.0), 2) FROM stg_nih_projects WHERE NOT is_subproject"
    ).fetchone()
    unkeyed_parent_rows, unkeyed_parent_usd = conn.execute(
        "SELECT COUNT(*), ROUND(COALESCE(SUM(COALESCE(award_amount, 0.0)), 0.0), 2) FROM nih_unkeyed_parent_rows WHERE NOT is_subproject"
    ).fetchone()
    full_nih_keys, full_nih_usd = conn.execute(
        "SELECT COUNT(*), ROUND(COALESCE(SUM(nih_fy22_25_award_amount), 0.0), 2) FROM fct_nih_core_award_fy22_25"
    ).fetchone()
    comp_nih_keys, comp_nih_usd = conn.execute(
        "SELECT COUNT(*), ROUND(COALESCE(SUM(nih_fy22_25_award_amount), 0.0), 2) FROM mart_grant_reconciliation WHERE in_nih_reporter"
    ).fetchone()
    inst_excl_keys, inst_excl_usd = conn.execute(
        "SELECT COUNT(*), ROUND(COALESCE(SUM(nih_fy22_25_award_amount), 0.0), 2) FROM nih_out_of_comparison_scope_awards WHERE exclusion_category = 'OUT_OF_SCOPE_INSTRUMENT'"
    ).fetchone()
    ag_excl_keys, ag_excl_usd = conn.execute(
        "SELECT COUNT(*), ROUND(COALESCE(SUM(nih_fy22_25_award_amount), 0.0), 2) FROM nih_out_of_comparison_scope_awards WHERE exclusion_category = 'OUT_OF_SCOPE_NON_NIH_AGENCY'"
    ).fetchone()
    mx_excl_keys, mx_excl_usd = conn.execute(
        "SELECT COUNT(*), ROUND(COALESCE(SUM(nih_fy22_25_award_amount), 0.0), 2) FROM nih_out_of_comparison_scope_awards WHERE exclusion_category = 'OUT_OF_SCOPE_MIXED_OR_UNKNOWN_AGENCY'"
    ).fetchone()
    comp_parent_rows = conn.execute("SELECT COALESCE(SUM(n_parent_records), 0) FROM fct_nih_comparable_award_fy22_25").fetchone()[0]
    excl_parent_rows = conn.execute("SELECT COALESCE(SUM(n_parent_records), 0) FROM nih_out_of_comparison_scope_awards").fetchone()[0]
    py_rows_ok = stg_all_parent_rows == (comp_parent_rows + excl_parent_rows + unkeyed_parent_rows)
    fact_vs_stg_diff = abs(round((stg_all_parent_usd or 0.0) - ((full_nih_usd or 0.0) + (unkeyed_parent_usd or 0.0)), 2))
    scope_diff = abs(
        round(
            (stg_all_parent_usd or 0.0)
            - ((comp_nih_usd or 0.0) + (inst_excl_usd or 0.0) + (ag_excl_usd or 0.0) + (mx_excl_usd or 0.0) + (unkeyed_parent_usd or 0.0)),
            2,
        )
    )
    check(
        "nih_in_cohort_to_comparable_plus_scope_exclusions_tieout",
        py_rows_ok and fact_vs_stg_diff < 0.01 and scope_diff < 0.01 and unkeyed_parent_rows == 0,
        (
            f"staged in-cohort=${stg_all_parent_usd:,.2f} ({full_nih_keys} keyed, {stg_all_parent_rows} parent yrs) == "
            f"comparable NIH=${comp_nih_usd:,.2f} ({comp_nih_keys} keys) + "
            f"instrument excl=${inst_excl_usd:,.2f} ({inst_excl_keys} keys) + "
            f"non-NIH agency=${ag_excl_usd:,.2f} ({ag_excl_keys} keys) + "
            f"mixed/unknown agency=${mx_excl_usd:,.2f} ({mx_excl_keys} keys) + "
            f"unkeyed parent=${unkeyed_parent_usd:,.2f} ({unkeyed_parent_rows} rows) (diff=${scope_diff:,.2f})"
        ),
    )

    # 4. Every staged/mart recipient_uei must match dim_institution.uei
    bad_uei = conn.execute(
        """
        SELECT COUNT(*) FROM mart_grant_reconciliation m
        JOIN dim_institution d ON d.institution_slug = m.institution_slug
        WHERE m.recipient_uei <> d.uei
        """
    ).fetchone()[0]
    check("cohort_uei_attribution_integrity", bad_uei == 0, f"mismatched mart UEI rows={bad_uei}")

    # 5. Exact $0.00 independent source-to-mart tie-out: Comparable NIH parent awards -> reconciliation mart
    nih_comp_fct_sum = conn.execute(
        "SELECT ROUND(COALESCE(SUM(nih_fy22_25_award_amount), 0.0), 2) FROM fct_nih_comparable_award_fy22_25"
    ).fetchone()[0]
    nih_mart_sum = conn.execute(
        "SELECT ROUND(COALESCE(SUM(nih_fy22_25_award_amount), 0.0), 2) FROM mart_grant_reconciliation"
    ).fetchone()[0]
    nih_diff = abs(round((nih_comp_fct_sum or 0.0) - (nih_mart_sum or 0.0), 2))
    check(
        "dollar_tieout_nih_comparable_source_to_mart",
        nih_diff < 0.01,
        f"NIH comparable fct=${nih_comp_fct_sum:,.2f} vs mart=${nih_mart_sum:,.2f} (diff=${nih_diff:,.2f})",
    )

    # 6. Exact $0.00 independent source-to-mart tie-out: USASpending obligations -> reconciliation mart
    usa_stg_sum = conn.execute("SELECT ROUND(COALESCE(SUM(usa_award_amount), 0.0), 2) FROM stg_usaspending_awards").fetchone()[0]
    usa_mart_sum = conn.execute("SELECT ROUND(COALESCE(SUM(usa_award_amount), 0.0), 2) FROM mart_grant_reconciliation").fetchone()[0]
    usa_diff = abs(round((usa_stg_sum or 0.0) - (usa_mart_sum or 0.0), 2))
    check(
        "dollar_tieout_usaspending_source_to_mart",
        usa_diff < 0.01,
        f"USASpending stg=${usa_stg_sum:,.2f} vs mart=${usa_mart_sum:,.2f} (diff=${usa_diff:,.2f})",
    )

    # 7. NIH reported component bound: award_amount never exceeds direct + indirect + $2
    pos_excess = conn.execute(
        "SELECT COUNT(*) FROM stg_nih_projects WHERE direct_plus_indirect_diff IS NOT NULL AND direct_plus_indirect_diff > 2.0"
    ).fetchone()[0]
    neg_gaps_all = conn.execute(
        "SELECT COUNT(*) FROM stg_nih_projects WHERE direct_plus_indirect_diff IS NOT NULL AND direct_plus_indirect_diff < -2.0"
    ).fetchone()[0]
    neg_gaps_nih = conn.execute(
        "SELECT COUNT(*) FROM stg_nih_projects WHERE agency_scope = 'NIH_ADMIN_AND_FUNDED' AND direct_plus_indirect_diff IS NOT NULL AND direct_plus_indirect_diff < -2.0"
    ).fetchone()[0]
    check(
        "nih_net_award_never_exceeds_direct_plus_indirect",
        pos_excess == 0,
        f"positive excess (>+$2)={pos_excess}; negative net-to-components gaps (<-$2, requiring review): {neg_gaps_nih} NIH / {neg_gaps_all} total in-cohort",
    )

    # 8. Mutually exclusive complete classification & zero leaked instruments or non-NIH agencies in comparison & F&A marts
    null_status = conn.execute(
        "SELECT COUNT(*) FROM mart_grant_reconciliation WHERE reconciliation_status IS NULL OR outlay_audit_status IS NULL OR award_cohort_period IS NULL"
    ).fetchone()[0]
    eligible_codes_sql = ", ".join(f"'{c}'" for c in sorted(NIH_ELIGIBLE_GRANT_COOP_ACTIVITY_CODES))
    leaked_non_grant = conn.execute(
        f"""
        SELECT COUNT(*) FROM mart_grant_reconciliation
        WHERE in_nih_reporter
          AND (
            primary_activity_code IS NULL
            OR TRIM(primary_activity_code) = ''
            OR primary_activity_code NOT IN ({eligible_codes_sql})
          )
        """
    ).fetchone()[0]
    leaked_non_nih_recon = conn.execute(
        "SELECT COUNT(*) FROM mart_grant_reconciliation WHERE in_nih_reporter AND primary_admin_agency_group <> 'NIH'"
    ).fetchone()[0]
    leaked_non_nih_fa = conn.execute(
        "SELECT COUNT(*) FROM mart_fa_compliance_audit WHERE agency_scope <> 'NIH_ADMIN_AND_FUNDED'"
    ).fetchone()[0]
    check(
        "complete_mutually_exclusive_status",
        null_status == 0 and leaked_non_grant == 0 and leaked_non_nih_recon == 0 and leaked_non_nih_fa == 0,
        f"null status={null_status}; leaked non-grant/blank instruments={leaked_non_grant}; leaked non-NIH recon={leaked_non_nih_recon}; leaked non-NIH F&A={leaked_non_nih_fa}",
    )

    # 9. Zero fake zero outlays: rows with outlay_reported_flag = FALSE must have NULL usa_total_outlays
    bad_null_outlay = conn.execute(
        "SELECT COUNT(*) FROM mart_grant_reconciliation WHERE NOT outlay_reported_flag AND usa_total_outlays IS NOT NULL"
    ).fetchone()[0]
    check("preserve_null_vs_zero_outlays", bad_null_outlay == 0, f"inconsistent null outlay flags={bad_null_outlay}")

    # 10. Pre-FY2022 legacy AND unknown-start awards strictly excluded from DATA Act outlay delinquency flags
    leaked_excluded = conn.execute(
        """
        SELECT COUNT(*) FROM mart_grant_reconciliation
        WHERE award_cohort_period IN ('PRE_FY2022_LEGACY', 'UNKNOWN_START_DATE')
          AND outlay_audit_status IN ('PAST_END_UNLIQUIDATED', 'AGED_ZERO_OUTLAY', 'OVER_OUTLAYED_NEGATIVE_BALANCE')
        """
    ).fetchone()[0]
    check("enforce_fy2022_data_act_outlay_cutoff", leaked_excluded == 0, f"leaked pre-FY22/unknown-start outlay flags={leaked_excluded}")

    # 11. All 6 institutions populated in both NIH RePORTER and USASpending
    inst_both = conn.execute(
        """
        SELECT COUNT(*) FROM (
            SELECT institution_slug
            FROM mart_grant_reconciliation
            GROUP BY institution_slug
            HAVING SUM(CASE WHEN in_nih_reporter THEN 1 ELSE 0 END) > 0
               AND SUM(CASE WHEN in_usaspending THEN 1 ELSE 0 END) > 0
        )
        """
    ).fetchone()[0]
    check("all_six_institutions_populated_both_ledgers", inst_both == 6, f"institutions in both ledgers={inst_both}/6")

    return results
