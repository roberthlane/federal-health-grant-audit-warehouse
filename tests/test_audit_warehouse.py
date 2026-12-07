"""Offline unit, negative-security, edge-case, and integration tests for federal-health-grant-audit-warehouse."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import shutil

import duckdb
import openpyxl
import pytest

from federal_grant_audit.analytics import (
    DEFAULT_ARTIFACTS_DIR,
    compute_eb_department_fa_shrinkage,
    compute_mus_and_risk_triage,
)
from federal_grant_audit.hydrate import (
    DEFAULT_MANIFEST,
    DEFAULT_RAW_DIR,
    ManifestError,
    fetch_nih_institution,
    fetch_usaspending_institution,
    validate_manifest_structure,
    verify_raw_sources,
)
from federal_grant_audit.sources import INSTITUTIONS
from federal_grant_audit.warehouse import build_warehouse, run_warehouse_tests


def _load_valid_manifest() -> dict:
    if not DEFAULT_MANIFEST.exists():
        pytest.skip("Run hydrate --write-manifest first.")
    return json.loads(DEFAULT_MANIFEST.read_text(encoding="utf-8"))


def test_validate_manifest_rejects_malformed_incomplete_and_tampered_metadata() -> None:
    with pytest.raises(ManifestError):
        validate_manifest_structure([])
    with pytest.raises(ManifestError):
        validate_manifest_structure({"schema_version": "2.0.0"})

    base = _load_valid_manifest()
    # Baseline passes
    validate_manifest_structure(base)

    # 1. 11-source manifest must be rejected (missing 1 institution source)
    eleven = copy.deepcopy(base)
    eleven["sources"].pop()
    with pytest.raises(ManifestError, match="missing required cohort sources"):
        validate_manifest_structure(eleven)

    # 2. Invalid HTTP Date header must be rejected
    bad_date = copy.deepcopy(base)
    bad_date["sources"][0]["http_date"] = "not-a-valid-http-date"
    with pytest.raises(ManifestError, match="Malformed HTTP Date|timezone"):
        validate_manifest_structure(bad_date)

    # 3. Missing HTTP Date accepted ONLY when explicitly null + status="missing"
    explicit_missing = copy.deepcopy(base)
    explicit_missing["sources"][0]["http_date"] = None
    explicit_missing["sources"][0]["http_date_status"] = "missing"
    validate_manifest_structure(explicit_missing)

    bad_missing = copy.deepcopy(base)
    bad_missing["sources"][0]["http_date"] = ""
    bad_missing["sources"][0]["http_date_status"] = "observed"
    with pytest.raises(ManifestError, match="valid HTTP-date"):
        validate_manifest_structure(bad_missing)

    # 4. Substituted endpoint must be rejected
    bad_endpoint = copy.deepcopy(base)
    bad_endpoint["sources"][0]["endpoint"] = "https://example.invalid/fake"
    with pytest.raises(ManifestError, match="Endpoint mismatch"):
        validate_manifest_structure(bad_endpoint)

    # 5. All-zero request_payload_sha256 must be rejected
    bad_req_hash = copy.deepcopy(base)
    bad_req_hash["sources"][0]["request_payload_sha256"] = "0" * 64
    with pytest.raises(ManifestError, match="request_payload_sha256 mismatch"):
        validate_manifest_structure(bad_req_hash)

    # 6. Path traversal relative_path must be rejected
    bad_path = copy.deepcopy(base)
    bad_path["sources"][0]["relative_path"] = "../escape.jsonl"
    with pytest.raises(ManifestError, match="Unsafe relative_path"):
        validate_manifest_structure(bad_path)

    # 7. Substituted filename or UEI must be rejected
    bad_uei = copy.deepcopy(base)
    bad_uei["sources"][0]["uei"] = "LPCTM8BS8NF3"
    with pytest.raises(ManifestError, match="UEI mismatch"):
        validate_manifest_structure(bad_uei)


def test_fetchers_reject_malformed_and_incomplete_api_responses() -> None:
    inst = INSTITUTIONS[0]

    # NIH: missing results / non-object / missing meta.total / incomplete page sequence
    with pytest.raises(ManifestError, match="non-object"):
        fetch_nih_institution(inst, post_fn=lambda url, payload: ([], None))

    with pytest.raises(ManifestError, match="missing list 'results'"):
        fetch_nih_institution(inst, post_fn=lambda url, payload: ({"meta": {"total": 0}}, None))

    with pytest.raises(ManifestError, match="missing integer meta.total"):
        fetch_nih_institution(inst, post_fn=lambda url, payload: ({"results": [], "meta": {}}, None))

    with pytest.raises(ManifestError, match="incomplete pagination"):
        fetch_nih_institution(
            inst,
            post_fn=lambda url, payload: ({"results": [], "meta": {"total": 5}}, "Mon, 07 Dec 2026 22:00:00 GMT"),
        )

    # USASpending: missing results / missing page_metadata / empty batch with hasNext=True / wrong page
    with pytest.raises(ManifestError, match="missing list 'results'"):
        fetch_usaspending_institution(
            inst,
            post_fn=lambda url, payload: ({"page_metadata": {"page": 1, "hasNext": False}}, None),
            verify_combined_count=False,
        )

    with pytest.raises(ManifestError, match="incomplete pagination"):
        fetch_usaspending_institution(
            inst,
            post_fn=lambda url, payload: ({"results": [], "page_metadata": {"page": 1, "hasNext": True}}, None),
            verify_combined_count=False,
        )

    with pytest.raises(ManifestError, match="page_metadata.page mismatch"):
        fetch_usaspending_institution(
            inst,
            post_fn=lambda url, payload: (
                {"results": [{"Award ID": "R01TEST", "generated_internal_id": "ASST_1"}], "page_metadata": {"page": 2, "hasNext": False}},
                None,
            ),
            verify_combined_count=False,
        )


def test_verify_detects_tampered_raw_file(tmp_path: Path) -> None:
    if not DEFAULT_MANIFEST.exists():
        pytest.skip("Run hydrate --write-manifest first.")
    raw_copy = tmp_path / "raw"
    shutil.copytree(DEFAULT_RAW_DIR, raw_copy)
    manifest_copy = tmp_path / "source_manifest.json"
    shutil.copy2(DEFAULT_MANIFEST, manifest_copy)

    manifest = verify_raw_sources(raw_dir=raw_copy, manifest_path=manifest_copy)
    assert len(manifest["sources"]) == 12

    first_file = raw_copy / manifest["sources"][0]["relative_path"]
    raw_bytes = bytearray(first_file.read_bytes())
    raw_bytes[0] = ord(" ") if raw_bytes[0] != ord(" ") else ord("{")
    first_file.write_bytes(bytes(raw_bytes))

    with pytest.raises(ManifestError, match="SHA-256 mismatch"):
        verify_raw_sources(raw_dir=raw_copy, manifest_path=manifest_copy)


def test_warehouse_sql_tieouts_quarantine_and_detail_linked_excel(tmp_path: Path) -> None:
    if not DEFAULT_MANIFEST.exists():
        pytest.skip("Run hydrate --write-manifest first.")
    conn, _ = build_warehouse(
        raw_dir=DEFAULT_RAW_DIR,
        manifest_path=DEFAULT_MANIFEST,
        db_path=tmp_path / "test_grant_audit.duckdb",
    )
    try:
        results = run_warehouse_tests(conn)
        assert len(results) == 11
        for r in results:
            assert r.passed, f"SQL test failed: {r.name} ({r.detail})"

        # Verify UMN Duluth out-of-cohort rows were quarantined and never attributed to KABJZBBJ4B54
        q_rows = conn.execute(
            "SELECT fain, row_primary_uei, award_amount FROM quarantine_out_of_cohort_nih ORDER BY appl_id"
        ).fetchall()
        assert len(q_rows) == 3
        assert {r[0] for r in q_rows} == {"R15AA030673", "R15GM128143"}
        assert {r[1] for r in q_rows} == {"LPCTM8BS8NF3"}
        assert round(sum(float(r[2]) for r in q_rows), 2) == 940246.00

        leaked_duluth = conn.execute(
            "SELECT COUNT(*) FROM mart_grant_reconciliation WHERE fain IN ('R15AA030673', 'R15GM128143')"
        ).fetchone()[0]
        assert leaked_duluth == 0
    finally:
        conn.close()

    summary_path = DEFAULT_ARTIFACTS_DIR / "audit_summary.json"
    assert summary_path.exists()
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["warehouse_scale"]["pinned_source_files"] == 12
    assert summary["warehouse_scale"]["sql_tests_passed"] == summary["warehouse_scale"]["sql_tests_total"] == 11
    assert summary["quarantine_summary"]["nih_quarantined_row_count"] == 3
    assert summary["quarantine_summary"]["nih_quarantined_parent_obligations_usd"] == 940246.00
    assert summary["outlay_liquidation"]["unknown_start_date_excluded_awards"] > 0

    # Verify exact source-to-mart dollar conservation across reconciliation buckets
    bucket_nih = round(sum(b["nih_fy22_25_obligations_usd"] for b in summary["reconciliation_totals"]["buckets"]), 2)
    bucket_usa = round(sum(b["usaspending_obligations_usd"] for b in summary["reconciliation_totals"]["buckets"]), 2)
    assert abs(bucket_nih - summary["reconciliation_totals"]["nih_fy22_25_obligations_usd"]) < 0.01
    assert abs(bucket_usa - summary["reconciliation_totals"]["usaspending_obligations_usd"]) < 0.01

    # Verify Excel workpaper: EVERY zero variance in Executive_TieOut_Summary uses a detail-linked cross-sheet formula
    xlsx_path = DEFAULT_ARTIFACTS_DIR / "federal_grant_audit_workpaper.xlsx"
    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    for expected_sheet in (
        "Executive_TieOut_Summary",
        "Institution_Reconciliation",
        "FA_Compliance_Audit",
        "Outlay_Liquidation_Audit",
        "MUS_Audit_Sample",
        "Risk_Triage_Top50",
        "Quarantined_Out_Of_Cohort",
    ):
        assert expected_sheet in wb.sheetnames

    ws_exec = wb["Executive_TieOut_Summary"]
    # Confirm EVERY C2..C9 detail check is a formula (zero hard-coded self-subtractions!)
    for row_idx in range(2, 11):
        formula_val = str(ws_exec[f"C{row_idx}"].value)
        assert formula_val.startswith("="), f"Executive_TieOut_Summary!C{row_idx} must be a live formula, got {formula_val!r}"
        var_formula = str(ws_exec[f"D{row_idx}"].value)
        assert var_formula.startswith("="), f"Executive_TieOut_Summary!D{row_idx} must be a formula"

    # Independently recalculate every detail-linked control total in Python and assert exact $0.00 / 0 tie-out
    ws_inst = wb["Institution_Reconciliation"]
    nih_sum = round(sum(float(ws_inst[f"M{r}"].value) for r in range(2, 8)), 2)
    usa_sum = round(sum(float(ws_inst[f"N{r}"].value) for r in range(2, 8)), 2)
    fain_sum = sum(int(ws_inst[f"D{r}"].value) for r in range(2, 8))
    assert abs(nih_sum - float(ws_exec["B2"].value)) < 0.01
    assert abs(usa_sum - float(ws_exec["B3"].value)) < 0.01
    assert fain_sum == int(ws_exec["B4"].value)

    ws_out = wb["Outlay_Liquidation_Audit"]
    out_data_rows = list(range(2, ws_out.max_row))  # exclude final TOTAL row
    clean_all_sum = sum(int(ws_out[f"B{r}"].value) for r in out_data_rows)
    clean_pos_sum = sum(int(ws_out[f"C{r}"].value) for r in out_data_rows)
    clean_usd_sum = round(sum(float(ws_out[f"E{r}"].value) for r in out_data_rows), 2)
    assert clean_all_sum == int(ws_exec["B5"].value)
    assert clean_pos_sum == int(ws_exec["B6"].value)
    assert abs(clean_usd_sum - float(ws_exec["B7"].value)) < 0.01
    # Verify OUTLAY_NOT_REPORTED_NULL preserves None (blank cell) rather than fake 0.0
    null_outlay_rows = [r for r in out_data_rows if ws_out[f"A{r}"].value == "OUTLAY_NOT_REPORTED_NULL"]
    assert len(null_outlay_rows) == 1
    assert ws_out[f"F{null_outlay_rows[0]}"].value is None
    assert ws_out[f"G{null_outlay_rows[0]}"].value is None

    ws_mus = wb["MUS_Audit_Sample"]
    mus_usd_sum = round(sum(float(ws_mus[f"H{r}"].value) for r in range(2, ws_mus.max_row + 1)), 2)
    assert abs(mus_usd_sum - float(ws_exec["B8"].value)) < 0.01

    ws_q = wb["Quarantined_Out_Of_Cohort"]
    q_usd_sum = round(sum(float(ws_q[f"G{r}"].value) for r in range(2, ws_q.max_row)), 2)
    assert abs(q_usd_sum - float(ws_exec["B9"].value)) < 0.01


def test_empirical_bayes_edge_cases_and_mus_invariants(tmp_path: Path) -> None:
    # 1. Edge cases on synthetic in-memory DuckDB: no eligible departments (<3 rows) & zero within-group variance
    mem = duckdb.connect(":memory:")
    mem.execute(
        """
        CREATE TABLE mart_fa_compliance_audit (
            institution_slug VARCHAR,
            institution_name VARCHAR,
            dept_type VARCHAR,
            fain VARCHAR,
            activity_code VARCHAR,
            effective_fa_direct_pct DOUBLE
        );
        """
    )
    # Cohort with no eligible departments (only 2 rows)
    mem.executemany(
        "INSERT INTO mart_fa_compliance_audit VALUES (?, ?, ?, ?, ?, ?);",
        [
            ("umich", "U-M", "BIOSTATISTICS", "R01A", "R01", 50.0),
            ("umich", "U-M", "BIOSTATISTICS", "R01B", "R01", 50.0),
        ],
    )
    eb_empty = compute_eb_department_fa_shrinkage(mem)
    assert eb_empty["n_r01_award_rows_screened"] == 2
    assert eb_empty["n_r01_award_rows_modeled"] == 0
    assert eb_empty["n_departments_modeled"] == 0

    # Cohort with zero within-group variance across all departments
    mem.executemany(
        "INSERT INTO mart_fa_compliance_audit VALUES (?, ?, ?, ?, ?, ?);",
        [
            ("umich", "U-M", "BIOSTATISTICS", "R01C", "R01", 50.0),
            ("umich", "U-M", "SURGERY", "R01D", "R01", 56.0),
            ("umich", "U-M", "SURGERY", "R01E", "R01", 56.0),
            ("umich", "U-M", "SURGERY", "R01F", "R01", 56.0),
        ],
    )
    eb_zero_var = compute_eb_department_fa_shrinkage(mem)
    assert eb_zero_var["n_departments_modeled"] == 2
    assert all(0.0 < ex["reliability_weight"] < 1.0 for ex in eb_zero_var["largest_shrinkage_examples"])
    mem.close()

    # 2. Full warehouse EB & MUS determinism invariants
    if not DEFAULT_MANIFEST.exists():
        pytest.skip("Run hydrate --write-manifest first.")
    conn, _ = build_warehouse(
        raw_dir=DEFAULT_RAW_DIR,
        manifest_path=DEFAULT_MANIFEST,
        db_path=tmp_path / "test_invariants.duckdb",
    )
    try:
        eb = compute_eb_department_fa_shrinkage(conn)
        assert eb["n_r01_award_rows_screened"] > eb["n_r01_award_rows_modeled"]
        assert eb["n_departments_modeled"] == 175
        assert eb["distinct_grant_sensitivity"]["spearman_eb_vs_project_year_shared_depts"] is not None
        for ex in eb["largest_shrinkage_examples"]:
            assert ex["dept_type"] not in ("NONE", "UNSPECIFIED")
            assert 0.0 < ex["reliability_weight"] < 1.0
            lo = min(ex["raw_mean_fa_pct"], ex["observed_institution_prior_pct"]) - 0.02
            hi = max(ex["raw_mean_fa_pct"], ex["observed_institution_prior_pct"]) + 0.02
            assert lo <= ex["eb_mean_fa_pct"] <= hi

        mus1 = compute_mus_and_risk_triage(conn, sample_size=50, seed=20261206)
        mus2 = compute_mus_and_risk_triage(conn, sample_size=50, seed=20261206)
        assert [r["fain"] for r in mus1["mus_sample"]] == [r["fain"] for r in mus2["mus_sample"]]
        assert mus1["mus_selected_obligations_usd"] == mus2["mus_selected_obligations_usd"]
        assert mus1["mus_monetary_points_evaluated"] == 50
        assert sum(r["mus_point_hits"] for r in mus1["mus_sample"]) == mus1["mus_monetary_points_evaluated"]
    finally:
        conn.close()
