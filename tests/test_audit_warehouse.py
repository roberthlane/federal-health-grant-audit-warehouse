"""Offline unit, atomic-snapshot/crash-safety, agency-scope, validation, edge-case, and integration tests."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading

import duckdb
import openpyxl
import pytest

from federal_grant_audit.analytics import (
    DEFAULT_ARTIFACTS_DIR,
    compute_eb_department_fa_shrinkage,
    compute_mus_and_risk_triage,
)
import federal_grant_audit.hydrate as hydrate_mod
from federal_grant_audit.hydrate import (
    CURRENT_LINK_NAME,
    DEFAULT_MANIFEST,
    DEFAULT_RAW_DIR,
    ManifestError,
    SNAPSHOTS_DIR_NAME,
    fetch_nih_institution,
    fetch_usaspending_institution,
    hydrate_all,
    resolve_active_snapshot,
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
from federal_grant_audit.warehouse import (
    build_warehouse,
    classify_reporter_project_year_agency,
    run_warehouse_tests,
)

SRC_ROOT = Path(__file__).resolve().parents[1] / "src"


def _load_valid_manifest() -> dict:
    if not DEFAULT_MANIFEST.exists():
        pytest.skip("Run hydrate --write-manifest first.")
    return json.loads(DEFAULT_MANIFEST.read_text(encoding="utf-8"))


def _run_fresh_verify_subprocess(raw_dir: Path, manifest_path: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_ROOT)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "federal_grant_audit.hydrate",
            "verify",
            "--raw-dir",
            str(raw_dir),
            "--manifest",
            str(manifest_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _make_mock_api_post_fn(
    *,
    mutate_first_nih_title: str | None = None,
    override_first_nih_amount: float | None = None,
    override_usa_award_type: str | None = None,
    override_usa_agency: str | None = None,
    extra_nih_rows_by_slug: dict[str, list[dict]] | None = None,
):
    """Build a deterministic offline fake API serving all 6 institutions (NIH + USASpending)."""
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
            amt = (
                override_first_nih_amount
                if (override_first_nih_amount is not None and idx == 1 and fy == FISCAL_YEARS[0])
                else 500000.0
            )
            rows = [
                {
                    "appl_id": appl_id,
                    "core_project_num": f"R01TST{idx:05d}",
                    "project_num": f"5R01TST{idx:05d}-01",
                    "activity_code": "R01",
                    "fiscal_year": fy,
                    "award_amount": amt,
                    "direct_cost_amt": round(amt * 0.666666, 2),
                    "indirect_cost_amt": round(amt - round(amt * 0.666666, 2), 2),
                    "organization": {
                        "org_name": inst.nih_org_name,
                        "primary_uei": inst.uei,
                        "dept_type": "MEDICINE",
                    },
                    "agency_ic_admin": {
                        "code": "HL",
                        "abbreviation": "NHLBI",
                        "name": "National Heart Lung and Blood Institute",
                    },
                    "agency_ic_fundings": [
                        {
                            "code": "HL",
                            "abbreviation": "NHLBI",
                            "name": "National Heart Lung and Blood Institute",
                            "fy": fy,
                            "total_cost": amt,
                        }
                    ],
                    "project_title": title,
                }
            ]
            if extra_nih_rows_by_slug and inst.slug in extra_nih_rows_by_slug:
                for extra in extra_nih_rows_by_slug[inst.slug]:
                    if extra.get("fiscal_year") == fy:
                        rows.append(extra)
            return {"results": rows, "meta": {"total": len(rows)}}, http_date

        if url == USASPENDING_ENDPOINT:
            uei = payload["filters"]["recipient_search_text"][0]
            inst = inst_by_uei[uei]
            idx = INSTITUTIONS.index(inst) + 1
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


def test_validate_manifest_rejects_malformed_incomplete_tampered_false_and_nonfinite_daims() -> None:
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

    # 8. DAIMS structural tampering (wrong UEI, negative count, non-finite NaN/Inf at institution & aggregate levels)
    bad_daims_uei = copy.deepcopy(base)
    bad_daims_uei["daims_award_type_comparison"]["by_institution"][0]["uei"] = "LPCTM8BS8NF3"
    with pytest.raises(ManifestError, match="DAIMS UEI mismatch"):
        validate_manifest_structure(bad_daims_uei)

    bad_daims_neg = copy.deepcopy(base)
    bad_daims_neg["daims_award_type_comparison"]["by_institution"][0]["legacy_02_05_awards"] = -1
    with pytest.raises(ManifestError, match="non-negative integers"):
        validate_manifest_structure(bad_daims_neg)

    for bad_val in (float("nan"), float("inf"), float("-inf")):
        bad_inst_nan = copy.deepcopy(base)
        bad_inst_nan["daims_award_type_comparison"]["by_institution"][0]["daims_share_pct"] = bad_val
        with pytest.raises(ManifestError, match="non-finite|mismatch"):
            validate_manifest_structure(bad_inst_nan)

        bad_agg_nan = copy.deepcopy(base)
        bad_agg_nan["daims_award_type_comparison"]["daims_share_pct"] = bad_val
        with pytest.raises(ManifestError, match="non-finite|mismatch"):
            validate_manifest_structure(bad_agg_nan)


def test_false_daims_metadata_and_json_nan_rejected_with_unchanged_raw_bytes(tmp_path: Path) -> None:
    """Verify false DAIMS counts AND literal JSON NaN constants are rejected even against unchanged raw bytes."""
    if not DEFAULT_MANIFEST.exists():
        pytest.skip("Run hydrate --write-manifest first.")
    manifest = _load_valid_manifest()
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
    validate_manifest_structure(manifest)

    fake_manifest = tmp_path / "source_manifest.json"
    fake_manifest.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    with pytest.raises(ManifestError, match="DAIMS metadata disagrees with pinned Award Type distribution"):
        verify_raw_sources(raw_dir=DEFAULT_RAW_DIR, manifest_path=fake_manifest)

    # JSON literal NaN in manifest file must fail strict JSON parsing immediately
    nan_manifest = tmp_path / "nan_manifest.json"
    base = _load_valid_manifest()
    base["daims_award_type_comparison"]["daims_share_pct"] = float("nan")
    nan_manifest.write_text(json.dumps(base, allow_nan=True), encoding="utf-8")
    with pytest.raises(ManifestError, match="Non-finite JSON"):
        verify_raw_sources(raw_dir=DEFAULT_RAW_DIR, manifest_path=nan_manifest)


def test_fetchers_reject_malformed_fractional_off_year_duplicate_out_of_scope_and_conflicting_repeats() -> None:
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

    # Fractional NIH appl_id=123.9 and fiscal_year=2022.9 rejected BEFORE integer coercion
    with pytest.raises(ManifestError, match="non-integer float appl_id"):
        fetch_nih_institution(
            inst,
            post_fn=lambda url, payload: (
                {"results": [{"appl_id": 123.9, "fiscal_year": 2022}], "meta": {"total": 1}},
                http_date,
            ),
        )
    with pytest.raises(ManifestError, match="non-integer float fiscal_year"):
        fetch_nih_institution(
            inst,
            post_fn=lambda url, payload: (
                {"results": [{"appl_id": 123, "fiscal_year": 2022.9}], "meta": {"total": 1}},
                http_date,
            ),
        )
    with pytest.raises(ManifestError, match="non-integer appl_id"):
        fetch_nih_institution(
            inst,
            post_fn=lambda url, payload: (
                {"results": [{"appl_id": "123.9", "fiscal_year": 2022}], "meta": {"total": 1}},
                http_date,
            ),
        )
    with pytest.raises(ManifestError, match="non-integer fiscal_year"):
        fetch_nih_institution(
            inst,
            post_fn=lambda url, payload: (
                {"results": [{"appl_id": 123, "fiscal_year": "2022.9"}], "meta": {"total": 1}},
                http_date,
            ),
        )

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

    # Out-of-scope USASpending rows with CORRECT UEI
    base_usa_row = {
        "Award ID": "R01DUP00001",
        "generated_internal_id": "ASST_NON_R01DUP00001_075",
        "Recipient Name": inst.display_name,
        "Recipient UEI": inst.uei,
        "Award Type": "GRANT",
        "Start Date": "2022-01-01",
        "End Date": "2026-12-31",
        "Award Amount": 1000000.0,
        "Total Outlays": 400000.0,
        "Awarding Agency": USASPENDING_EXPECTED_AGENCY,
        "Awarding Sub Agency": USASPENDING_EXPECTED_SUB_AGENCY,
        "Assistance Listing": ["93.837"],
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

    # USASpending identical repeat across FY22 and FY23 -> deduplicates cleanly to 1 row
    def identical_repeat_post(url: str, payload: dict):
        start_d = payload["filters"]["time_period"][0]["start_date"]
        rows = [dict(base_usa_row)] if start_d in ("2021-10-01", "2022-10-01") else []
        return {"results": rows, "page_metadata": {"page": 1, "hasNext": False}}, http_date

    dedup_rows, _, _ = fetch_usaspending_institution(inst, post_fn=identical_repeat_post, verify_combined_count=False)
    assert len(dedup_rows) == 1
    assert dedup_rows[0]["Award Amount"] == 1000000.0

    # USASpending conflicting repeat across FY22 ($1,000,000) and FY23 ($123,456,789) -> MUST fail closed!
    def conflicting_repeat_post(url: str, payload: dict):
        start_d = payload["filters"]["time_period"][0]["start_date"]
        if start_d == "2021-10-01":
            rows = [dict(base_usa_row, **{"Award Amount": 1000000.0})]
        elif start_d == "2022-10-01":
            rows = [dict(base_usa_row, **{"Award Amount": 123456789.0})]
        else:
            rows = []
        return {"results": rows, "page_metadata": {"page": 1, "hasNext": False}}, http_date

    with pytest.raises(ManifestError, match="Conflicting USASpending repeat observation.*Award Amount"):
        fetch_usaspending_institution(inst, post_fn=conflicting_repeat_post, verify_combined_count=False)


def test_atomic_activation_boundary_failure_sigkill_concurrent_reader_and_repin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the REAL activation boundary:
    1. Failure on the actual os.replace activation switch (from a pre-existing legacy directory layout AND active snapshot).
    2. Abrupt uncatchable SIGKILL subprocess termination right before activation.
    3. Concurrent reader (verify_raw_sources + build_warehouse) overlapping live Gen 1 -> Gen 2 promotion.
    4. Successful re-pin + default-mode changed-candidate rejection + previous generation retention.
    Verify from a FRESH subprocess after every failed, killed, or completed promotion.
    """
    data_dir = tmp_path / "data"
    raw_dir = data_dir / "raw"
    manifest_path = data_dir / "source_manifest.json"
    prov_path = data_dir / "PROVENANCE.md"
    snapshots_dir = data_dir / SNAPSHOTS_DIR_NAME
    current_link = snapshots_dir / CURRENT_LINK_NAME

    # Seed Gen 1 first as a REAL legacy directory layout (no snapshots/ dir yet) to test the exact historical bug path!
    stage_seed_dir = tmp_path / "seed_bootstrap"
    hydrate_all(
        raw_dir=stage_seed_dir / "raw",
        manifest_path=stage_seed_dir / "source_manifest.json",
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(override_first_nih_amount=500000.0),
    )
    seed_snap = resolve_active_snapshot(stage_seed_dir / "raw", stage_seed_dir / "source_manifest.json")
    shutil.copytree(seed_snap.raw_dir, raw_dir)
    shutil.copy2(seed_snap.manifest_path, manifest_path)
    shutil.copy2(seed_snap.provenance_path, prov_path)
    assert not snapshots_dir.exists()

    gen1_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    gen1_first_sha = gen1_manifest["sources"][0]["sha256"]
    assert _run_fresh_verify_subprocess(raw_dir, manifest_path).returncode == 0

    # 1. Default hydrate with changed candidate MUST fail & leave legacy Gen 1 untouched
    post_gen2 = _make_mock_api_post_fn(
        mutate_first_nih_title="CHANGED GEN 2 TITLE",
        override_first_nih_amount=777000.0,
    )
    with pytest.raises(ManifestError, match="Live API snapshot differs from pinned manifest"):
        hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=False, post_fn=post_gen2)
    assert _run_fresh_verify_subprocess(raw_dir, manifest_path).returncode == 0
    assert verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path)["sources"][0]["sha256"] == gen1_first_sha

    # 2. REAL os.replace failure right at the snapshots/current activation boundary!
    real_replace = os.replace
    replace_calls = {"current_attempts": 0}

    def failing_activation_replace(src, dst):
        if Path(os.path.abspath(str(dst))) == Path(os.path.abspath(str(current_link))):
            replace_calls["current_attempts"] += 1
            # Let initial legacy seed pointer succeed (call 1), then fail the Gen 2 activation switch (call 2)!
            if replace_calls["current_attempts"] == 2:
                raise OSError("Simulated kernel EIO on atomic current symlink switch")
        return real_replace(src, dst)

    monkeypatch.setattr(hydrate_mod.os, "replace", failing_activation_replace)
    with pytest.raises(OSError, match="Simulated kernel EIO"):
        hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=True, post_fn=post_gen2)
    monkeypatch.undo()

    # Fresh subprocess MUST still verify Gen 1 cleanly!
    res_after_eio = _run_fresh_verify_subprocess(raw_dir, manifest_path)
    assert res_after_eio.returncode == 0, res_after_eio.stderr
    assert verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path)["sources"][0]["sha256"] == gen1_first_sha
    gen1_active_id = resolve_active_snapshot(raw_dir, manifest_path).generation_id
    assert gen1_active_id is not None

    # 3. Abrupt uncatchable SIGKILL subprocess termination right before activation switch
    killer_script = tmp_path / "run_sigkill_hydrate.py"
    killer_script.write_text(
        f"""
import os, signal
from pathlib import Path
from federal_grant_audit.hydrate import hydrate_all
from federal_grant_audit.sources import FISCAL_YEARS, INSTITUTIONS, NIH_REPORTER_ENDPOINT, USASPENDING_COUNT_ENDPOINT, USASPENDING_ENDPOINT, USASPENDING_EXPECTED_AGENCY, USASPENDING_EXPECTED_SUB_AGENCY

inst_by_org = {{i.nih_org_name: i for i in INSTITUTIONS}}
inst_by_uei = {{i.uei: i for i in INSTITUTIONS}}
http_date = "Mon, 07 Dec 2026 23:00:00 GMT"

def post_fn(url, payload):
    if url == USASPENDING_COUNT_ENDPOINT:
        codes = set(payload["filters"]["award_type_codes"])
        return {{"results": {{"grants": 1 if codes != {{"02","03","04","05","F001","F002"}} else 2}}}}, http_date
    if url == NIH_REPORTER_ENDPOINT:
        fy = payload["criteria"]["fiscal_years"][0]
        inst = inst_by_org[payload["criteria"]["org_names"][0]]
        idx = INSTITUTIONS.index(inst) + 1
        return {{"results": [{{
            "appl_id": idx * 10000 + fy, "core_project_num": f"R01TST{{idx:05d}}",
            "project_num": f"5R01TST{{idx:05d}}-01", "activity_code": "R01", "fiscal_year": fy,
            "award_amount": 888000.0, "direct_cost_amt": 592000.0, "indirect_cost_amt": 296000.0,
            "organization": {{"org_name": inst.nih_org_name, "primary_uei": inst.uei, "dept_type": "MEDICINE"}},
            "agency_ic_admin": {{"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI"}},
            "agency_ic_fundings": [{{"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI", "fy": fy, "total_cost": 888000.0}}],
            "project_title": "KILLED BEFORE ACTIVATION",
        }}], "meta": {{"total": 1}}}}, http_date
    if url == USASPENDING_ENDPOINT:
        inst = inst_by_uei[payload["filters"]["recipient_search_text"][0]]
        idx = INSTITUTIONS.index(inst) + 1
        start_d = payload["filters"]["time_period"][0]["start_date"]
        rows = []
        if start_d == "2021-10-01":
            rows = [{{"Award ID": f"R01TST{{idx:05d}}", "generated_internal_id": f"ASST_NON_R01TST{{idx:05d}}_075", "Recipient UEI": inst.uei, "Recipient Name": inst.display_name, "Award Type": "PROJECT GRANT (B)", "Awarding Agency": USASPENDING_EXPECTED_AGENCY, "Awarding Sub Agency": USASPENDING_EXPECTED_SUB_AGENCY, "Start Date": "2022-01-01", "End Date": "2026-12-31", "Award Amount": 1000000.0, "Total Outlays": 500000.0}}]
        elif start_d == "2022-10-01":
            rows = [{{"Award ID": f"R01DMS{{idx:05d}}", "generated_internal_id": f"ASST_NON_R01DMS{{idx:05d}}_075", "Recipient UEI": inst.uei, "Recipient Name": inst.display_name, "Award Type": "GRANT", "Awarding Agency": USASPENDING_EXPECTED_AGENCY, "Awarding Sub Agency": USASPENDING_EXPECTED_SUB_AGENCY, "Start Date": "2023-01-01", "End Date": "2027-12-31", "Award Amount": 750000.0, "Total Outlays": 250000.0}}]
        return {{"results": rows, "page_metadata": {{"page": 1, "hasNext": False}}}}, http_date
    raise AssertionError(url)

def die_at_boundary(step):
    if step == "before_activation_switch":
        os.kill(os.getpid(), signal.SIGKILL)

hydrate_all(raw_dir=Path({str(raw_dir)!r}), manifest_path=Path({str(manifest_path)!r}), write_manifest=True, post_fn=post_fn, on_promote_step=die_at_boundary)
""",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_ROOT)
    killed = subprocess.run([sys.executable, str(killer_script)], env=env, capture_output=True, text=True)
    assert killed.returncode == -signal.SIGKILL

    # Fresh subprocess after SIGKILL MUST still verify Gen 1 intact!
    res_after_kill = _run_fresh_verify_subprocess(raw_dir, manifest_path)
    assert res_after_kill.returncode == 0, res_after_kill.stderr
    assert resolve_active_snapshot(raw_dir, manifest_path).generation_id == gen1_active_id
    assert verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path)["sources"][0]["sha256"] == gen1_first_sha

    # 4. Concurrent readers (verify_raw_sources AND build_warehouse) overlapping live Gen 1 -> Gen 2 promotion!
    reader_resolved = threading.Event()
    promotion_done = threading.Event()
    reader_outcome: dict[str, object] = {}

    def overlapping_reader() -> None:
        try:
            def pause_after_resolve(snap):
                reader_outcome["resolved_gen"] = snap.generation_id
                reader_resolved.set()
                assert promotion_done.wait(timeout=15.0), "Timed out waiting for concurrent promotion"

            conn, manifest_seen = build_warehouse(
                raw_dir=raw_dir,
                manifest_path=manifest_path,
                db_path=tmp_path / "overlap_reader.duckdb",
                on_resolved_snapshot=pause_after_resolve,
            )
            try:
                nih_total = conn.execute(
                    "SELECT ROUND(SUM(nih_fy22_25_award_amount), 2) FROM mart_grant_reconciliation"
                ).fetchone()[0]
                reader_outcome["sha"] = manifest_seen["sources"][0]["sha256"]
                reader_outcome["nih_total"] = nih_total
            finally:
                conn.close()
        except BaseException as exc:  # pragma: no cover
            reader_outcome["error"] = exc

    t = threading.Thread(target=overlapping_reader)
    t.start()
    assert reader_resolved.wait(timeout=10.0)

    # While reader is paused mid-invocation on Gen 1, promote Gen 2 atomically!
    gen2_manifest = hydrate_all(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        write_manifest=True,
        post_fn=post_gen2,
    )
    gen2_first_sha = gen2_manifest["sources"][0]["sha256"]
    assert gen2_first_sha != gen1_first_sha
    promotion_done.set()
    t.join(timeout=15.0)
    assert not t.is_alive()

    # Overlapping reader MUST have completed with 100% consistent Gen 1 (6 insts * 4 FYs * $500k = $12,000,000)
    assert "error" not in reader_outcome, f"Overlapping reader failed: {reader_outcome.get('error')}"
    assert reader_outcome["resolved_gen"] == gen1_active_id
    assert reader_outcome["sha"] == gen1_first_sha
    assert reader_outcome["nih_total"] == 12000000.0

    # Fresh subprocess after promotion MUST see Gen 2, AND previous Gen 1 directory MUST be retained!
    res_gen2 = _run_fresh_verify_subprocess(raw_dir, manifest_path)
    assert res_gen2.returncode == 0, res_gen2.stderr
    gen2_active_id = resolve_active_snapshot(raw_dir, manifest_path).generation_id
    assert gen2_active_id != gen1_active_id
    assert (snapshots_dir / gen1_active_id).is_dir()
    assert (snapshots_dir / gen2_active_id).is_dir()
    assert verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path)["sources"][0]["sha256"] == gen2_first_sha
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["sources"][0]["sha256"] == gen2_first_sha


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


def test_reporter_agency_scope_classification_and_synthetic_warehouse_conservation(tmp_path: Path) -> None:
    """Test project-year agency classification for valid NIH, known non-NIH (U01FD005978/FDA), mixed, and missing/unknown evidence."""
    # 1. Pure unit assertions on administering vs funding fields
    valid_nih = classify_reporter_project_year_agency("HL", ["HL", "OD"])
    assert valid_nih.admin_agency_group == "NIH"
    assert valid_nih.funding_agency_groups == "NIH"
    assert valid_nih.agency_scope == "NIH_ADMIN_AND_FUNDED"

    fda_u01 = classify_reporter_project_year_agency("FD", ["FD", "RL"])
    assert fda_u01.admin_agency_group == "FDA"
    assert fda_u01.funding_agency_groups == "FDA"
    assert fda_u01.agency_scope == "NON_NIH_AGENCY"

    mixed_nih_admin_non_fund = classify_reporter_project_year_agency("CA", ["CA", "FD"])
    assert mixed_nih_admin_non_fund.admin_agency_group == "NIH"
    assert mixed_nih_admin_non_fund.has_nih_funding and mixed_nih_admin_non_fund.has_non_nih_funding
    assert mixed_nih_admin_non_fund.agency_scope == "MIXED_AGENCY_REVIEW"

    mixed_non_admin_nih_fund = classify_reporter_project_year_agency("HS", ["CA"])
    assert mixed_non_admin_nih_fund.admin_agency_group == "AHRQ"
    assert mixed_non_admin_nih_fund.agency_scope == "MIXED_AGENCY_REVIEW"

    missing_admin = classify_reporter_project_year_agency(None, ["CA"])
    assert missing_admin.admin_agency_group == "UNKNOWN"
    assert missing_admin.agency_scope == "UNKNOWN_AGENCY_REVIEW"

    missing_fund = classify_reporter_project_year_agency("CA", [])
    assert missing_fund.has_unknown_funding
    assert missing_fund.agency_scope == "UNKNOWN_AGENCY_REVIEW"

    unmapped_code = classify_reporter_project_year_agency("ZZ", ["ZZ"])
    assert unmapped_code.agency_scope == "UNKNOWN_AGENCY_REVIEW"

    # 2. End-to-end mini-warehouse conservation with NIH, FDA U01FD005978, Mixed, Unknown, N01 contract, and split-year award!
    ucsf = [i for i in INSTITUTIONS if i.slug == "ucsf"][0]
    extra_ucsf = [
        # Confirmed FDA award (U01FD005978)
        {
            "appl_id": 900001,
            "core_project_num": "U01FD005978",
            "project_num": "5U01FD005978-05",
            "activity_code": "U01",
            "fiscal_year": 2022,
            "award_amount": 13211715.0,
            "direct_cost_amt": 9000000.0,
            "indirect_cost_amt": 4211715.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "FD", "abbreviation": "FDA", "name": "Food and Drug Administration"},
            "agency_ic_fundings": [{"code": "FD", "abbreviation": "FDA", "name": "Food and Drug Administration", "fy": 2022, "total_cost": 13211715.0}],
            "project_title": "FDA CERSI Cooperative Agreement",
        },
        # Mixed NIH admin + FDA co-funding
        {
            "appl_id": 900002,
            "core_project_num": "R01MIX00001",
            "project_num": "1R01MIX00001-01",
            "activity_code": "R01",
            "fiscal_year": 2022,
            "award_amount": 400000.0,
            "direct_cost_amt": 250000.0,
            "indirect_cost_amt": 150000.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "CA", "abbreviation": "NCI", "name": "National Cancer Institute"},
            "agency_ic_fundings": [
                {"code": "CA", "abbreviation": "NCI", "name": "National Cancer Institute", "fy": 2022, "total_cost": 300000.0},
                {"code": "FD", "abbreviation": "FDA", "name": "Food and Drug Administration", "fy": 2022, "total_cost": 100000.0},
            ],
            "project_title": "Mixed NIH/FDA Co-Funded Study",
        },
        # Missing/unknown agency evidence
        {
            "appl_id": 900003,
            "core_project_num": "R01UNK00001",
            "project_num": "1R01UNK00001-01",
            "activity_code": "R01",
            "fiscal_year": 2022,
            "award_amount": 250000.0,
            "direct_cost_amt": 180000.0,
            "indirect_cost_amt": 70000.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": None,
            "agency_ic_fundings": [],
            "project_title": "Missing Agency Metadata Row",
        },
        # NIH R&D contract (instrument exclusion)
        {
            "appl_id": 900004,
            "core_project_num": "75N93021C00",
            "project_num": "75N93021C00-01",
            "activity_code": "N01",
            "fiscal_year": 2022,
            "award_amount": 1000000.0,
            "direct_cost_amt": 700000.0,
            "indirect_cost_amt": 300000.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "AI", "abbreviation": "NIAID", "name": "NIAID"},
            "agency_ic_fundings": [{"code": "AI", "abbreviation": "NIAID", "name": "NIAID", "fy": 2022, "total_cost": 1000000.0}],
            "project_title": "NIH R&D Contract",
        },
    ]

    raw_dir = tmp_path / "data" / "raw"
    manifest_path = tmp_path / "data" / "source_manifest.json"
    hydrate_all(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(extra_nih_rows_by_slug={"ucsf": extra_ucsf}),
    )
    conn, _ = build_warehouse(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        db_path=tmp_path / "agency_scope.duckdb",
    )
    try:
        tests = run_warehouse_tests(conn)
        assert len(tests) == 12
        for t in tests:
            assert t.passed, f"SQL test failed on synthetic agency warehouse: {t.name} ({t.detail})"

        # Verify U01FD005978, R01MIX00001, R01UNK00001, and 75N93021C00 are ALL excluded from mart_grant_reconciliation & mart_fa_compliance_audit
        leaked = conn.execute(
            "SELECT fain FROM mart_grant_reconciliation WHERE fain IN ('U01FD005978', 'R01MIX00001', 'R01UNK00001', '75N93021C00')"
        ).fetchall()
        assert leaked == []
        fa_leaked = conn.execute(
            "SELECT fain FROM mart_fa_compliance_audit WHERE fain IN ('U01FD005978', 'R01MIX00001', 'R01UNK00001')"
        ).fetchall()
        assert fa_leaked == []

        excl_map = {
            r[0]: (r[1], r[2], float(r[3]))
            for r in conn.execute(
                "SELECT fain, comparison_scope, exclusion_category, nih_fy22_25_award_amount FROM nih_out_of_comparison_scope_awards"
            ).fetchall()
        }
        assert excl_map["U01FD005978"] == ("OUT_OF_SCOPE_NON_NIH_AGENCY", "OUT_OF_SCOPE_NON_NIH_AGENCY", 13211715.0)
        assert excl_map["R01MIX00001"] == ("OUT_OF_SCOPE_MIXED_AGENCY", "OUT_OF_SCOPE_MIXED_OR_UNKNOWN_AGENCY", 400000.0)
        assert excl_map["R01UNK00001"] == ("OUT_OF_SCOPE_UNKNOWN_AGENCY", "OUT_OF_SCOPE_MIXED_OR_UNKNOWN_AGENCY", 250000.0)
        assert excl_map["75N93021C00"] == ("OUT_OF_SCOPE_INSTRUMENT_CONTRACT", "OUT_OF_SCOPE_INSTRUMENT", 1000000.0)
    finally:
        conn.close()


def test_warehouse_sql_tieouts_quarantine_agency_scope_and_11_excel_controls(tmp_path: Path) -> None:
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

        # Verify 48 instrument exclusions ($163,979,112.00) + 200 non-NIH agency exclusions (499 parent yrs, $288,286,663.00)
        inst_excl = conn.execute(
            "SELECT activity_code, nih_fy22_25_award_amount FROM nih_out_of_comparison_scope_awards WHERE exclusion_category = 'OUT_OF_SCOPE_INSTRUMENT'"
        ).fetchall()
        assert len(inst_excl) == 48
        assert sum(1 for r in inst_excl if r[0] in ("N01", "N02")) == 41
        assert sum(1 for r in inst_excl if r[0] == "OT2") == 7
        assert round(sum(float(r[1]) for r in inst_excl), 2) == 163979112.00

        ag_excl = conn.execute(
            "SELECT fain, admin_agency_group, n_parent_records, nih_fy22_25_award_amount FROM nih_out_of_comparison_scope_awards WHERE exclusion_category = 'OUT_OF_SCOPE_NON_NIH_AGENCY'"
        ).fetchall()
        assert len(ag_excl) == 200
        assert sum(int(r[2]) for r in ag_excl) == 499
        assert round(sum(float(r[3]) for r in ag_excl), 2) == 288286663.00
        u01fd = [r for r in ag_excl if r[0] == "U01FD005978"]
        assert len(u01fd) == 1 and u01fd[0][1] == "FDA" and float(u01fd[0][3]) == 13211715.00
    finally:
        conn.close()

    summary_path = DEFAULT_ARTIFACTS_DIR / "audit_summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["schema_version"] == "2.2.0"
    assert summary["warehouse_scale"]["pinned_source_files"] == 12
    assert summary["warehouse_scale"]["sql_tests_passed"] == summary["warehouse_scale"]["sql_tests_total"] == 12
    assert summary["reconciliation_totals"]["total_unique_fains"] == 12959
    assert summary["reconciliation_totals"]["nih_fy22_25_obligations_usd"] == 12808028534.00
    assert summary["reconciliation_totals"]["usaspending_obligations_usd"] == 31644284062.02
    assert summary["reconciliation_totals"]["cross_source_window_difference_usd"] == 18836255528.02
    rep_only = next(
        b for b in summary["reconciliation_totals"]["buckets"] if b["reconciliation_status"] == "REPORTER_ONLY_UNMATCHED"
    )
    assert rep_only["n_awards"] == 323

    excl = summary["comparison_scope_exclusions"]
    assert excl["full_in_cohort_nih_obligations_usd"] == 13260294309.00
    assert excl["excluded_instrument_keys"] == 48
    assert excl["excluded_instrument_obligations_usd"] == 163979112.00
    assert excl["excluded_non_nih_agency_keys"] == 200
    assert excl["excluded_non_nih_agency_parent_rows"] == 499
    assert excl["excluded_non_nih_agency_obligations_usd"] == 288286663.00
    assert excl["excluded_mixed_or_unknown_agency_keys"] == 0
    assert excl["excluded_mixed_or_unknown_agency_obligations_usd"] == 0.0

    # F&A aligned to NIH-only cohort (50 AHRQ rows excluded)
    assert summary["fa_compliance"]["excluded_non_nih_fa_screen_rows"] == 50
    assert summary["fa_compliance"]["excluded_non_nih_r01_eb_rows"] == 98
    assert summary["fa_compliance"]["training_career_awards_tested"] == 5316
    assert summary["fa_compliance"]["training_career_exceeds_8pct_count"] == 15

    # Verify 7-tab Excel workpaper & independently recalculate ALL 11 executive controls + Memo row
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
    for row_idx in range(2, 14):
        assert str(ws_exec[f"C{row_idx}"].value).startswith("="), f"C{row_idx} must be formula"
        assert str(ws_exec[f"D{row_idx}"].value).startswith("="), f"D{row_idx} must be formula"

    ws_inst = wb["Institution_Reconciliation"]
    nih_comp_sum = round(sum(float(ws_inst[f"M{r}"].value) for r in range(2, 8)), 2)
    usa_sum = round(sum(float(ws_inst[f"N{r}"].value) for r in range(2, 8)), 2)
    keys_sum = sum(int(ws_inst[f"D{r}"].value) for r in range(2, 8))

    ws_q = wb["Quarantine_And_Scope_Excl"]
    inst_excl_sum = round(
        sum(float(ws_q[f"H{r}"].value) for r in range(2, ws_q.max_row) if ws_q[f"A{r}"].value == "OUT_OF_SCOPE_INSTRUMENT"),
        2,
    )
    ag_excl_sum = round(
        sum(float(ws_q[f"H{r}"].value) for r in range(2, ws_q.max_row) if ws_q[f"A{r}"].value == "OUT_OF_SCOPE_NON_NIH_AGENCY"),
        2,
    )
    mx_excl_sum = round(
        sum(
            float(ws_q[f"H{r}"].value)
            for r in range(2, ws_q.max_row)
            if ws_q[f"A{r}"].value == "OUT_OF_SCOPE_MIXED_OR_UNKNOWN_AGENCY"
        ),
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

    # Assert exact $0.00 / 0 tie-out on all 11 executive controls + Row 13 memo
    assert abs(nih_comp_sum - float(ws_exec["B2"].value)) < 0.01
    assert abs(inst_excl_sum - float(ws_exec["B3"].value)) < 0.01
    assert abs(ag_excl_sum - float(ws_exec["B4"].value)) < 0.01
    assert abs(mx_excl_sum - float(ws_exec["B5"].value)) < 0.01
    assert abs((nih_comp_sum + inst_excl_sum + ag_excl_sum + mx_excl_sum) - float(ws_exec["B6"].value)) < 0.01
    assert abs(usa_sum - float(ws_exec["B7"].value)) < 0.01
    assert keys_sum == int(ws_exec["B8"].value)
    assert clean_all_sum == int(ws_exec["B9"].value)
    assert clean_pos_sum == int(ws_exec["B10"].value)
    assert abs(mus_usd_sum - float(ws_exec["B11"].value)) < 0.01
    assert abs(quarantine_sum - float(ws_exec["B12"].value)) < 0.01
    assert abs((usa_sum - nih_comp_sum) - float(ws_exec["B13"].value)) < 0.01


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
        assert eb["n_r01_award_rows_screened"] == 11028
        assert eb["n_r01_award_rows_modeled"] == 11017
        assert eb["n_departments_modeled"] == 174
        sens = eb["institution_department_fain_sensitivity"]
        assert sens["n_inst_dept_fain_modeled"] == 4173
        assert sens["n_distinct_inst_fain_modeled"] == 4097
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
