"""Offline unit and integration tests for federal-health-grant-audit-warehouse."""
from __future__ import annotations

import json
from pathlib import Path
import shutil

import openpyxl
import pytest

from federal_grant_audit.analytics import DEFAULT_ARTIFACTS_DIR
from federal_grant_audit.hydrate import (
    DEFAULT_MANIFEST,
    DEFAULT_RAW_DIR,
    ManifestError,
    validate_manifest_structure,
    verify_raw_sources,
)
from federal_grant_audit.warehouse import build_warehouse, run_warehouse_tests


def test_validate_manifest_rejects_malformed_and_path_traversal() -> None:
    with pytest.raises(ManifestError):
        validate_manifest_structure([])
    with pytest.raises(ManifestError):
        validate_manifest_structure({"schema_version": "1.0.0"})
    bad = {
        "schema_version": "1.0.0",
        "license_notice": "public domain",
        "sources": [
            {
                "source_id": "bad",
                "system": "NIH",
                "institution_slug": "umich",
                "uei": "GNJ7BBP73WE9",
                "endpoint": "https://example.gov",
                "request_payload_sha256": "0" * 64,
                "relative_path": "../escape.jsonl",
                "sha256": "a" * 64,
                "byte_size": 10,
                "row_count": 1,
                "retrieved_utc": "2026-12-06T00:00:00Z",
                "http_date": "",
            }
        ],
    }
    with pytest.raises(ManifestError, match="Unsafe relative_path"):
        validate_manifest_structure(bad)


def test_verify_detects_tampered_raw_file(tmp_path: Path) -> None:
    if not DEFAULT_MANIFEST.exists():
        pytest.skip("Run hydrate --write-manifest first.")
    raw_copy = tmp_path / "raw"
    shutil.copytree(DEFAULT_RAW_DIR, raw_copy)
    manifest_copy = tmp_path / "source_manifest.json"
    shutil.copy2(DEFAULT_MANIFEST, manifest_copy)

    # Unmodified copy verifies cleanly
    manifest = verify_raw_sources(raw_dir=raw_copy, manifest_path=manifest_copy)
    assert len(manifest["sources"]) == 12

    # Tamper one byte in first raw file
    first_file = raw_copy / manifest["sources"][0]["relative_path"]
    raw_bytes = bytearray(first_file.read_bytes())
    raw_bytes[0] = ord(" ") if raw_bytes[0] != ord(" ") else ord("{")
    first_file.write_bytes(bytes(raw_bytes))

    with pytest.raises(ManifestError, match="SHA-256 mismatch"):
        verify_raw_sources(raw_dir=raw_copy, manifest_path=manifest_copy)


def test_warehouse_sql_tieouts_and_committed_artifacts(tmp_path: Path) -> None:
    if not DEFAULT_MANIFEST.exists():
        pytest.skip("Run hydrate --write-manifest first.")
    conn, manifest = build_warehouse(
        raw_dir=DEFAULT_RAW_DIR,
        manifest_path=DEFAULT_MANIFEST,
        db_path=tmp_path / "test_grant_audit.duckdb",
    )
    try:
        results = run_warehouse_tests(conn)
        assert len(results) == 9
        for r in results:
            assert r.passed, f"SQL test failed: {r.name} ({r.detail})"
    finally:
        conn.close()

    summary_path = DEFAULT_ARTIFACTS_DIR / "audit_summary.json"
    assert summary_path.exists(), "audit_summary.json must be built"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["warehouse_scale"]["pinned_source_files"] == 12
    assert summary["warehouse_scale"]["sql_tests_passed"] == summary["warehouse_scale"]["sql_tests_total"]
    assert len(summary["institution_reconciliation"]) == 6
    # Verify exact dollar conservation across reconciliation buckets
    bucket_nih = round(sum(b["nih_fy22_25_obligations_usd"] for b in summary["reconciliation_totals"]["buckets"]), 2)
    bucket_usa = round(sum(b["usaspending_obligations_usd"] for b in summary["reconciliation_totals"]["buckets"]), 2)
    assert abs(bucket_nih - summary["reconciliation_totals"]["nih_fy22_25_obligations_usd"]) < 0.02
    assert abs(bucket_usa - summary["reconciliation_totals"]["usaspending_obligations_usd"]) < 0.02

    # Verify Excel workpaper structure and live formulas
    xlsx_path = DEFAULT_ARTIFACTS_DIR / "federal_grant_audit_workpaper.xlsx"
    assert xlsx_path.exists()
    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    assert "Executive_TieOut_Summary" in wb.sheetnames
    assert "Institution_Reconciliation" in wb.sheetnames
    assert "MUS_Audit_Sample" in wb.sheetnames
    ws_exec = wb["Executive_TieOut_Summary"]
    assert str(ws_exec["C2"].value).startswith("=Institution_Reconciliation!L")
    assert str(ws_exec["C3"].value).startswith("=Institution_Reconciliation!M")
    assert str(ws_exec["D2"].value) == "=ROUND(B2-C2,2)"
    assert str(ws_exec["D3"].value) == "=ROUND(B3-C3,2)"
    # Independently verify Institution_Reconciliation rows sum to DuckDB control totals ($0.00 variance)
    ws_inst = wb["Institution_Reconciliation"]
    nih_sum = round(sum(float(ws_inst[f"L{r}"].value) for r in range(2, 8)), 2)
    usa_sum = round(sum(float(ws_inst[f"M{r}"].value) for r in range(2, 8)), 2)
    assert abs(nih_sum - float(ws_exec["B2"].value)) < 0.01
    assert abs(usa_sum - float(ws_exec["B3"].value)) < 0.01


def test_empirical_bayes_and_mus_invariants(tmp_path: Path) -> None:
    if not DEFAULT_MANIFEST.exists():
        pytest.skip("Run hydrate --write-manifest first.")
    from federal_grant_audit.analytics import (
        compute_eb_department_fa_shrinkage,
        compute_mus_and_risk_triage,
    )

    conn, _ = build_warehouse(
        raw_dir=DEFAULT_RAW_DIR,
        manifest_path=DEFAULT_MANIFEST,
        db_path=tmp_path / "test_invariants.duckdb",
    )
    try:
        eb = compute_eb_department_fa_shrinkage(conn)
        assert eb["n_departments_modeled"] >= 150
        for ex in eb["largest_shrinkage_examples"]:
            assert ex["dept_type"] not in ("NONE", "UNSPECIFIED")
            assert 0.0 < ex["reliability_weight"] < 1.0
            lo = min(ex["raw_mean_fa_pct"], ex["institution_prior_pct"]) - 0.02
            hi = max(ex["raw_mean_fa_pct"], ex["institution_prior_pct"]) + 0.02
            assert lo <= ex["eb_mean_fa_pct"] <= hi

        mus1 = compute_mus_and_risk_triage(conn, sample_size=50, seed=20261206)
        mus2 = compute_mus_and_risk_triage(conn, sample_size=50, seed=20261206)
        assert [r["fain"] for r in mus1["mus_sample"]] == [r["fain"] for r in mus2["mus_sample"]]
        assert mus1["mus_selected_obligations_usd"] == mus2["mus_selected_obligations_usd"]
        assert mus1["mus_unique_awards_selected"] > 0
    finally:
        conn.close()
