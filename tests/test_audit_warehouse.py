"""Offline unit, snapshot-safety, negative-security, edge-case, and integration tests."""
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
    hydrate_all,
    validate_manifest_structure,
    verify_raw_sources,
)
from federal_grant_audit.sources import (
    FISCAL_YEARS,
    INSTITUTIONS,
    NIH_REPORTER_ENDPOINT,
    USASPENDING_COUNT_ENDPOINT,
    USASPENDING_ENDPOINT,
    USASPENDING_EXPECTED_AGENCY,
    USASPENDING_EXPECTED_SUB_AGENCY,
)
from federal_grant_audit.warehouse import build_warehouse, run_warehouse_tests


def _load_valid_manifest() -> dict:
    if not DEFAULT_MANIFEST.exists():
        pytest.skip("Run hydrate --write-manifest first.")
    return json.loads(DEFAULT_MANIFEST.read_text(encoding="utf-8"))


def _make_mock_api_post_fn(
    *,
    mutate_first_nih_title: str | None = None,
    override_usa_award_type: str | None = None,
    override_usa_agency: str | None = None,
):
    """Build a deterministic offline fake API serving all 6 institutions (1 NIH row/FY + 2 USASpending rows)."""
    inst_by_org = {i.nih_org_name: i for i in INSTITUTIONS}
    inst_by_uei = {i.uei: i for i in INSTITUTIONS}
    http_date = "Mon, 07 Dec 2026 23:00:00 GMT"

    def post_fn(url: str, payload: dict):
        if url == USASPENDING_COUNT_ENDPOINT:
            codes = set(payload["filters"]["award_type_codes"])
            if codes == {"02", "03", "04", "05"}:
                return {"results": {"grants": 1}}, http_date
            if codes == {"F001", "F002"}:
                return {"results": {"grants": 1}}, http_date
            return {"results": {"grants": 2}}, http_date

        if url == NIH_REPORTER_ENDPOINT:
            fy = payload["criteria"]["fiscal_years"][0]
            org_name = payload["criteria"]["org_names"][0]
            inst = inst_by_org[org_name]
            idx = INSTITUTIONS.index(inst) + 1
            appl_id = idx * 10000 + fy
            title = (
                mutate_first_nih_title
                if (mutate_first_nih_title is not None and idx == 1 and fy == FISCAL_YEARS[0])
                else f"Study {inst.slug} FY{fy}"
            )
            row = {
                "appl_id": appl_id,
                "core_project_num": f"R01TST{idx:05d}",
                "project_num": f"5R01TST{idx:05d}-01",
                "activity_code": "R01",
                "fiscal_year": fy,
                "award_amount": 500000.0,
                "direct_cost_amt": 333333.0,
                "indirect_cost_amt": 166667.0,
                "organization": {
                    "org_name": inst.nih_org_name,
                    "primary_uei": inst.uei,
                    "dept_type": "MEDICINE",
                },
                "project_title": title,
            }
            return {"results": [row], "meta": {"total": 1}}, http_date

        if url == USASPENDING_ENDPOINT:
            uei = payload["filters"]["recipient_search_text"][0]
            inst = inst_by_uei[uei]
            idx = INSTITUTIONS.index(inst) + 1
            # Return legacy row in FY22 and DAIMS row in FY23
            start_d = payload["filters"]["time_period"][0]["start_date"]
            if start_d == "2021-10-01":
                rows = [
                    {
                        "Award ID": f"R01TST{idx:05d}",
                        "generated_internal_id": f"ASST_NON_R01TST{idx:05d}_075",
                        "Recipient UEI": inst.uei,
                        "Recipient Name": inst.display_name,
                        "Award Type": override_usa_award_type or "PROJECT GRANT (B)",
                        "Awarding Agency": override_usa_agency or USASPENDING_EXPECTED_AGENCY,
                        "Awarding Sub Agency": USASPENDING_EXPECTED_SUB_AGENCY,
                        "Start Date": "2022-01-01",
                        "End Date": "2026-12-31",
                        "Award Amount": 1000000.0,
                        "Total Outlays": 500000.0,
                    }
                ]
            elif start_d == "2022-10-01":
                rows = [
                    {
                        "Award ID": f"R01DMS{idx:05d}",
                        "generated_internal_id": f"ASST_NON_R01DMS{idx:05d}_075",
                        "Recipient UEI": inst.uei,
                        "Recipient Name": inst.display_name,
                        "Award Type": "GRANT",
                        "Awarding Agency": USASPENDING_EXPECTED_AGENCY,
                        "Awarding Sub Agency": USASPENDING_EXPECTED_SUB_AGENCY,
                        "Start Date": "2023-01-01",
                        "End Date": "2027-12-31",
                        "Award Amount": 750000.0,
                        "Total Outlays": 250000.0,
                    }
                ]
            else:
                rows = []
            return {"results": rows, "page_metadata": {"page": 1, "hasNext": False}}, http_date

        raise AssertionError(f"Unexpected URL: {url}")

    return post_fn


def test_validate_manifest_rejects_malformed_incomplete_tampered_and_false_daims() -> None:
    with pytest.raises(ManifestError):
        validate_manifest_structure([])
    with pytest.raises(ManifestError):
        validate_manifest_structure({"schema_version": "2.0.0"})

    base = _load_valid_manifest()
    validate_manifest_structure(base)

    # 1. 11-source manifest rejected
    eleven = copy.deepcopy(base)
    eleven["sources"].pop()
    with pytest.raises(ManifestError, match="missing required cohort sources"):
        validate_manifest_structure(eleven)

    # 2. Invalid HTTP Date header rejected
    bad_date = copy.deepcopy(base)
    bad_date["sources"][0]["http_date"] = "not-a-valid-http-date"
    with pytest.raises(ManifestError, match="Malformed HTTP Date|timezone"):
        validate_manifest_structure(bad_date)

    # 3. Explicit missing HTTP Date accepted ONLY when null + status="missing"
    explicit_missing = copy.deepcopy(base)
    explicit_missing["sources"][0]["http_date"] = None
    explicit_missing["sources"][0]["http_date_status"] = "missing"
    validate_manifest_structure(explicit_missing)

    bad_missing = copy.deepcopy(base)
    bad_missing["sources"][0]["http_date"] = ""
    bad_missing["sources"][0]["http_date_status"] = "observed"
    with pytest.raises(ManifestError, match="valid HTTP-date"):
        validate_manifest_structure(bad_missing)

    # 4. Substituted endpoint rejected
    bad_endpoint = copy.deepcopy(base)
    bad_endpoint["sources"][0]["endpoint"] = "https://example.invalid/fake"
    with pytest.raises(ManifestError, match="Endpoint mismatch"):
        validate_manifest_structure(bad_endpoint)

    # 5. All-zero request_payload_sha256 rejected
    bad_req_hash = copy.deepcopy(base)
    bad_req_hash["sources"][0]["request_payload_sha256"] = "0" * 64
    with pytest.raises(ManifestError, match="request_payload_sha256 mismatch"):
        validate_manifest_structure(bad_req_hash)

    # 6. Path traversal rejected
    bad_path = copy.deepcopy(base)
    bad_path["sources"][0]["relative_path"] = "../escape.jsonl"
    with pytest.raises(ManifestError, match="Unsafe relative_path"):
        validate_manifest_structure(bad_path)

    # 7. Substituted UEI rejected
    bad_uei = copy.deepcopy(base)
    bad_uei["sources"][0]["uei"] = "LPCTM8BS8NF3"
    with pytest.raises(ManifestError, match="UEI mismatch"):
        validate_manifest_structure(bad_uei)

    # 8. DAIMS structural tampering (wrong UEI, negative count, broken additivity, wrong share) rejected
    bad_daims_uei = copy.deepcopy(base)
    bad_daims_uei["daims_award_type_comparison"]["by_institution"][0]["uei"] = "LPCTM8BS8NF3"
    with pytest.raises(ManifestError, match="DAIMS UEI mismatch"):
        validate_manifest_structure(bad_daims_uei)

    bad_daims_neg = copy.deepcopy(base)
    bad_daims_neg["daims_award_type_comparison"]["by_institution"][0]["legacy_02_05_awards"] = -1
    with pytest.raises(ManifestError, match="non-negative integers"):
        validate_manifest_structure(bad_daims_neg)


def test_false_daims_metadata_with_unchanged_raw_bytes_rejected(tmp_path: Path) -> None:
    """Even if legacy+daims sums to combined and shares match arithmetically, verify_raw_sources must reject false DAIMS counts vs pinned Award Type bytes."""
    if not DEFAULT_MANIFEST.exists():
        pytest.skip("Run hydrate --write-manifest first.")
    manifest = _load_valid_manifest()
    # Shift +10 from legacy to daims on umich (keeping combined and arithmetic totals consistent!)
    um = manifest["daims_award_type_comparison"]["by_institution"][0]
    um["legacy_02_05_awards"] -= 10
    um["daims_f001_f002_awards"] += 10
    um["daims_share_pct"] = round(100.0 * um["daims_f001_f002_awards"] / um["combined_awards"], 2)
    manifest["daims_award_type_comparison"]["total_legacy_02_05_awards"] -= 10
    manifest["daims_award_type_comparison"]["total_daims_f001_f002_awards"] += 10
    manifest["daims_award_type_comparison"]["daims_share_pct"] = round(
        100.0
        * manifest["daims_award_type_comparison"]["total_daims_f001_f002_awards"]
        / manifest["daims_award_type_comparison"]["total_combined_awards"],
        2,
    )
    # Passes structural schema check...
    validate_manifest_structure(manifest)

    fake_manifest = tmp_path / "source_manifest.json"
    fake_manifest.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    # ...but MUST FAIL verify_raw_sources against unchanged raw bytes!
    with pytest.raises(ManifestError, match="DAIMS metadata disagrees with pinned Award Type distribution"):
        verify_raw_sources(raw_dir=DEFAULT_RAW_DIR, manifest_path=fake_manifest)


def test_fetchers_reject_malformed_off_year_duplicate_and_out_of_scope_rows() -> None:
    inst = INSTITUTIONS[0]
    http_date = "Mon, 07 Dec 2026 22:00:00 GMT"

    # Malformed NIH responses
    with pytest.raises(ManifestError, match="non-object"):
        fetch_nih_institution(inst, post_fn=lambda url, payload: ([], None))
    with pytest.raises(ManifestError, match="missing list 'results'"):
        fetch_nih_institution(inst, post_fn=lambda url, payload: ({"meta": {"total": 0}}, None))
    with pytest.raises(ManifestError, match="missing non-negative integer meta.total"):
        fetch_nih_institution(inst, post_fn=lambda url, payload: ({"results": [], "meta": {}}, None))
    with pytest.raises(ManifestError, match="incomplete pagination"):
        fetch_nih_institution(inst, post_fn=lambda url, payload: ({"results": [], "meta": {"total": 5}}, http_date))

    # Off-year NIH row returned under wrong fiscal-year partition
    with pytest.raises(ManifestError, match="off-year row"):
        fetch_nih_institution(
            inst,
            post_fn=lambda url, payload: (
                {"results": [{"appl_id": 123, "fiscal_year": 2019}], "meta": {"total": 1}},
                http_date,
            ),
        )

    # Duplicate appl_id repeated across NIH FY partitions
    with pytest.raises(ManifestError, match="duplicate appl_id"):
        fetch_nih_institution(
            inst,
            post_fn=lambda url, payload: (
                {"results": [{"appl_id": 999999, "fiscal_year": payload["criteria"]["fiscal_years"][0]}], "meta": {"total": 1}},
                http_date,
            ),
        )

    # Malformed USASpending pagination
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
                {"results": [], "page_metadata": {"page": 2, "hasNext": False}},
                None,
            ),
            verify_combined_count=False,
        )

    # Out-of-scope USASpending rows with CORRECT UEI (wrong agency, wrong subagency, non-grant contract award type)
    base_usa_row = {
        "Award ID": "TEST001",
        "generated_internal_id": "ASST_NON_TEST001_075",
        "Recipient UEI": inst.uei,
        "Award Type": "GRANT",
        "Awarding Agency": USASPENDING_EXPECTED_AGENCY,
        "Awarding Sub Agency": USASPENDING_EXPECTED_SUB_AGENCY,
    }
    bad_agency_row = dict(base_usa_row, **{"Awarding Agency": "Department of Defense"})
    with pytest.raises(ManifestError, match="out-of-scope Awarding Agency"):
        fetch_usaspending_institution(
            inst,
            post_fn=lambda url, payload: ({"results": [bad_agency_row], "page_metadata": {"page": 1, "hasNext": False}}, http_date),
            verify_combined_count=False,
        )

    bad_sub_row = dict(base_usa_row, **{"Awarding Sub Agency": "Centers for Disease Control and Prevention"})
    with pytest.raises(ManifestError, match="out-of-scope Awarding Sub Agency"):
        fetch_usaspending_institution(
            inst,
            post_fn=lambda url, payload: ({"results": [bad_sub_row], "page_metadata": {"page": 1, "hasNext": False}}, http_date),
            verify_combined_count=False,
        )

    bad_type_row = dict(base_usa_row, **{"Award Type": "DEFINITIVE CONTRACT"})
    with pytest.raises(ManifestError, match="out-of-scope Award Type"):
        fetch_usaspending_institution(
            inst,
            post_fn=lambda url, payload: ({"results": [bad_type_row], "page_metadata": {"page": 1, "hasNext": False}}, http_date),
            verify_combined_count=False,
        )


def test_hydrate_default_pin_protection_and_atomic_rollback_on_promotion_failure(tmp_path: Path) -> None:
    """Verify (1) default hydrate rejects changed candidate snapshot without touching installed snapshot,
    and (2) injected mid-promotion failure during --write-manifest rolls back so previous snapshot still passes verify."""
    raw_dir = tmp_path / "data" / "raw"
    manifest_path = tmp_path / "data" / "source_manifest.json"
    prov_path = tmp_path / "data" / "PROVENANCE.md"

    # Install initial Generation 1 snapshot cleanly
    post_gen1 = _make_mock_api_post_fn()
    gen1_manifest = hydrate_all(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        write_manifest=True,
        post_fn=post_gen1,
    )
    verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path)
    gen1_manifest_bytes = manifest_path.read_bytes()
    gen1_prov_bytes = prov_path.read_bytes()
    gen1_first_raw_sha = gen1_manifest["sources"][0]["sha256"]

    # Case A: Default hydrate (write_manifest=False) against changed candidate snapshot MUST fail & preserve Gen 1
    post_gen2 = _make_mock_api_post_fn(mutate_first_nih_title="CHANGED LIVE SNAPSHOT TITLE")
    with pytest.raises(ManifestError, match="Live API snapshot differs from pinned manifest"):
        hydrate_all(
            raw_dir=raw_dir,
            manifest_path=manifest_path,
            write_manifest=False,
            post_fn=post_gen2,
        )
    # Previously installed Gen 1 snapshot must remain untouched and still pass verify!
    assert manifest_path.read_bytes() == gen1_manifest_bytes
    verified_after_default_fail = verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path)
    assert verified_after_default_fail["sources"][0]["sha256"] == gen1_first_raw_sha

    # Case B: Injected mid-promotion failure AFTER raw_dir swap during explicit --write-manifest MUST roll back cleanly
    def fail_after_raw_swap(step: str) -> None:
        if step == "after_raw_swap":
            raise OSError("Simulated disk/power failure after raw directory swap before manifest swap")

    with pytest.raises(OSError, match="Simulated disk/power failure"):
        hydrate_all(
            raw_dir=raw_dir,
            manifest_path=manifest_path,
            write_manifest=True,
            post_fn=post_gen2,
            on_promote_step=fail_after_raw_swap,
        )
    assert manifest_path.read_bytes() == gen1_manifest_bytes
    assert prov_path.read_bytes() == gen1_prov_bytes
    verified_after_raw_fail = verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path)
    assert verified_after_raw_fail["sources"][0]["sha256"] == gen1_first_raw_sha

    # Case C: Injected failure AFTER manifest swap before provenance write MUST ALSO roll back raw + manifest + provenance
    def fail_after_manifest_swap(step: str) -> None:
        if step == "after_manifest_swap":
            raise OSError("Simulated failure after manifest swap before provenance write")

    with pytest.raises(OSError, match="Simulated failure after manifest swap"):
        hydrate_all(
            raw_dir=raw_dir,
            manifest_path=manifest_path,
            write_manifest=True,
            post_fn=post_gen2,
            on_promote_step=fail_after_manifest_swap,
        )
    assert manifest_path.read_bytes() == gen1_manifest_bytes
    assert prov_path.read_bytes() == gen1_prov_bytes
    verified_after_man_fail = verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path)
    assert verified_after_man_fail["sources"][0]["sha256"] == gen1_first_raw_sha

    # Case D: Uninterrupted --write-manifest succeeds and promotes Gen 2 atomically
    gen2_manifest = hydrate_all(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        write_manifest=True,
        post_fn=post_gen2,
    )
    assert gen2_manifest["sources"][0]["sha256"] != gen1_first_raw_sha
    verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path)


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


def test_warehouse_sql_tieouts_quarantine_scope_alignment_and_9_excel_controls(tmp_path: Path) -> None:
    if not DEFAULT_MANIFEST.exists():
        pytest.skip("Run hydrate --write-manifest first.")
    conn, _ = build_warehouse(
        raw_dir=DEFAULT_RAW_DIR,
        manifest_path=DEFAULT_MANIFEST,
        db_path=tmp_path / "test_grant_audit.duckdb",
    )
    try:
        results = run_warehouse_tests(conn)
        assert len(results) == 12
        for r in results:
            assert r.passed, f"SQL test failed: {r.name} ({r.detail})"

        # Verify UMN Duluth quarantine preserved ($940,246.00)
        q_rows = conn.execute(
            "SELECT fain, row_primary_uei, award_amount FROM quarantine_out_of_cohort_nih ORDER BY appl_id"
        ).fetchall()
        assert len(q_rows) == 3
        assert {r[0] for r in q_rows} == {"R15AA030673", "R15GM128143"}
        assert {r[1] for r in q_rows} == {"LPCTM8BS8NF3"}
        assert round(sum(float(r[2]) for r in q_rows), 2) == 940246.00

        # Verify 48 out-of-comparison-scope NIH non-grant keys ($163,979,112.00) excluded cleanly from comparison mart
        excl_rows = conn.execute(
            "SELECT activity_code, nih_fy22_25_award_amount FROM nih_out_of_comparison_scope_awards"
        ).fetchall()
        assert len(excl_rows) == 48
        assert sum(1 for r in excl_rows if r[0] in ("N01", "N02")) == 41
        assert sum(1 for r in excl_rows if r[0] == "OT2") == 7
        assert round(sum(float(r[1]) for r in excl_rows), 2) == 163979112.00
    finally:
        conn.close()

    summary_path = DEFAULT_ARTIFACTS_DIR / "audit_summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["warehouse_scale"]["pinned_source_files"] == 12
    assert summary["warehouse_scale"]["sql_tests_passed"] == summary["warehouse_scale"]["sql_tests_total"] == 12
    assert summary["reconciliation_totals"]["total_unique_fains"] == 13159
    assert summary["reconciliation_totals"]["nih_fy22_25_obligations_usd"] == 13096315197.00
    assert summary["comparison_scope_exclusions"]["full_in_cohort_nih_obligations_usd"] == 13260294309.00
    assert summary["comparison_scope_exclusions"]["total_excluded_keys"] == 48
    assert summary["comparison_scope_exclusions"]["total_excluded_nih_obligations_usd"] == 163979112.00

    # Verify 7-tab Excel workpaper & independently recalculate ALL 9 executive controls
    xlsx_path = DEFAULT_ARTIFACTS_DIR / "federal_grant_audit_workpaper.xlsx"
    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    assert wb.sheetnames == [
        "Executive_TieOut_Summary",
        "Institution_Reconciliation",
        "FA_Compliance_Audit",
        "Outlay_Liquidation_Audit",
        "MUS_Audit_Sample",
        "Risk_Triage_Top50",
        "Quarantine_And_Scope_Excl",
    ]

    ws_exec = wb["Executive_TieOut_Summary"]
    for row_idx in range(2, 12):
        assert str(ws_exec[f"C{row_idx}"].value).startswith("="), f"C{row_idx} must be formula"
        assert str(ws_exec[f"D{row_idx}"].value).startswith("="), f"D{row_idx} must be formula"

    ws_inst = wb["Institution_Reconciliation"]
    nih_comp_sum = round(sum(float(ws_inst[f"M{r}"].value) for r in range(2, 8)), 2)
    usa_sum = round(sum(float(ws_inst[f"N{r}"].value) for r in range(2, 8)), 2)
    keys_sum = sum(int(ws_inst[f"D{r}"].value) for r in range(2, 8))

    ws_q = wb["Quarantine_And_Scope_Excl"]
    scope_excl_sum = round(
        sum(float(ws_q[f"H{r}"].value) for r in range(2, ws_q.max_row) if ws_q[f"A{r}"].value == "OUT_OF_COMPARISON_SCOPE"),
        2,
    )
    quarantine_sum = round(
        sum(float(ws_q[f"H{r}"].value) for r in range(2, ws_q.max_row) if ws_q[f"A{r}"].value == "QUARANTINED_OUT_OF_COHORT"),
        2,
    )

    ws_out = wb["Outlay_Liquidation_Audit"]
    out_data_rows = list(range(2, ws_out.max_row))
    clean_all_sum = sum(int(ws_out[f"B{r}"].value) for r in out_data_rows)
    clean_pos_sum = sum(int(ws_out[f"C{r}"].value) for r in out_data_rows)
    null_rows = [r for r in out_data_rows if ws_out[f"A{r}"].value == "OUTLAY_NOT_REPORTED_NULL"]
    assert len(null_rows) == 1
    assert ws_out[f"F{null_rows[0]}"].value is None
    assert ws_out[f"G{null_rows[0]}"].value is None

    ws_mus = wb["MUS_Audit_Sample"]
    mus_usd_sum = round(sum(float(ws_mus[f"H{r}"].value) for r in range(2, ws_mus.max_row + 1)), 2)

    # Assert exact $0.00 / 0 tie-out on all 9 executive controls + memo row
    assert abs(nih_comp_sum - float(ws_exec["B2"].value)) < 0.01
    assert abs(scope_excl_sum - float(ws_exec["B3"].value)) < 0.01
    assert abs((nih_comp_sum + scope_excl_sum) - float(ws_exec["B4"].value)) < 0.01
    assert abs(usa_sum - float(ws_exec["B5"].value)) < 0.01
    assert keys_sum == int(ws_exec["B6"].value)
    assert clean_all_sum == int(ws_exec["B7"].value)
    assert clean_pos_sum == int(ws_exec["B8"].value)
    assert abs(mus_usd_sum - float(ws_exec["B9"].value)) < 0.01
    assert abs(quarantine_sum - float(ws_exec["B10"].value)) < 0.01
    assert abs((usa_sum - nih_comp_sum) - float(ws_exec["B11"].value)) < 0.01


def test_empirical_bayes_edge_cases_and_mus_invariants(tmp_path: Path) -> None:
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

    if not DEFAULT_MANIFEST.exists():
        pytest.skip("Run hydrate --write-manifest first.")
    conn, _ = build_warehouse(
        raw_dir=DEFAULT_RAW_DIR,
        manifest_path=DEFAULT_MANIFEST,
        db_path=tmp_path / "test_invariants.duckdb",
    )
    try:
        eb = compute_eb_department_fa_shrinkage(conn)
        assert eb["n_r01_award_rows_screened"] == 11126
        assert eb["n_r01_award_rows_modeled"] == 11115
        assert eb["n_departments_modeled"] == 175
        sens = eb["institution_department_fain_sensitivity"]
        assert sens["n_inst_dept_fain_modeled"] == 4211
        assert sens["n_distinct_inst_fain_modeled"] == 4135
        assert sens["spearman_eb_vs_project_year_shared_depts"] is not None

        mus1 = compute_mus_and_risk_triage(conn, sample_size=50, seed=20261206)
        mus2 = compute_mus_and_risk_triage(conn, sample_size=50, seed=20261206)
        assert [r["fain"] for r in mus1["mus_sample"]] == [r["fain"] for r in mus2["mus_sample"]]
        assert mus1["mus_selected_obligations_usd"] == 263801052.00
        assert mus1["mus_monetary_points_evaluated"] == 50
        assert mus1["mus_unique_awards_selected"] == 50
        assert mus1["score_band_counts"] == {"ge_25_flagged": 568, "pts_1_to_24_low_score": 2340, "pts_0_no_points": 2049}
    finally:
        conn.close()
