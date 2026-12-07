"""DuckDB relational warehouse, cross-system federal grant screening, and automated SQL tie-out tests."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

import duckdb

from .hydrate import DEFAULT_MANIFEST, DEFAULT_RAW_DIR, verify_raw_sources
from .sources import INSTITUTIONS, INSTITUTIONS_BY_SLUG

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = REPO_ROOT / "data/warehouse/grant_audit.duckdb"

# Cutoff for clean FY 2022+ Treasury DATA Act outlay reporting
CLEAN_FY2022_START = "2021-10-01"
# Project-defined triage cutoff (June 30, 2026): ~160 days prior to Dec 2026 retrieval, adding a ~40-day
# reporting-lag buffer beyond the standard 2 CFR 200.344 120-day prime-recipient closeout period.
PAST_END_CUTOFF = "2026-06-30"
AGED_ZERO_OUTLAY_START_CUTOFF = "2024-09-30"
# NIH Grants Policy Statement / 2 CFR 200.414 caps training/career F&A at 8% of MTDC (MTDC <= Direct Costs);
# 8.05% of reported direct costs is this project's conservative screening threshold.
FA_SCREENING_THRESHOLD_PCT = 8.05

TRAINING_CAREER_CODES = (
    "T32", "T34", "T35", "T90", "TL1",
    "F30", "F31", "F32", "F33",
    "K01", "K08", "K12", "K22", "K23", "K24", "K25", "K99", "KL2",
)
RESEARCH_STANDARD_CODES = (
    "R01", "R21", "R35", "R37", "R03",
    "U01", "U19", "U54", "P01", "P30", "P50",
    "UM1", "UL1", "UG3", "UH3", "RM1", "DP1", "DP2",
)


@dataclass(frozen=True)
class SqlTestResult:
    name: str
    passed: bool
    detail: str


def _parse_iso_date(val: Any) -> str | None:
    if not val:
        return None
    s = str(val).strip()
    if len(s) >= 10:
        return s[:10]
    return None


def _safe_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    return float(val)


def _norm_upper(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip().upper()
    return s if s else None


def build_warehouse(
    raw_dir: Path = DEFAULT_RAW_DIR,
    manifest_path: Path = DEFAULT_MANIFEST,
    db_path: Path = DEFAULT_DB_PATH,
) -> tuple[duckdb.DuckDBPyConnection, dict[str, Any]]:
    """Verify raw SHA-256 manifest, ingest all 12 JSONL files into DuckDB, quarantine out-of-cohort rows, and materialize marts."""
    manifest = verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path)
    raw_dir = raw_dir.resolve()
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

    # 2. Raw NIH RePORTER landing table (retains all raw rows & raw organization/UEI fields for provenance)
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

    nih_buffer: list[tuple[Any, ...]] = []
    usa_buffer: list[tuple[Any, ...]] = []

    for entry in manifest["sources"]:
        path = raw_dir / entry["relative_path"]
        slug = entry["institution_slug"]
        exp_uei = entry["uei"].strip().upper()
        exp_org = INSTITUTIONS_BY_SLUG[slug].nih_org_name.strip().upper()
        sid = entry["source_id"]

        if entry["system"] == "NIH RePORTER API v2":
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    org = row.get("organization") or {}
                    ic = row.get("agency_ic_admin") or {}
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
                            _safe_float(row.get("award_amount")),
                            _safe_float(row.get("direct_cost_amt")),
                            _safe_float(row.get("indirect_cost_amt")),
                            _parse_iso_date(row.get("project_start_date")),
                            _parse_iso_date(row.get("project_end_date")),
                            _parse_iso_date(row.get("budget_start")),
                            _parse_iso_date(row.get("budget_end")),
                            _parse_iso_date(row.get("award_notice_date")),
                            bool(row["is_active"]) if row.get("is_active") is not None else None,
                            str(row["subproject_id"]) if row.get("subproject_id") is not None else None,
                            org.get("dept_type"),
                            ic.get("abbreviation") or ic.get("code"),
                            row.get("project_title"),
                        )
                    )
        else:
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    row = json.loads(line)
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
                            _safe_float(row.get("Award Amount")),
                            _safe_float(row.get("Total Outlays")),
                            row.get("Awarding Agency"),
                            row.get("Awarding Sub Agency"),
                            row.get("Description"),
                        )
                    )

    conn.executemany(
        "INSERT INTO raw_nih_projects VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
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

    train_in = ", ".join(f"'{c}'" for c in TRAINING_CAREER_CODES)
    res_in = ", ".join(f"'{c}'" for c in RESEARCH_STANDARD_CODES)

    # 4. Staged NIH Projects (verified in-cohort rows only, deduplicated deterministically by appl_id, keyed by verified row_primary_uei)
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
            UPPER(TRIM(COALESCE(activity_code, 'UNKNOWN'))) AS activity_code,
            CASE
                WHEN UPPER(TRIM(COALESCE(activity_code, ''))) IN ({train_in}) THEN 'TRAINING_CAREER_8PCT_CAP'
                WHEN UPPER(TRIM(COALESCE(activity_code, ''))) IN ({res_in}) THEN 'RESEARCH_STANDARD'
                ELSE 'OTHER'
            END AS mechanism_class,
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

    # 5. Fact table: NIH Core Award grain (recipient_uei, fain) across FY 2022–2025
    # Exclude subproject rows from parent summation to avoid double-counting P01/P30/U54 parent totals.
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
        GROUP BY recipient_uei, institution_slug, fain;
        """
    )

    # 6. Staged USASpending Awards (verified in-cohort rows, deduplicated to (recipient_uei, fain), explicit UNKNOWN_START_DATE cohort)
    conn.execute(
        f"""
        CREATE TABLE stg_usaspending_awards AS
        WITH base AS (
            SELECT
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
                ROW_NUMBER() OVER (PARTITION BY generated_internal_id ORDER BY source_id) AS gid_rn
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

    # 7. Mart 1: Cross-System Grant Screening Mart (USASpending cumulative obligations/outlays vs. NIH FY22-25 parent awards)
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
            FULL OUTER JOIN fct_nih_core_award_fy22_25 n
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
                WHEN j.usa_end_date < DATE '{PAST_END_CUTOFF}' AND (j.usa_award_amount - j.usa_total_outlays) >= 50000.0
                     AND j.usa_award_amount > 0 AND (j.usa_total_outlays / j.usa_award_amount) < 0.85
                    THEN 'PAST_END_UNLIQUIDATED'
                WHEN j.usa_end_date < DATE '{PAST_END_CUTOFF}' THEN 'CLOSED_NORMAL_LIQUIDATION'
                ELSE 'ACTIVE_IN_PERIOD'
            END AS outlay_audit_status
        FROM joined j
        JOIN dim_institution d ON d.institution_slug = j.institution_slug;
        """
    )

    # 8. Mart 2: 2 CFR 200.414 / NIH 8% MTDC F&A Screening Mart (Project-year parent awards with positive direct costs)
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
          AND s.direct_cost_amt > 0
          AND s.indirect_cost_amt IS NOT NULL;
        """
    )

    return conn, manifest


def run_warehouse_tests(conn: duckdb.DuckDBPyConnection) -> list[SqlTestResult]:
    """Run deterministic SQL integrity, cohort-attribution, row-conservation, and source-to-mart $0.00 tie-out checks."""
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

    # 2. Raw-to-staged + quarantine conservation (ensures no silent drops or out-of-cohort UEI attribution)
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

    # 3. Every staged/mart recipient_uei must match dim_institution.uei
    bad_uei = conn.execute(
        """
        SELECT COUNT(*) FROM mart_grant_reconciliation m
        JOIN dim_institution d ON d.institution_slug = m.institution_slug
        WHERE m.recipient_uei <> d.uei
        """
    ).fetchone()[0]
    check("cohort_uei_attribution_integrity", bad_uei == 0, f"mismatched mart UEI rows={bad_uei}")

    # 4. Exact $0.00 source-to-mart tie-out: NIH in-cohort parent awards -> reconciliation mart
    nih_fct_sum = conn.execute("SELECT ROUND(SUM(nih_fy22_25_award_amount), 2) FROM fct_nih_core_award_fy22_25").fetchone()[0]
    nih_mart_sum = conn.execute("SELECT ROUND(SUM(nih_fy22_25_award_amount), 2) FROM mart_grant_reconciliation").fetchone()[0]
    nih_diff = abs(round((nih_fct_sum or 0.0) - (nih_mart_sum or 0.0), 2))
    check(
        "dollar_tieout_nih_source_to_mart",
        nih_diff < 0.01,
        f"NIH in-cohort fct=${nih_fct_sum:,.2f} vs mart=${nih_mart_sum:,.2f} (diff=${nih_diff:,.2f})",
    )

    # 5. Exact $0.00 source-to-mart tie-out: USASpending obligations -> reconciliation mart
    usa_stg_sum = conn.execute("SELECT ROUND(SUM(usa_award_amount), 2) FROM stg_usaspending_awards").fetchone()[0]
    usa_mart_sum = conn.execute("SELECT ROUND(SUM(usa_award_amount), 2) FROM mart_grant_reconciliation").fetchone()[0]
    usa_diff = abs(round((usa_stg_sum or 0.0) - (usa_mart_sum or 0.0), 2))
    check(
        "dollar_tieout_usaspending_source_to_mart",
        usa_diff < 0.01,
        f"USASpending stg=${usa_stg_sum:,.2f} vs mart=${usa_mart_sum:,.2f} (diff=${usa_diff:,.2f})",
    )

    # 6. NIH reported component bound: award_amount never exceeds direct + indirect + $2;
    #    negative net-to-components gaps (award_amount < direct + indirect - $2) are flagged as observations for review.
    pos_excess = conn.execute(
        "SELECT COUNT(*) FROM stg_nih_projects WHERE direct_plus_indirect_diff IS NOT NULL AND direct_plus_indirect_diff > 2.0"
    ).fetchone()[0]
    neg_gaps = conn.execute(
        "SELECT COUNT(*) FROM stg_nih_projects WHERE direct_plus_indirect_diff IS NOT NULL AND direct_plus_indirect_diff < -2.0"
    ).fetchone()[0]
    check(
        "nih_net_award_never_exceeds_direct_plus_indirect",
        pos_excess == 0,
        f"positive excess (>+$2)={pos_excess}; negative net-to-components gaps (<-$2, requiring review)={neg_gaps}",
    )

    # 7. Mutually exclusive complete classification
    null_status = conn.execute(
        "SELECT COUNT(*) FROM mart_grant_reconciliation WHERE reconciliation_status IS NULL OR outlay_audit_status IS NULL OR award_cohort_period IS NULL"
    ).fetchone()[0]
    check("complete_mutually_exclusive_status", null_status == 0, f"null status rows={null_status}")

    # 8. Zero fake zero outlays: rows with outlay_reported_flag = FALSE must have NULL usa_total_outlays
    bad_null_outlay = conn.execute(
        "SELECT COUNT(*) FROM mart_grant_reconciliation WHERE NOT outlay_reported_flag AND usa_total_outlays IS NOT NULL"
    ).fetchone()[0]
    check("preserve_null_vs_zero_outlays", bad_null_outlay == 0, f"inconsistent null outlay flags={bad_null_outlay}")

    # 9. Pre-FY2022 legacy AND unknown-start awards strictly excluded from DATA Act outlay delinquency flags
    leaked_excluded = conn.execute(
        """
        SELECT COUNT(*) FROM mart_grant_reconciliation
        WHERE award_cohort_period IN ('PRE_FY2022_LEGACY', 'UNKNOWN_START_DATE')
          AND outlay_audit_status IN ('PAST_END_UNLIQUIDATED', 'AGED_ZERO_OUTLAY', 'OVER_OUTLAYED_NEGATIVE_BALANCE')
        """
    ).fetchone()[0]
    check("enforce_fy2022_data_act_outlay_cutoff", leaked_excluded == 0, f"leaked pre-FY22/unknown-start outlay flags={leaked_excluded}")

    # 10. All 6 institutions populated in both NIH RePORTER and USASpending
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
