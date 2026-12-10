"""Offline unit, atomic-snapshot/crash-safety, agency-scope, validation, edge-case, and integration tests."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import signal
import stat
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
    prune_inactive_snapshots,
    recover_canonical_mirrors,
    resolve_active_snapshot,
    sha256_file,
    validate_manifest_structure,
    verify_raw_sources,
)
from federal_grant_audit.pipeline import run_pipeline
from federal_grant_audit.sources import (
    FISCAL_YEARS,
    INSTITUTIONS,
    NIH_ACTIVITY_CODE_CATALOG_SOURCE,
    NIH_CATALOG_SOURCE_GRANT_COOP_COUNT,
    NIH_COOP_AGREEMENT_ACTIVITY_CODES,
    NIH_ELIGIBLE_GRANT_COOP_ACTIVITY_CODES,
    NIH_GRANT_ACTIVITY_CODES,
    NIH_INTRAMURAL_ONLY_GRANT_OVERRIDES,
    NIH_NON_ASSISTANCE_OTHER_ACTIVITY_CODES,
    NIH_REPORTER_ENDPOINT,
    USASPENDING_COUNT_ENDPOINT,
    USASPENDING_ENDPOINT,
    USASPENDING_EXPECTED_AGENCY,
    USASPENDING_EXPECTED_SUB_AGENCY,
)
from federal_grant_audit.warehouse import (
    build_warehouse,
    classify_reporter_instrument_scope,
    classify_reporter_project_year_agency,
    extract_reporter_funding_codes,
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
    with pytest.raises(ManifestError, match="Live API snapshot differs from active pinned manifest"):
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
        assert len(tests) == 13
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
        assert len(results) == 13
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
    assert summary["warehouse_scale"]["sql_tests_passed"] == summary["warehouse_scale"]["sql_tests_total"] == 13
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


def test_concurrent_two_writers_serialized_without_deleting_candidates(tmp_path: Path) -> None:
    """P0 regression: two overlapping re-pin writers cannot delete each other's candidates or leave dangling current."""
    data_dir = tmp_path / "data"
    raw_dir = data_dir / "raw"
    manifest_path = data_dir / "source_manifest.json"
    prov_path = data_dir / "PROVENANCE.md"
    snapshots_dir = data_dir / SNAPSHOTS_DIR_NAME

    # Seed Gen 0
    hydrate_all(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(override_first_nih_amount=500000.0),
    )

    # Interleaving 1: Writer A pauses after staging its verified candidate (before_writer_lock);
    # Writer B runs a complete re-pin; Writer A resumes and switches current cleanly.
    post_a = _make_mock_api_post_fn(mutate_first_nih_title="WRITER A", override_first_nih_amount=610000.0)
    post_b = _make_mock_api_post_fn(mutate_first_nih_title="WRITER B", override_first_nih_amount=720000.0)

    a_staged = threading.Event()
    release_a = threading.Event()
    writer_a_result: dict[str, object] = {}

    def run_writer_a() -> None:
        try:
            def hook(step: str) -> None:
                if step == "before_writer_lock":
                    a_staged.set()
                    assert release_a.wait(timeout=15.0)

            writer_a_result["manifest"] = hydrate_all(
                raw_dir=raw_dir,
                manifest_path=manifest_path,
                write_manifest=True,
                post_fn=post_a,
                on_promote_step=hook,
            )
        except BaseException as exc:  # pragma: no cover
            writer_a_result["error"] = exc

    ta = threading.Thread(target=run_writer_a)
    ta.start()
    assert a_staged.wait(timeout=10.0)

    # Writer B finishes a full re-pin while Writer A is paused after staging
    man_b = hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=True, post_fn=post_b)
    gen_b_id = resolve_active_snapshot(raw_dir, manifest_path).generation_id
    assert gen_b_id is not None
    assert _run_fresh_verify_subprocess(raw_dir, manifest_path).returncode == 0

    # Resume Writer A: must NOT target a deleted directory; current & mirrors must stay consistent
    release_a.set()
    ta.join(timeout=15.0)
    assert not ta.is_alive()
    assert "error" not in writer_a_result, f"Writer A failed: {writer_a_result.get('error')}"
    man_a = writer_a_result["manifest"]
    assert isinstance(man_a, dict)
    sha_a = man_a["sources"][0]["sha256"]
    assert sha_a != man_b["sources"][0]["sha256"]

    snap_after_a = resolve_active_snapshot(raw_dir, manifest_path)
    assert snap_after_a.generation_id != gen_b_id
    assert (snapshots_dir / gen_b_id).is_dir()
    assert (snapshots_dir / snap_after_a.generation_id).is_dir()
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["sources"][0]["sha256"] == sha_a
    assert sha_a[:16] in prov_path.read_text(encoding="utf-8")
    res_fresh_a = _run_fresh_verify_subprocess(raw_dir, manifest_path)
    assert res_fresh_a.returncode == 0, res_fresh_a.stderr

    # Interleaving 2: Writer C holds the writer lock at before_activation_switch while Writer D waits for lock
    post_c = _make_mock_api_post_fn(mutate_first_nih_title="WRITER C", override_first_nih_amount=830000.0)
    post_d = _make_mock_api_post_fn(mutate_first_nih_title="WRITER D", override_first_nih_amount=940000.0)

    c_holding_lock = threading.Event()
    release_c = threading.Event()
    d_waiting_for_lock = threading.Event()
    d_entered_critical = threading.Event()
    order: list[str] = []
    outcomes: dict[str, object] = {}

    def run_writer_c() -> None:
        try:
            def hook(step: str) -> None:
                if step == "before_activation_switch":
                    order.append("c_before_switch")
                    c_holding_lock.set()
                    assert release_c.wait(timeout=15.0)
                elif step == "after_activation_switch":
                    order.append("c_after_switch")

            outcomes["c"] = hydrate_all(
                raw_dir=raw_dir,
                manifest_path=manifest_path,
                write_manifest=True,
                post_fn=post_c,
                on_promote_step=hook,
            )
        except BaseException as exc:  # pragma: no cover
            outcomes["c_err"] = exc

    def run_writer_d() -> None:
        try:
            def hook(step: str) -> None:
                if step == "before_writer_lock":
                    d_waiting_for_lock.set()
                elif step == "before_activation_switch":
                    order.append("d_before_switch")
                    d_entered_critical.set()

            outcomes["d"] = hydrate_all(
                raw_dir=raw_dir,
                manifest_path=manifest_path,
                write_manifest=True,
                post_fn=post_d,
                on_promote_step=hook,
            )
        except BaseException as exc:  # pragma: no cover
            outcomes["d_err"] = exc

    tc = threading.Thread(target=run_writer_c)
    td = threading.Thread(target=run_writer_d)
    tc.start()
    assert c_holding_lock.wait(timeout=10.0)
    td.start()
    assert d_waiting_for_lock.wait(timeout=10.0)
    # Writer D MUST remain blocked on the writer lock while Writer C holds it
    assert not d_entered_critical.wait(timeout=0.35), "Writer D entered critical section while Writer C held lock!"

    release_c.set()
    tc.join(timeout=15.0)
    td.join(timeout=15.0)
    assert "c_err" not in outcomes, f"Writer C failed: {outcomes.get('c_err')}"
    assert "d_err" not in outcomes, f"Writer D failed: {outcomes.get('d_err')}"
    assert order == ["c_before_switch", "c_after_switch", "d_before_switch"]

    sha_d = outcomes["d"]["sources"][0]["sha256"]
    assert verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path)["sources"][0]["sha256"] == sha_d
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["sources"][0]["sha256"] == sha_d
    assert sha_d[:16] in prov_path.read_text(encoding="utf-8")
    res_fresh_d = _run_fresh_verify_subprocess(raw_dir, manifest_path)
    assert res_fresh_d.returncode == 0, res_fresh_d.stderr


def test_reader_lifetime_preserved_across_multiple_activations_and_offline_prune(tmp_path: Path) -> None:
    """P0 regression: paused readers on Gen A survive Gen B -> Gen C activations and complete cleanly."""
    data_dir = tmp_path / "data"
    raw_dir = data_dir / "raw"
    manifest_path = data_dir / "source_manifest.json"
    snapshots_dir = data_dir / SNAPSHOTS_DIR_NAME

    # Activate Gen A ($500k per FY -> 6 insts * 4 FYs * $500k = $12,000,000.00)
    man_a = hydrate_all(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(mutate_first_nih_title="GEN A", override_first_nih_amount=500000.0),
    )
    gen_a_id = resolve_active_snapshot(raw_dir, manifest_path).generation_id
    sha_a = man_a["sources"][0]["sha256"]
    assert gen_a_id is not None

    verify_resolved = threading.Event()
    build_resolved = threading.Event()
    release_readers = threading.Event()
    reader_outcomes: dict[str, object] = {}

    def paused_verify_reader() -> None:
        try:
            def hook(snap) -> None:
                reader_outcomes["verify_gen"] = snap.generation_id
                verify_resolved.set()
                assert release_readers.wait(timeout=15.0)

            res = verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path, on_resolved_snapshot=hook)
            reader_outcomes["verify_sha"] = res["sources"][0]["sha256"]
        except BaseException as exc:  # pragma: no cover
            reader_outcomes["verify_err"] = exc

    def paused_warehouse_reader() -> None:
        try:
            def hook(snap) -> None:
                reader_outcomes["build_gen"] = snap.generation_id
                build_resolved.set()
                assert release_readers.wait(timeout=15.0)

            conn, m_seen = build_warehouse(
                raw_dir=raw_dir,
                manifest_path=manifest_path,
                db_path=tmp_path / "paused_gen_a.duckdb",
                on_resolved_snapshot=hook,
            )
            try:
                nih_total = conn.execute(
                    "SELECT ROUND(SUM(nih_fy22_25_award_amount), 2) FROM mart_grant_reconciliation"
                ).fetchone()[0]
                reader_outcomes["build_sha"] = m_seen["sources"][0]["sha256"]
                reader_outcomes["build_nih_total"] = nih_total
            finally:
                conn.close()
        except BaseException as exc:  # pragma: no cover
            reader_outcomes["build_err"] = exc

    tv = threading.Thread(target=paused_verify_reader)
    tb = threading.Thread(target=paused_warehouse_reader)
    tv.start()
    tb.start()
    assert verify_resolved.wait(timeout=10.0)
    assert build_resolved.wait(timeout=10.0)

    # While BOTH readers are paused on Gen A, activate Gen B AND then Gen C!
    hydrate_all(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(mutate_first_nih_title="GEN B", override_first_nih_amount=650000.0),
    )
    gen_b_id = resolve_active_snapshot(raw_dir, manifest_path).generation_id
    man_c = hydrate_all(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(mutate_first_nih_title="GEN C", override_first_nih_amount=750000.0),
    )
    gen_c_id = resolve_active_snapshot(raw_dir, manifest_path).generation_id
    assert len({gen_a_id, gen_b_id, gen_c_id}) == 3
    assert (snapshots_dir / gen_a_id).is_dir()
    assert (snapshots_dir / gen_b_id).is_dir()
    assert (snapshots_dir / gen_c_id).is_dir()

    # Release paused readers -> BOTH must complete cleanly against Gen A (no Manifest not found!)
    release_readers.set()
    tv.join(timeout=15.0)
    tb.join(timeout=15.0)
    assert "verify_err" not in reader_outcomes, f"Verify reader failed: {reader_outcomes.get('verify_err')}"
    assert "build_err" not in reader_outcomes, f"Warehouse reader failed: {reader_outcomes.get('build_err')}"
    assert reader_outcomes["verify_gen"] == gen_a_id
    assert reader_outcomes["verify_sha"] == sha_a
    assert reader_outcomes["build_gen"] == gen_a_id
    assert reader_outcomes["build_sha"] == sha_a
    assert reader_outcomes["build_nih_total"] == 12000000.0

    # Fresh subprocess reads Gen C cleanly
    res_c = _run_fresh_verify_subprocess(raw_dir, manifest_path)
    assert res_c.returncode == 0, res_c.stderr
    assert verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path)["sources"][0]["sha256"] == man_c["sources"][0]["sha256"]

    # Explicit offline pruning removes Gen A while preserving Gen B (previous) and Gen C (active)
    pruned = prune_inactive_snapshots(snapshots_dir, keep_previous=1)
    assert pruned == [gen_a_id]
    assert not (snapshots_dir / gen_a_id).exists()
    assert (snapshots_dir / gen_b_id).is_dir()
    assert (snapshots_dir / gen_c_id).is_dir()
    assert _run_fresh_verify_subprocess(raw_dir, manifest_path).returncode == 0


def test_stale_default_refresh_cannot_undo_repin_and_restores_missing_raw(tmp_path: Path) -> None:
    """P1-1 regression: stale default refresh fails closed after concurrent re-pin; matching refresh is no-op or restores missing raw."""
    data_dir = tmp_path / "data"
    raw_dir = data_dir / "raw"
    manifest_path = data_dir / "source_manifest.json"
    prov_path = data_dir / "PROVENANCE.md"
    snapshots_dir = data_dir / SNAPSHOTS_DIR_NAME

    post_a = _make_mock_api_post_fn(mutate_first_nih_title="PIN A", override_first_nih_amount=500000.0)
    post_b = _make_mock_api_post_fn(mutate_first_nih_title="PIN B", override_first_nih_amount=777000.0)

    # 1. Install Pin A, start default refresh capturing exact Pin A, pause before writer lock
    hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=True, post_fn=post_a)

    stale_staged = threading.Event()
    release_stale = threading.Event()
    stale_outcome: dict[str, object] = {}

    def run_stale_default() -> None:
        try:
            def hook(step: str) -> None:
                if step == "before_writer_lock":
                    stale_staged.set()
                    assert release_stale.wait(timeout=15.0)

            stale_outcome["manifest"] = hydrate_all(
                raw_dir=raw_dir,
                manifest_path=manifest_path,
                write_manifest=False,
                post_fn=post_a,
                on_promote_step=hook,
            )
        except BaseException as exc:
            stale_outcome["error"] = exc

    ts = threading.Thread(target=run_stale_default)
    ts.start()
    assert stale_staged.wait(timeout=10.0)

    # Explicit re-pin installs Pin B while stale default refresh is waiting
    man_b = hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=True, post_fn=post_b)
    gen_b_id = resolve_active_snapshot(raw_dir, manifest_path).generation_id
    sha_b = man_b["sources"][0]["sha256"]

    # Resume stale default refresh: MUST fail closed and leave Pin B + mirrors completely intact!
    release_stale.set()
    ts.join(timeout=15.0)
    assert isinstance(stale_outcome.get("error"), ManifestError)
    assert "active pinned manifest" in str(stale_outcome["error"])
    assert resolve_active_snapshot(raw_dir, manifest_path).generation_id == gen_b_id
    assert verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path)["sources"][0]["sha256"] == sha_b
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["sources"][0]["sha256"] == sha_b
    assert sha_b[:16] in prov_path.read_text(encoding="utf-8")
    assert _run_fresh_verify_subprocess(raw_dir, manifest_path).returncode == 0

    # 2. Matching default refresh against already-installed Pin B is a safe no-op (no new generation created)
    gens_before = sorted(p.name for p in snapshots_dir.iterdir() if p.name.startswith("gen_"))
    noop_res = hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=False, post_fn=post_b)
    gens_after = sorted(p.name for p in snapshots_dir.iterdir() if p.name.startswith("gen_"))
    assert noop_res["sources"][0]["sha256"] == sha_b
    assert resolve_active_snapshot(raw_dir, manifest_path).generation_id == gen_b_id
    assert gens_after == gens_before

    # 3a. Clean-clone restoration: manifest present, raw/ missing -> default refresh restores raw matching pin
    clone_dir = tmp_path / "clean_clone"
    clone_dir.mkdir()
    shutil.copy2(manifest_path, clone_dir / "source_manifest.json")
    shutil.copy2(prov_path, clone_dir / "PROVENANCE.md")
    manifest_bytes_before = (clone_dir / "source_manifest.json").read_bytes()
    assert not (clone_dir / "raw").exists()

    restored = hydrate_all(
        raw_dir=clone_dir / "raw",
        manifest_path=clone_dir / "source_manifest.json",
        write_manifest=False,
        post_fn=post_b,
    )
    assert restored["sources"][0]["sha256"] == sha_b
    assert (clone_dir / "source_manifest.json").read_bytes() == manifest_bytes_before
    assert len(list((clone_dir / "raw").glob("*.jsonl"))) == 12
    assert _run_fresh_verify_subprocess(clone_dir / "raw", clone_dir / "source_manifest.json").returncode == 0

    # 3b. Partial damage restoration in a legacy directory: delete one raw file -> default refresh restores it
    legacy_dir = tmp_path / "legacy_damaged"
    shutil.copytree(resolve_active_snapshot(raw_dir, manifest_path).raw_dir, legacy_dir / "raw")
    shutil.copy2(manifest_path, legacy_dir / "source_manifest.json")
    shutil.copy2(prov_path, legacy_dir / "PROVENANCE.md")
    (legacy_dir / "raw" / "nih_reporter_umich_fy22_25.jsonl").unlink()
    assert _run_fresh_verify_subprocess(legacy_dir / "raw", legacy_dir / "source_manifest.json").returncode != 0

    hydrate_all(
        raw_dir=legacy_dir / "raw",
        manifest_path=legacy_dir / "source_manifest.json",
        write_manifest=False,
        post_fn=post_b,
    )
    assert _run_fresh_verify_subprocess(legacy_dir / "raw", legacy_dir / "source_manifest.json").returncode == 0


def test_explicit_cli_paths_no_silent_fallback_and_custom_repin_verify(tmp_path: Path) -> None:
    """P1-2 regression: explicit CLI paths never silently fall back to snapshots/current and custom re-pin verifies cleanly."""
    data_dir = tmp_path / "data"
    raw_dir = data_dir / "raw"
    manifest_path = data_dir / "source_manifest.json"

    # Activate canonical snapshot under data/snapshots/current
    man_canon = hydrate_all(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(override_first_nih_amount=500000.0),
    )
    canon_gen_id = resolve_active_snapshot(raw_dir, manifest_path).generation_id
    assert canon_gen_id is not None

    # 1. Missing alternate --manifest MUST fail closed via CLI (NO silent fallback to data/snapshots/current!)
    missing_alt = data_dir / "nonexistent_alt_manifest.json"
    res_missing = _run_fresh_verify_subprocess(raw_dir, missing_alt)
    assert res_missing.returncode != 0
    assert "Manifest not found" in (res_missing.stderr + res_missing.stdout)

    # 2. Missing custom --raw-dir paired with canonical manifest path MUST also fail closed (no fallback)
    missing_raw = tmp_path / "missing_custom_raw"
    res_missing_raw = _run_fresh_verify_subprocess(missing_raw, manifest_path)
    assert res_missing_raw.returncode != 0
    assert "Missing pinned raw file" in (res_missing_raw.stderr + res_missing_raw.stdout)

    # 3. Custom --raw-dir + custom --manifest re-pin MUST install all 12 files at custom_raw and verify in a fresh CLI process!
    custom_raw = tmp_path / "custom_extracts"
    custom_manifest = tmp_path / "alt_meta" / "custom_manifest.json"
    man_custom = hydrate_all(
        raw_dir=custom_raw,
        manifest_path=custom_manifest,
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(mutate_first_nih_title="CUSTOM PATHS", override_first_nih_amount=666000.0),
    )
    assert custom_manifest.exists()
    assert len(list(custom_raw.glob("*.jsonl"))) == 12
    assert man_custom["sources"][0]["sha256"] != man_canon["sources"][0]["sha256"]

    res_custom = _run_fresh_verify_subprocess(custom_raw, custom_manifest)
    assert res_custom.returncode == 0, res_custom.stderr

    # Canonical snapshot remains completely untouched!
    assert resolve_active_snapshot(raw_dir, manifest_path).generation_id == canon_gen_id
    assert _run_fresh_verify_subprocess(raw_dir, manifest_path).returncode == 0


def test_uncoded_funding_n43_blank_activity_and_unkeyed_parent_conservation(tmp_path: Path) -> None:
    """P1-3 regression: uncoded funding entry -> UNKNOWN_AGENCY_REVIEW; N43 & blank activity excluded; unkeyed parent captured & gated."""
    # 1. Pure unit checks
    codes, has_uncoded = extract_reporter_funding_codes([{"code": "HL"}, {"name": "Uncoded Entry"}])
    assert codes == ["HL"] and has_uncoded is True
    mixed_uncoded = classify_reporter_project_year_agency("HL", codes, has_uncoded_funding_entry=has_uncoded)
    assert mixed_uncoded.has_unknown_funding is True
    assert mixed_uncoded.agency_scope == "UNKNOWN_AGENCY_REVIEW"

    assert classify_reporter_instrument_scope("R01") == "COMPARABLE_GRANT_OR_COOP_INSTRUMENT"
    assert classify_reporter_instrument_scope("U01") == "COMPARABLE_GRANT_OR_COOP_INSTRUMENT"
    assert classify_reporter_instrument_scope("DP2") == "COMPARABLE_GRANT_OR_COOP_INSTRUMENT"
    assert classify_reporter_instrument_scope("N43") == "OUT_OF_SCOPE_INSTRUMENT_CONTRACT"
    assert classify_reporter_instrument_scope("N01") == "OUT_OF_SCOPE_INSTRUMENT_CONTRACT"
    assert classify_reporter_instrument_scope("OT3") == "OUT_OF_SCOPE_INSTRUMENT_OT"
    assert classify_reporter_instrument_scope("") == "OUT_OF_SCOPE_INSTRUMENT_UNKNOWN"
    assert classify_reporter_instrument_scope(None) == "OUT_OF_SCOPE_INSTRUMENT_UNKNOWN"
    assert classify_reporter_instrument_scope("ZIA") == "OUT_OF_SCOPE_INSTRUMENT_NON_ASSISTANCE"

    # 2. Synthetic warehouse #1: uncoded funding entry + N43 contract + blank activity code
    ucsf = [i for i in INSTITUTIONS if i.slug == "ucsf"][0]
    extra_scope_rows = [
        {
            "appl_id": 910001,
            "core_project_num": "R01UNC00001",
            "project_num": "1R01UNC00001-01",
            "activity_code": "R01",
            "fiscal_year": 2022,
            "award_amount": 310000.0,
            "direct_cost_amt": 200000.0,
            "indirect_cost_amt": 110000.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI"},
            "agency_ic_fundings": [
                {"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI", "fy": 2022, "total_cost": 210000.0},
                {"name": "Uncoded Funding Line", "fy": 2022, "total_cost": 100000.0},
            ],
            "project_title": "Valid NIH Code Plus Uncoded Funding Entry",
        },
        {
            "appl_id": 910002,
            "core_project_num": "75N43022C01",
            "project_num": "75N43022C01-01",
            "activity_code": "N43",
            "fiscal_year": 2022,
            "award_amount": 420000.0,
            "direct_cost_amt": 300000.0,
            "indirect_cost_amt": 120000.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "AI", "abbreviation": "NIAID", "name": "NIAID"},
            "agency_ic_fundings": [{"code": "AI", "abbreviation": "NIAID", "name": "NIAID", "fy": 2022, "total_cost": 420000.0}],
            "project_title": "SBIR N43 Contract",
        },
        {
            "appl_id": 910003,
            "core_project_num": "R01BLK00001",
            "project_num": "1R01BLK00001-01",
            "activity_code": "",
            "fiscal_year": 2022,
            "award_amount": 190000.0,
            "direct_cost_amt": 130000.0,
            "indirect_cost_amt": 60000.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI"},
            "agency_ic_fundings": [{"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI", "fy": 2022, "total_cost": 190000.0}],
            "project_title": "Blank Activity Code Row",
        },
    ]
    raw1 = tmp_path / "case1" / "raw"
    man1 = tmp_path / "case1" / "source_manifest.json"
    hydrate_all(raw_dir=raw1, manifest_path=man1, write_manifest=True, post_fn=_make_mock_api_post_fn(extra_nih_rows_by_slug={"ucsf": extra_scope_rows}))
    conn1, _ = build_warehouse(raw_dir=raw1, manifest_path=man1, db_path=tmp_path / "case1.duckdb")
    try:
        tests1 = run_warehouse_tests(conn1)
        assert all(t.passed for t in tests1), [(t.name, t.detail) for t in tests1 if not t.passed]
        assert conn1.execute(
            "SELECT fain FROM mart_grant_reconciliation WHERE fain IN ('R01UNC00001', '75N43022C01', 'R01BLK00001')"
        ).fetchall() == []
        assert conn1.execute(
            "SELECT fain FROM mart_fa_compliance_audit WHERE fain = 'R01UNC00001'"
        ).fetchall() == []
        excl = {
            r[0]: (r[1], r[2], float(r[3]))
            for r in conn1.execute(
                "SELECT fain, comparison_scope, exclusion_category, nih_fy22_25_award_amount FROM nih_out_of_comparison_scope_awards"
            ).fetchall()
        }
        assert excl["R01UNC00001"] == ("OUT_OF_SCOPE_UNKNOWN_AGENCY", "OUT_OF_SCOPE_MIXED_OR_UNKNOWN_AGENCY", 310000.0)
        assert excl["75N43022C01"] == ("OUT_OF_SCOPE_INSTRUMENT_CONTRACT", "OUT_OF_SCOPE_INSTRUMENT", 420000.0)
        assert excl["R01BLK00001"] == ("OUT_OF_SCOPE_INSTRUMENT_UNKNOWN", "OUT_OF_SCOPE_INSTRUMENT", 190000.0)
    finally:
        conn1.close()

    # 3. Synthetic warehouse #2: unkeyed parent row (blank core_project_num) is explicitly captured & fails SQL gate
    unkeyed_row = [
        {
            "appl_id": 910099,
            "core_project_num": "",
            "project_num": "1R01UNKEYED-01",
            "activity_code": "R01",
            "fiscal_year": 2022,
            "award_amount": 125000.0,
            "direct_cost_amt": 80000.0,
            "indirect_cost_amt": 45000.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI"},
            "agency_ic_fundings": [{"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI", "fy": 2022, "total_cost": 125000.0}],
            "project_title": "Unkeyed Parent Row Missing Core Project Number",
        }
    ]
    raw2 = tmp_path / "case2" / "raw"
    man2 = tmp_path / "case2" / "source_manifest.json"
    hydrate_all(raw_dir=raw2, manifest_path=man2, write_manifest=True, post_fn=_make_mock_api_post_fn(extra_nih_rows_by_slug={"ucsf": unkeyed_row}))
    conn2, _ = build_warehouse(raw_dir=raw2, manifest_path=man2, db_path=tmp_path / "case2.duckdb")
    try:
        captured = conn2.execute("SELECT appl_id, award_amount FROM nih_unkeyed_parent_rows").fetchall()
        assert captured == [(910099, 125000.0)]
        tests2 = {t.name: t for t in run_warehouse_tests(conn2)}
        ctl3 = tests2["nih_in_cohort_to_comparable_plus_scope_exclusions_tieout"]
        assert ctl3.passed is False, "Unkeyed parent row must NOT pass source conservation gate silently!"
        assert "unkeyed parent=$125,000.00 (1 rows)" in ctl3.detail
        assert "(diff=$0.00)" in ctl3.detail
    finally:
        conn2.close()


def test_monetary_overflow_1e999_rejected_in_verify_fetchers_and_warehouse(tmp_path: Path) -> None:
    """P1-4 regression: exponent overflow (1e999) in re-hashed extracts OR API responses is rejected before DuckDB."""
    inst = INSTITUTIONS[0]
    http_date = "Mon, 07 Dec 2026 22:00:00 GMT"

    # 1. In-memory API fetcher checks for inf / -inf / nan on NIH & USASpending monetary fields
    with pytest.raises(ManifestError, match="non-finite or invalid monetary"):
        fetch_nih_institution(
            inst,
            post_fn=lambda url, payload: (
                {
                    "results": [
                        {
                            "appl_id": 1001,
                            "fiscal_year": payload["criteria"]["fiscal_years"][0],
                            "award_amount": float("inf"),
                        }
                    ],
                    "meta": {"total": 1},
                },
                http_date,
            ),
        )
    with pytest.raises(ManifestError, match="non-finite or invalid monetary"):
        fetch_nih_institution(
            inst,
            post_fn=lambda url, payload: (
                {
                    "results": [
                        {
                            "appl_id": 1002,
                            "fiscal_year": payload["criteria"]["fiscal_years"][0],
                            "award_amount": 500000.0,
                            "agency_ic_fundings": [{"code": "HL", "total_cost": float("inf")}],
                        }
                    ],
                    "meta": {"total": 1},
                },
                http_date,
            ),
        )

    base_usa = {
        "Award ID": "R01INF00001",
        "generated_internal_id": "ASST_NON_R01INF00001_075",
        "Recipient Name": inst.display_name,
        "Recipient UEI": inst.uei,
        "Award Type": "GRANT",
        "Start Date": "2022-01-01",
        "End Date": "2026-12-31",
        "Award Amount": float("inf"),
        "Total Outlays": 400000.0,
        "Awarding Agency": USASPENDING_EXPECTED_AGENCY,
        "Awarding Sub Agency": USASPENDING_EXPECTED_SUB_AGENCY,
    }
    with pytest.raises(ManifestError, match="non-finite or invalid monetary"):
        fetch_usaspending_institution(
            inst,
            post_fn=lambda url, payload: ({"results": [base_usa], "page_metadata": {"page": 1, "hasNext": False}}, http_date),
            verify_combined_count=False,
        )
    with pytest.raises(ManifestError, match="non-finite or invalid monetary"):
        fetch_usaspending_institution(
            inst,
            post_fn=lambda url, payload: (
                {"results": [dict(base_usa, **{"Award Amount": 100000.0, "Total Outlays": float("-inf")})], "page_metadata": {"page": 1, "hasNext": False}},
                http_date,
            ),
            verify_combined_count=False,
        )

    # 2. Correctly re-hashed scratch extract containing literal `"award_amount": 1e999`
    raw_dir = tmp_path / "overflow_nih" / "raw"
    manifest_path = tmp_path / "overflow_nih" / "source_manifest.json"
    hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=True, post_fn=_make_mock_api_post_fn())
    # Copy to standalone directory so we can tamper raw bytes and re-hash manifest cleanly
    tamper_raw = tmp_path / "tamper_nih" / "raw"
    shutil.copytree(resolve_active_snapshot(raw_dir, manifest_path).raw_dir, tamper_raw)
    tamper_manifest = tmp_path / "tamper_nih" / "source_manifest.json"
    m = json.loads(manifest_path.read_text(encoding="utf-8"))

    nih_entry = next(s for s in m["sources"] if s["source_id"] == "nih_reporter_umich")
    nih_file = tamper_raw / nih_entry["relative_path"]
    original_text = nih_file.read_text(encoding="utf-8")
    assert '"award_amount": 500000.0' in original_text
    overflow_text = original_text.replace('"award_amount": 500000.0', '"award_amount": 1e999', 1)
    nih_file.write_text(overflow_text, encoding="utf-8")
    nih_entry["sha256"] = sha256_file(nih_file)
    nih_entry["byte_size"] = nih_file.stat().st_size
    tamper_manifest.write_text(json.dumps(m, indent=2) + "\n", encoding="utf-8")

    # Even with exact matching SHA-256 and byte_size, verify_raw_sources, CLI verify, AND build_warehouse MUST reject 1e999!
    with pytest.raises(ManifestError, match="Non-finite or overflowed JSON float"):
        verify_raw_sources(raw_dir=tamper_raw, manifest_path=tamper_manifest)
    res_cli = _run_fresh_verify_subprocess(tamper_raw, tamper_manifest)
    assert res_cli.returncode != 0
    assert "Non-finite or overflowed JSON float" in (res_cli.stderr + res_cli.stdout)
    with pytest.raises(ManifestError, match="Non-finite or overflowed JSON float"):
        build_warehouse(raw_dir=tamper_raw, manifest_path=tamper_manifest, db_path=tmp_path / "overflow.duckdb")

    # 3. Same for USASpending `"Award Amount": 1e999` cleanly re-hashed
    tamper_usa_raw = tmp_path / "tamper_usa" / "raw"
    shutil.copytree(resolve_active_snapshot(raw_dir, manifest_path).raw_dir, tamper_usa_raw)
    tamper_usa_manifest = tmp_path / "tamper_usa" / "source_manifest.json"
    m_usa = json.loads(manifest_path.read_text(encoding="utf-8"))
    usa_entry = next(s for s in m_usa["sources"] if s["source_id"] == "usaspending_umich")
    usa_file = tamper_usa_raw / usa_entry["relative_path"]
    usa_text = usa_file.read_text(encoding="utf-8")
    assert '"Award Amount": 1000000.0' in usa_text
    usa_file.write_text(usa_text.replace('"Award Amount": 1000000.0', '"Award Amount": 1e999', 1), encoding="utf-8")
    usa_entry["sha256"] = sha256_file(usa_file)
    usa_entry["byte_size"] = usa_file.stat().st_size
    tamper_usa_manifest.write_text(json.dumps(m_usa, indent=2) + "\n", encoding="utf-8")

    with pytest.raises(ManifestError, match="Non-finite or overflowed JSON float"):
        verify_raw_sources(raw_dir=tamper_usa_raw, manifest_path=tamper_usa_manifest)


def test_first_canonical_migration_preserves_verified_snapshot_through_ingestion(tmp_path: Path) -> None:
    """P0-1 regression: pausing build_warehouse() right after verifying legacy Gen A ($500k) while first canonical
    migration promotes Gen B ($575k) MUST ingest Gen A ($500k) matching Gen A's manifest, never mixed Gen B bytes.
    """
    data_dir = tmp_path / "data"
    raw_dir = data_dir / "raw"
    manifest_path = data_dir / "source_manifest.json"
    prov_path = data_dir / "PROVENANCE.md"
    snapshots_dir = data_dir / SNAPSHOTS_DIR_NAME

    # 1. Start with a REAL legacy directory layout (no snapshots/current yet!) for Gen A ($500,000)
    seed_root = tmp_path / "seed_a"
    hydrate_all(
        raw_dir=seed_root / "raw",
        manifest_path=seed_root / "source_manifest.json",
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(mutate_first_nih_title="LEGACY GEN A", override_first_nih_amount=500000.0),
    )
    seed_snap = resolve_active_snapshot(seed_root / "raw", seed_root / "source_manifest.json")
    shutil.copytree(seed_snap.raw_dir, raw_dir)
    shutil.copy2(seed_snap.manifest_path, manifest_path)
    shutil.copy2(seed_snap.provenance_path, prov_path)
    assert raw_dir.is_dir() and not raw_dir.is_symlink()
    assert not snapshots_dir.exists()

    gen_a_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    gen_a_sha = gen_a_manifest["sources"][0]["sha256"]

    # 2. Pause build_warehouse() IMMEDIATELY AFTER verifying Gen A, before DuckDB reads extracts
    verified_a = threading.Event()
    release_build = threading.Event()
    build_outcome: dict[str, object] = {}

    def run_paused_build() -> None:
        try:
            def pause_after_verify(snap, manifest_seen) -> None:
                build_outcome["verified_sha"] = manifest_seen["sources"][0]["sha256"]
                verified_a.set()
                assert release_build.wait(timeout=15.0)

            conn, returned_manifest = build_warehouse(
                raw_dir=raw_dir,
                manifest_path=manifest_path,
                db_path=tmp_path / "paused_legacy.duckdb",
                on_verified_snapshot=pause_after_verify,
            )
            try:
                first_amt = conn.execute(
                    "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
                ).fetchone()[0]
                total_nih = conn.execute(
                    "SELECT ROUND(SUM(nih_fy22_25_award_amount), 2) FROM mart_grant_reconciliation"
                ).fetchone()[0]
                build_outcome["returned_sha"] = returned_manifest["sources"][0]["sha256"]
                build_outcome["first_amt"] = float(first_amt)
                build_outcome["total_nih"] = float(total_nih)
            finally:
                conn.close()
        except BaseException as exc:  # pragma: no cover
            build_outcome["error"] = exc

    t = threading.Thread(target=run_paused_build)
    t.start()
    assert verified_a.wait(timeout=10.0)

    # 3. Complete FIRST canonical re-pin to Gen B changing the first award $500,000 -> $575,000
    gen_b_manifest = hydrate_all(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(mutate_first_nih_title="CANONICAL GEN B", override_first_nih_amount=575000.0),
    )
    gen_b_sha = gen_b_manifest["sources"][0]["sha256"]
    assert gen_b_sha != gen_a_sha
    assert raw_dir.is_symlink()  # migrated to symlink pointing at snapshots/current/raw (Gen B)

    # 4. Resume paused build -> MUST match Gen A in BOTH manifest identity AND DuckDB dollar amount ($500,000)!
    release_build.set()
    t.join(timeout=15.0)
    assert not t.is_alive()
    assert "error" not in build_outcome, f"Paused build failed during first migration: {build_outcome.get('error')}"
    assert build_outcome["verified_sha"] == gen_a_sha
    assert build_outcome["returned_sha"] == gen_a_sha
    assert build_outcome["first_amt"] == 500000.0
    assert build_outcome["total_nih"] == 12000000.0

    # 5. Fresh build after migration MUST see Gen B's manifest AND $575,000 award ($12,075,000 total)
    assert _run_fresh_verify_subprocess(raw_dir, manifest_path).returncode == 0
    conn_b, man_b_seen = build_warehouse(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        db_path=tmp_path / "fresh_b.duckdb",
    )
    try:
        assert man_b_seen["sources"][0]["sha256"] == gen_b_sha
        amt_b = conn_b.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        tot_b = conn_b.execute(
            "SELECT ROUND(SUM(nih_fy22_25_award_amount), 2) FROM mart_grant_reconciliation"
        ).fetchone()[0]
        assert float(amt_b) == 575000.0
        assert float(tot_b) == 12075000.0
    finally:
        conn_b.close()


def test_custom_path_repin_concurrent_reader_and_sigkill_both_sides_of_commit(tmp_path: Path) -> None:
    """P0-2 regression: custom --raw-dir and alternate --manifest publish through one durable commit point.
    Covers: (1) reader paused after resolving A across re-pin A->B; (2) subprocess SIGKILL BEFORE commit point;
    (3) subprocess SIGKILL IMMEDIATELY AFTER commit point; (4) failure on missing alternate --manifest.
    """
    custom_raw = tmp_path / "custom_extracts_dir"
    custom_manifest = tmp_path / "alt_manifests" / "custom_pin.json"

    # Publish Gen A ($500,000) to custom non-canonical paths
    man_a = hydrate_all(
        raw_dir=custom_raw,
        manifest_path=custom_manifest,
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(mutate_first_nih_title="CUSTOM A", override_first_nih_amount=500000.0),
    )
    sha_a = man_a["sources"][0]["sha256"]
    assert _run_fresh_verify_subprocess(custom_raw, custom_manifest).returncode == 0

    # 1. Missing alternate manifest MUST still fail closed (no silent fallback)
    missing_alt = tmp_path / "alt_manifests" / "does_not_exist.json"
    res_missing = _run_fresh_verify_subprocess(custom_raw, missing_alt)
    assert res_missing.returncode != 0
    assert "Manifest not found" in (res_missing.stderr + res_missing.stdout)

    # 2. Pause BOTH verify_raw_sources and build_warehouse readers after resolving A; complete re-pin A -> B ($575,000)
    verify_resolved = threading.Event()
    build_resolved = threading.Event()
    release_readers = threading.Event()
    reader_out: dict[str, object] = {}

    def paused_custom_verify() -> None:
        try:
            def hook(snap) -> None:
                reader_out["verify_gen"] = snap.generation_id
                verify_resolved.set()
                assert release_readers.wait(timeout=15.0)

            res = verify_raw_sources(raw_dir=custom_raw, manifest_path=custom_manifest, on_resolved_snapshot=hook)
            reader_out["verify_sha"] = res["sources"][0]["sha256"]
        except BaseException as exc:  # pragma: no cover
            reader_out["verify_err"] = exc

    def paused_custom_build() -> None:
        try:
            def hook(snap) -> None:
                reader_out["build_gen"] = snap.generation_id
                build_resolved.set()
                assert release_readers.wait(timeout=15.0)

            conn, m_seen = build_warehouse(
                raw_dir=custom_raw,
                manifest_path=custom_manifest,
                db_path=tmp_path / "custom_reader_a.duckdb",
                on_resolved_snapshot=hook,
            )
            try:
                amt = conn.execute(
                    "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
                ).fetchone()[0]
                reader_out["build_sha"] = m_seen["sources"][0]["sha256"]
                reader_out["build_amt"] = float(amt)
            finally:
                conn.close()
        except BaseException as exc:  # pragma: no cover
            reader_out["build_err"] = exc

    tv = threading.Thread(target=paused_custom_verify)
    tb = threading.Thread(target=paused_custom_build)
    tv.start()
    tb.start()
    assert verify_resolved.wait(timeout=10.0)
    assert build_resolved.wait(timeout=10.0)

    # Re-pin custom paths A -> B ($575,000) while readers are paused on A
    man_b = hydrate_all(
        raw_dir=custom_raw,
        manifest_path=custom_manifest,
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(mutate_first_nih_title="CUSTOM B", override_first_nih_amount=575000.0),
    )
    sha_b = man_b["sources"][0]["sha256"]
    assert sha_b != sha_a

    # Release paused readers -> BOTH must finish cleanly with complete Gen A!
    release_readers.set()
    tv.join(timeout=15.0)
    tb.join(timeout=15.0)
    assert "verify_err" not in reader_out, f"Custom verify reader failed: {reader_out.get('verify_err')}"
    assert "build_err" not in reader_out, f"Custom build reader failed: {reader_out.get('build_err')}"
    assert reader_out["verify_sha"] == sha_a
    assert reader_out["build_sha"] == sha_a
    assert reader_out["build_amt"] == 500000.0

    # Fresh reader MUST see complete Gen B
    res_b = _run_fresh_verify_subprocess(custom_raw, custom_manifest)
    assert res_b.returncode == 0, res_b.stderr
    assert verify_raw_sources(raw_dir=custom_raw, manifest_path=custom_manifest)["sources"][0]["sha256"] == sha_b

    # 3 & 4. Subprocess SIGKILL on BOTH sides of the custom-path commit point (B -> C at $625,000)
    def run_sigkill_custom(kill_step: str) -> subprocess.CompletedProcess[str]:
        script = tmp_path / f"kill_custom_{kill_step}.py"
        script.write_text(
            f"""
import os, signal
from pathlib import Path
from federal_grant_audit.hydrate import hydrate_all
from federal_grant_audit.sources import INSTITUTIONS, NIH_REPORTER_ENDPOINT, USASPENDING_COUNT_ENDPOINT, USASPENDING_ENDPOINT, USASPENDING_EXPECTED_AGENCY, USASPENDING_EXPECTED_SUB_AGENCY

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
        amt = 625000.0 if (idx == 1 and fy == 2022) else 500000.0
        title = "CUSTOM C" if (idx == 1 and fy == 2022) else f"Study {{inst.slug}} FY{{fy}}"
        return {{"results": [{{
            "appl_id": idx * 10000 + fy, "core_project_num": f"R01TST{{idx:05d}}",
            "project_num": f"5R01TST{{idx:05d}}-01", "activity_code": "R01", "fiscal_year": fy,
            "award_amount": amt, "direct_cost_amt": round(amt * 0.666666, 2), "indirect_cost_amt": round(amt - round(amt * 0.666666, 2), 2),
            "organization": {{"org_name": inst.nih_org_name, "primary_uei": inst.uei, "dept_type": "MEDICINE"}},
            "agency_ic_admin": {{"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI"}},
            "agency_ic_fundings": [{{"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI", "fy": fy, "total_cost": amt}}],
            "project_title": title,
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

def hook(step):
    if step == {kill_step!r}:
        os.kill(os.getpid(), signal.SIGKILL)

hydrate_all(raw_dir=Path({str(custom_raw)!r}), manifest_path=Path({str(custom_manifest)!r}), write_manifest=True, post_fn=post_fn, on_promote_step=hook)
""",
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC_ROOT)
        return subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True)

    # 3. SIGKILL BEFORE commit point -> fresh reader MUST still see complete Gen B ($575,000)!
    k_before = run_sigkill_custom("before_activation_switch")
    assert k_before.returncode == -signal.SIGKILL
    res_after_before = _run_fresh_verify_subprocess(custom_raw, custom_manifest)
    assert res_after_before.returncode == 0, res_after_before.stderr
    assert verify_raw_sources(raw_dir=custom_raw, manifest_path=custom_manifest)["sources"][0]["sha256"] == sha_b

    # 4. SIGKILL IMMEDIATELY AFTER commit point -> fresh reader MUST see complete Gen C ($625,000)!
    k_after = run_sigkill_custom("after_activation_switch")
    assert k_after.returncode == -signal.SIGKILL
    res_after_after = _run_fresh_verify_subprocess(custom_raw, custom_manifest)
    assert res_after_after.returncode == 0, res_after_after.stderr
    man_c_seen = verify_raw_sources(raw_dir=custom_raw, manifest_path=custom_manifest)
    assert man_c_seen["sources"][0]["sha256"] != sha_b
    conn_c, _ = build_warehouse(raw_dir=custom_raw, manifest_path=custom_manifest, db_path=tmp_path / "custom_c.duckdb")
    try:
        amt_c = conn_c.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_c) == 625000.0
    finally:
        conn_c.close()


def test_usaspending_cross_institution_gid_collision_rejected_and_conserved(tmp_path: Path) -> None:
    """P1-1 regression: two USASpending rows in different institutions with distinct UEIs & Award IDs sharing
    the same generated_internal_id ($1M each) MUST fail closed before pipeline export and NEVER silently drop $1M.
    """
    base_post = _make_mock_api_post_fn()
    inst_by_uei = {i.uei: i for i in INSTITUTIONS}

    def colliding_post(url: str, payload: dict):
        data, http_date = base_post(url, payload)
        if url == USASPENDING_ENDPOINT:
            uei = payload["filters"]["recipient_search_text"][0]
            inst = inst_by_uei[uei]
            if inst.slug in ("umich", "ucsf") and payload["filters"]["time_period"][0]["start_date"] == "2021-10-01":
                data["results"][0]["generated_internal_id"] = "ASST_NON_SHARED_COLLISION_075"
        return data, http_date

    # 1. hydrate_all MUST fail closed during candidate verification on cross-extract collision
    with pytest.raises(ManifestError, match="Cross-extract USASpending generated_internal_id collision"):
        hydrate_all(
            raw_dir=tmp_path / "hyd_collide" / "raw",
            manifest_path=tmp_path / "hyd_collide" / "source_manifest.json",
            write_manifest=True,
            post_fn=colliding_post,
        )

    # 2. Full-pipeline regression on cleanly re-hashed standalone extracts with cross-institution collision
    clean_raw = tmp_path / "clean" / "raw"
    clean_man = tmp_path / "clean" / "source_manifest.json"
    hydrate_all(raw_dir=clean_raw, manifest_path=clean_man, write_manifest=True, post_fn=base_post)

    collide_raw = tmp_path / "pipe_collide" / "raw"
    shutil.copytree(resolve_active_snapshot(clean_raw, clean_man).raw_dir, collide_raw)
    collide_man = tmp_path / "pipe_collide" / "source_manifest.json"
    m = json.loads(clean_man.read_text(encoding="utf-8"))

    for slug in ("umich", "ucsf"):
        entry = next(s for s in m["sources"] if s["source_id"] == f"usaspending_{slug}")
        p = collide_raw / entry["relative_path"]
        lines = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
        # Distinct UEI and distinct Award ID, same generated_internal_id, $1,000,000 each
        lines[0]["generated_internal_id"] = "ASST_NON_SHARED_COLLISION_075"
        lines[0]["Award Amount"] = 1000000.0
        p.write_text("\n".join(json.dumps(r, sort_keys=True) for r in lines) + "\n", encoding="utf-8")
        entry["sha256"] = sha256_file(p)
        entry["byte_size"] = p.stat().st_size
    collide_man.write_text(json.dumps(m, indent=2) + "\n", encoding="utf-8")

    artifacts_out = tmp_path / "pipe_collide" / "artifacts"
    with pytest.raises(ManifestError, match="Cross-extract USASpending generated_internal_id collision"):
        run_pipeline(
            raw_dir=collide_raw,
            manifest_path=collide_man,
            db_path=tmp_path / "pipe_collide" / "audit.duckdb",
            artifacts_dir=artifacts_out,
        )
    # No report/JSON/CSV/XLSX may be exported when collision occurs
    assert not (artifacts_out / "AUDIT_REPORT.md").exists()
    assert not (artifacts_out / "audit_summary.json").exists()

    # 3. SQL conservation gate defense-in-depth: even if a duplicate generated_internal_id reached raw_usaspending_awards,
    #    usaspending_conflicting_or_unkeyed_rows accounts for the $1,000,000 and fails the SQL control!
    conn, _ = build_warehouse(raw_dir=clean_raw, manifest_path=clean_man, db_path=tmp_path / "sql_collide.duckdb")
    try:
        umich_gid = conn.execute(
            "SELECT generated_internal_id FROM raw_usaspending_awards WHERE source_institution_slug = 'umich' AND award_amount = 1000000.0 LIMIT 1"
        ).fetchone()[0]
        ucsf = [i for i in INSTITUTIONS if i.slug == "ucsf"][0]
        conn.execute(
            """
            INSERT INTO raw_usaspending_awards VALUES (
                'usaspending_ucsf', 'ucsf', ?, ?, TRUE, ?, 'R01COLLIDE9', 'GRANT', ?,
                DATE '2022-01-01', DATE '2026-12-31', 1000000.0, 250000.0,
                ?, ?, 'Injected cross-institution GID collision'
            )
            """,
            [ucsf.uei, ucsf.uei, umich_gid, ucsf.display_name, USASPENDING_EXPECTED_AGENCY, USASPENDING_EXPECTED_SUB_AGENCY],
        )
        # Re-materialize stg_usaspending_awards and usaspending_conflicting_or_unkeyed_rows and check SQL control
        conn.execute("DROP TABLE stg_usaspending_awards")
        conn.execute(
            """
            CREATE TABLE stg_usaspending_awards AS
            WITH base AS (
                SELECT source_id, row_recipient_uei AS recipient_uei, source_institution_slug AS institution_slug,
                       UPPER(TRIM(COALESCE(award_id, ''))) AS fain, generated_internal_id,
                       COALESCE(NULLIF(TRIM(award_type), ''), 'UNSPECIFIED') AS award_type, recipient_name,
                       start_date, end_date, award_amount, total_outlays,
                       ROW_NUMBER() OVER (PARTITION BY generated_internal_id ORDER BY source_id, award_id, award_amount) AS gid_rn
                FROM raw_usaspending_awards WHERE uei_matches_cohort
            ),
            dedup_gid AS (SELECT * FROM base WHERE gid_rn = 1 AND fain <> '')
            SELECT recipient_uei, institution_slug, fain, COUNT(*) AS n_usa_award_rows,
                   MIN(generated_internal_id) AS generated_internal_id, MIN(award_type) AS award_type,
                   ANY_VALUE(recipient_name) AS recipient_name, MIN(start_date) AS usa_start_date,
                   MAX(end_date) AS usa_end_date, ROUND(COALESCE(SUM(COALESCE(award_amount, 0.0)), 0.0), 2) AS usa_award_amount,
                   CASE WHEN COUNT(total_outlays) > 0 THEN ROUND(SUM(total_outlays), 2) ELSE NULL END AS usa_total_outlays,
                   (COUNT(total_outlays) > 0) AS outlay_reported_flag, 'FY2022_PLUS_CLEAN' AS award_cohort_period
            FROM dedup_gid GROUP BY recipient_uei, institution_slug, fain
            """
        )
        conn.execute("DROP TABLE usaspending_conflicting_or_unkeyed_rows")
        conn.execute(
            """
            CREATE TABLE usaspending_conflicting_or_unkeyed_rows AS
            WITH base AS (
                SELECT source_id, source_institution_slug AS institution_slug, row_recipient_uei AS recipient_uei,
                       UPPER(TRIM(COALESCE(award_id, ''))) AS fain, generated_internal_id, award_type,
                       ROUND(COALESCE(award_amount, 0.0), 2) AS award_amount,
                       ROW_NUMBER() OVER (PARTITION BY generated_internal_id ORDER BY source_id, award_id, award_amount) AS gid_rn
                FROM raw_usaspending_awards WHERE uei_matches_cohort
            )
            SELECT source_id, institution_slug, recipient_uei, fain, generated_internal_id, award_type, award_amount,
                   CASE WHEN gid_rn > 1 THEN 'Conflicting duplicate generated_internal_id' ELSE 'Blank FAIN' END AS exclusion_reason
            FROM base WHERE gid_rn > 1 OR fain = ''
            """
        )
        tests = {t.name: t for t in run_warehouse_tests(conn)}
        usa_cons = tests["usaspending_raw_to_staged_plus_quarantine_conservation"]
        assert usa_cons.passed is False
        assert "conflicting/unkeyed(1, $1,000,000.00)" in usa_cons.detail
        assert "(diff=$0.00)" in usa_cons.detail
    finally:
        conn.close()


def test_versioned_nih_activity_code_catalog_and_observed_report_labels(tmp_path: Path) -> None:
    """P1-2 regression: versioned NIH catalog routes RZZ to review, excludes N43/blank/N01/N02/OT2,
    admits valid grants/coops, and generates report/JSON/XLSX labels strictly from observed codes.
    """
    # 1. Unit checks against versioned catalog
    for valid_code in ("R01", "U01", "K23", "T32", "F31", "DP2", "C06", "P30", "S10", "UG3", "RM1"):
        assert classify_reporter_instrument_scope(valid_code) == "COMPARABLE_GRANT_OR_COOP_INSTRUMENT"
    for contract_code in ("N01", "N02", "N43", "N44"):
        assert classify_reporter_instrument_scope(contract_code) == "OUT_OF_SCOPE_INSTRUMENT_CONTRACT"
    for ot_code in ("OT1", "OT2", "OT3"):
        assert classify_reporter_instrument_scope(ot_code) == "OUT_OF_SCOPE_INSTRUMENT_OT"
    assert classify_reporter_instrument_scope("") == "OUT_OF_SCOPE_INSTRUMENT_UNKNOWN"
    assert classify_reporter_instrument_scope(None) == "OUT_OF_SCOPE_INSTRUMENT_UNKNOWN"
    assert classify_reporter_instrument_scope("RZZ") == "OUT_OF_SCOPE_INSTRUMENT_UNRECOGNIZED_REVIEW"
    assert classify_reporter_instrument_scope("ZIA") == "OUT_OF_SCOPE_INSTRUMENT_NON_ASSISTANCE"
    assert classify_reporter_instrument_scope("L30") == "OUT_OF_SCOPE_INSTRUMENT_NON_ASSISTANCE"

    # 2. Full pipeline run with RZZ, blank "", N43, and OT2 (NO N01/N02 rows present!)
    ucsf = [i for i in INSTITUTIONS if i.slug == "ucsf"][0]
    extra_rows = [
        {
            "appl_id": 920001,
            "core_project_num": "RZZSYN00001",
            "project_num": "1RZZSYN00001-01",
            "activity_code": "RZZ",
            "fiscal_year": 2022,
            "award_amount": 333000.0,
            "direct_cost_amt": 222000.0,
            "indirect_cost_amt": 111000.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI"},
            "agency_ic_fundings": [{"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI", "fy": 2022, "total_cost": 333000.0}],
            "project_title": "Unrecognized RZZ Code Routed to Review",
        },
        {
            "appl_id": 920002,
            "core_project_num": "75N43022C02",
            "project_num": "75N43022C02-01",
            "activity_code": "N43",
            "fiscal_year": 2022,
            "award_amount": 420000.0,
            "direct_cost_amt": 300000.0,
            "indirect_cost_amt": 120000.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "AI", "abbreviation": "NIAID", "name": "NIAID"},
            "agency_ic_fundings": [{"code": "AI", "abbreviation": "NIAID", "name": "NIAID", "fy": 2022, "total_cost": 420000.0}],
            "project_title": "SBIR N43 Contract Observed Alone",
        },
        {
            "appl_id": 920003,
            "core_project_num": "R01BLK00002",
            "project_num": "1R01BLK00002-01",
            "activity_code": "",
            "fiscal_year": 2022,
            "award_amount": 190000.0,
            "direct_cost_amt": 130000.0,
            "indirect_cost_amt": 60000.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI"},
            "agency_ic_fundings": [{"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI", "fy": 2022, "total_cost": 190000.0}],
            "project_title": "Blank Activity Code Excluded",
        },
        {
            "appl_id": 920004,
            "core_project_num": "OT2SYN00001",
            "project_num": "1OT2SYN00001-01",
            "activity_code": "OT2",
            "fiscal_year": 2022,
            "award_amount": 210000.0,
            "direct_cost_amt": 150000.0,
            "indirect_cost_amt": 60000.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "OD", "abbreviation": "OD", "name": "OD"},
            "agency_ic_fundings": [{"code": "OD", "abbreviation": "OD", "name": "OD", "fy": 2022, "total_cost": 210000.0}],
            "project_title": "OT2 Other Transaction",
        },
    ]
    raw_dir = tmp_path / "cat_test" / "raw"
    manifest_path = tmp_path / "cat_test" / "source_manifest.json"
    art_dir = tmp_path / "cat_test" / "artifacts"
    hydrate_all(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(extra_nih_rows_by_slug={"ucsf": extra_rows}),
    )
    summary = run_pipeline(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        db_path=tmp_path / "cat_test" / "cat.duckdb",
        artifacts_dir=art_dir,
    )
    assert summary["warehouse_scale"]["sql_tests_passed"] == summary["warehouse_scale"]["sql_tests_total"] == 13
    excl = summary["comparison_scope_exclusions"]
    assert excl["activity_code_catalog_source"] == NIH_ACTIVITY_CODE_CATALOG_SOURCE
    assert excl["observed_contract_codes"] == ["N43"]
    assert excl["observed_ot_codes"] == ["OT2"]
    assert excl["observed_other_instrument_codes"] == ["RZZ", "UNKNOWN"]
    assert excl["excluded_contract_keys"] == 1
    assert excl["excluded_contract_obligations_usd"] == 420000.0
    assert excl["excluded_ot_keys"] == 1
    assert excl["excluded_ot_obligations_usd"] == 210000.0
    assert excl["excluded_other_instrument_keys"] == 2
    assert excl["excluded_other_instrument_obligations_usd"] == 523000.0
    assert excl["excluded_instrument_keys"] == 4
    assert excl["excluded_instrument_obligations_usd"] == 1153000.0

    # Report and workbook labels MUST reflect observed N43 / OT2 / RZZ / UNKNOWN and NOT mislabel N43 as N01/N02!
    report_md = (art_dir / "AUDIT_REPORT.md").read_text(encoding="utf-8")
    assert "`1` `N43` contracts = `$420,000.00`" in report_md
    assert "`1` `OT2` Other Transactions = `$210,000.00`" in report_md
    assert "`2` `RZZ`/`UNKNOWN` non-assistance/unrecognized review = `$523,000.00`" in report_md
    assert "N01" not in report_md and "N02" not in report_md
    assert "N01" not in summary["data_scope_note"] and "N02" not in summary["data_scope_note"]

    wb = openpyxl.load_workbook(art_dir / "federal_grant_audit_workpaper.xlsx", data_only=False)
    row3_label = str(wb["Executive_TieOut_Summary"]["A3"].value)
    assert "N43 Contracts" in row3_label
    assert "RZZ/UNKNOWN" in row3_label
    assert "N01" not in row3_label and "N02" not in row3_label


def _spawn_custom_sigkill_repin(
    tmp_path: Path,
    *,
    tag: str,
    custom_raw: Path,
    custom_manifest: Path,
    new_first_amount: float,
    new_title: str,
    kill_step: str,
) -> subprocess.CompletedProcess[str]:
    """Spawn an isolated subprocess performing a custom-path re-pin that SIGKILLs itself at `kill_step`."""
    script = tmp_path / f"sigkill_{tag}_{kill_step}.py"
    script.write_text(
        f"""
import os, signal
from pathlib import Path
from federal_grant_audit.hydrate import hydrate_all
from federal_grant_audit.sources import (
    INSTITUTIONS,
    NIH_REPORTER_ENDPOINT,
    USASPENDING_COUNT_ENDPOINT,
    USASPENDING_ENDPOINT,
    USASPENDING_EXPECTED_AGENCY,
    USASPENDING_EXPECTED_SUB_AGENCY,
)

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
        amt = {new_first_amount!r} if (idx == 1 and fy == 2022) else 500000.0
        title = {new_title!r} if (idx == 1 and fy == 2022) else f"Study {{inst.slug}} FY{{fy}}"
        return {{"results": [{{
            "appl_id": idx * 10000 + fy,
            "core_project_num": f"R01TST{{idx:05d}}",
            "project_num": f"5R01TST{{idx:05d}}-01",
            "activity_code": "R01",
            "fiscal_year": fy,
            "award_amount": amt,
            "direct_cost_amt": round(amt * 0.666666, 2),
            "indirect_cost_amt": round(amt - round(amt * 0.666666, 2), 2),
            "organization": {{"org_name": inst.nih_org_name, "primary_uei": inst.uei, "dept_type": "MEDICINE"}},
            "agency_ic_admin": {{"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI"}},
            "agency_ic_fundings": [{{"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI", "fy": fy, "total_cost": amt}}],
            "project_title": title,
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

def hook(step):
    if step == {kill_step!r}:
        os.kill(os.getpid(), signal.SIGKILL)

hydrate_all(
    raw_dir=Path({str(custom_raw)!r}),
    manifest_path=Path({str(custom_manifest)!r}),
    write_manifest=True,
    post_fn=post_fn,
    on_promote_step=hook,
)
""",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_ROOT)
    return subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True)


def test_custom_path_post_restore_repin_sigkill_after_current_switch(tmp_path: Path) -> None:
    """P0 Schedule 1: standalone custom --manifest + missing extracts -> default hydrate restore ->
    re-pin with changed amount ($500k -> $615k) killed BEFORE and IMMEDIATELY AFTER `current` switch.
    Fresh verify/build MUST resolve complete Gen A before commit and complete Gen B after commit with zero repair.
    """
    # Seed a standalone Gen A ($500,000) manifest copy with NO extracts installed at custom_raw
    seed_root = tmp_path / "seed_a"
    post_a = _make_mock_api_post_fn(mutate_first_nih_title="RESTORE GEN A", override_first_nih_amount=500000.0)
    hydrate_all(raw_dir=seed_root / "raw", manifest_path=seed_root / "source_manifest.json", write_manifest=True, post_fn=post_a)
    seed_snap = resolve_active_snapshot(seed_root / "raw", seed_root / "source_manifest.json")

    custom_raw = tmp_path / "restored_extracts"
    custom_manifest = tmp_path / "alt_meta" / "restored_pin.json"
    custom_manifest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(seed_snap.manifest_path, custom_manifest)
    gen_a_sha = json.loads(custom_manifest.read_text(encoding="utf-8"))["sources"][0]["sha256"]
    assert not custom_raw.exists()
    assert custom_manifest.is_file() and not custom_manifest.is_symlink()

    # 1. Default hydrate restores matching Gen A extracts; fresh CLI verify passes
    hydrate_all(raw_dir=custom_raw, manifest_path=custom_manifest, write_manifest=False, post_fn=post_a)
    assert custom_manifest.is_file() and not custom_manifest.is_symlink()
    res_restored = _run_fresh_verify_subprocess(custom_raw, custom_manifest)
    assert res_restored.returncode == 0, res_restored.stderr

    # 2. SIGKILL BEFORE `current` switch during re-pin to Gen B ($615,000) -> fresh reader gets complete Gen A ($500k)
    k_before = _spawn_custom_sigkill_repin(
        tmp_path,
        tag="post_restore",
        custom_raw=custom_raw,
        custom_manifest=custom_manifest,
        new_first_amount=615000.0,
        new_title="RESTORE REPIN GEN B",
        kill_step="before_activation_switch",
    )
    assert k_before.returncode == -signal.SIGKILL
    res_before = _run_fresh_verify_subprocess(custom_raw, custom_manifest)
    assert res_before.returncode == 0, res_before.stderr
    conn_a, man_a_seen = build_warehouse(raw_dir=custom_raw, manifest_path=custom_manifest, db_path=tmp_path / "post_restore_a.duckdb")
    try:
        assert man_a_seen["sources"][0]["sha256"] == gen_a_sha
        amt_a = conn_a.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_a) == 500000.0
    finally:
        conn_a.close()

    # 3. SIGKILL IMMEDIATELY AFTER `current` switch (before compatibility path updates) -> fresh reader gets complete Gen B ($615k)!
    # Re-create the exact post-restore starting state (standalone manifest + symlinked raw) to exercise the exact transition!
    custom_raw2 = tmp_path / "restored_extracts_2"
    custom_manifest2 = tmp_path / "alt_meta2" / "restored_pin_2.json"
    custom_manifest2.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(seed_snap.manifest_path, custom_manifest2)
    hydrate_all(raw_dir=custom_raw2, manifest_path=custom_manifest2, write_manifest=False, post_fn=post_a)
    assert custom_manifest2.is_file() and not custom_manifest2.is_symlink()

    k_after = _spawn_custom_sigkill_repin(
        tmp_path,
        tag="post_restore_2",
        custom_raw=custom_raw2,
        custom_manifest=custom_manifest2,
        new_first_amount=615000.0,
        new_title="RESTORE REPIN GEN B",
        kill_step="after_current_switch",
    )
    assert k_after.returncode == -signal.SIGKILL

    # Fresh verify AND fresh build_warehouse MUST immediately succeed with complete Gen B ($615,000), zero repair needed!
    res_after = _run_fresh_verify_subprocess(custom_raw2, custom_manifest2)
    assert res_after.returncode == 0, res_after.stderr
    conn_b, man_b_seen = build_warehouse(raw_dir=custom_raw2, manifest_path=custom_manifest2, db_path=tmp_path / "post_restore_b.duckdb")
    try:
        assert man_b_seen["sources"][0]["sha256"] != gen_a_sha
        amt_b = conn_b.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_b) == 615000.0
    finally:
        conn_b.close()

    # Unrelated missing alternate manifest MUST still fail closed
    res_missing = _run_fresh_verify_subprocess(custom_raw2, tmp_path / "alt_meta2" / "unrelated_missing.json")
    assert res_missing.returncode != 0
    assert "Manifest not found" in (res_missing.stderr + res_missing.stdout)


def test_custom_path_standalone_legacy_raw_rename_sigkill_stays_verifiable(tmp_path: Path) -> None:
    """P0 Schedule 2: standalone custom raw directory + manifest -> SIGKILL right after legacy raw dir
    is renamed and BEFORE replacement symlink is created. Both a paused reader on Gen A AND a fresh CLI
    verify/build MUST resolve complete Gen A ($500k) without another hydrate to repair; missing unrelated
    alternate manifest still fails closed; completing the re-pin exposes Gen B ($640k).
    """
    seed_root = tmp_path / "seed_standalone"
    post_a = _make_mock_api_post_fn(mutate_first_nih_title="STANDALONE A", override_first_nih_amount=500000.0)
    hydrate_all(raw_dir=seed_root / "raw", manifest_path=seed_root / "source_manifest.json", write_manifest=True, post_fn=post_a)
    seed_snap = resolve_active_snapshot(seed_root / "raw", seed_root / "source_manifest.json")

    custom_raw = tmp_path / "standalone_raw_dir"
    custom_manifest = tmp_path / "standalone_meta" / "standalone_pin.json"
    custom_manifest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(seed_snap.raw_dir, custom_raw)
    shutil.copy2(seed_snap.manifest_path, custom_manifest)
    assert custom_raw.is_dir() and not custom_raw.is_symlink()
    assert custom_manifest.is_file() and not custom_manifest.is_symlink()
    gen_a_sha = json.loads(custom_manifest.read_text(encoding="utf-8"))["sources"][0]["sha256"]
    assert _run_fresh_verify_subprocess(custom_raw, custom_manifest).returncode == 0

    # Start a reader already pinned to Gen A (paused after verification) to prove it finishes with Gen A!
    reader_verified = threading.Event()
    release_reader = threading.Event()
    reader_out: dict[str, object] = {}

    def run_pinned_reader() -> None:
        try:
            def hook(snap, m_seen) -> None:
                reader_out["verified_sha"] = m_seen["sources"][0]["sha256"]
                reader_verified.set()
                assert release_reader.wait(timeout=15.0)

            conn, m_ret = build_warehouse(
                raw_dir=custom_raw,
                manifest_path=custom_manifest,
                db_path=tmp_path / "standalone_paused_a.duckdb",
                on_verified_snapshot=hook,
            )
            try:
                amt = conn.execute(
                    "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
                ).fetchone()[0]
                reader_out["returned_sha"] = m_ret["sources"][0]["sha256"]
                reader_out["amt"] = float(amt)
            finally:
                conn.close()
        except BaseException as exc:  # pragma: no cover
            reader_out["error"] = exc

    tr = threading.Thread(target=run_pinned_reader)
    tr.start()
    assert reader_verified.wait(timeout=10.0)

    # SIGKILL right after legacy custom_raw directory is renamed and BEFORE replacement symlink is created!
    k_rename = _spawn_custom_sigkill_repin(
        tmp_path,
        tag="standalone_rename",
        custom_raw=custom_raw,
        custom_manifest=custom_manifest,
        new_first_amount=640000.0,
        new_title="STANDALONE B",
        kill_step="after_retire_legacy_raw",
    )
    assert k_rename.returncode == -signal.SIGKILL
    # Confirm we hit the EXACT filesystem boundary: custom_raw path does not exist on disk!
    assert not custom_raw.exists() and not custom_raw.is_symlink()

    # 1. Paused reader already pinned to Gen A MUST still finish cleanly with Gen A ($500,000)!
    release_reader.set()
    tr.join(timeout=15.0)
    assert "error" not in reader_out, f"Pinned reader failed: {reader_out.get('error')}"
    assert reader_out["returned_sha"] == gen_a_sha
    assert reader_out["amt"] == 500000.0

    # 2. Fresh CLI verify AND fresh build_warehouse MUST immediately resolve complete Gen A ($500,000) with ZERO repair!
    res_fresh = _run_fresh_verify_subprocess(custom_raw, custom_manifest)
    assert res_fresh.returncode == 0, res_fresh.stderr
    conn_fresh_a, man_fresh_a = build_warehouse(
        raw_dir=custom_raw,
        manifest_path=custom_manifest,
        db_path=tmp_path / "standalone_fresh_a.duckdb",
    )
    try:
        assert man_fresh_a["sources"][0]["sha256"] == gen_a_sha
        amt_a = conn_fresh_a.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_a) == 500000.0
    finally:
        conn_fresh_a.close()

    # 3. Missing unrelated alternate manifest still fails closed
    res_missing = _run_fresh_verify_subprocess(custom_raw, tmp_path / "standalone_meta" / "missing_other.json")
    assert res_missing.returncode != 0
    assert "Manifest not found" in (res_missing.stderr + res_missing.stdout)

    # 4. Completing the re-pin to Gen B ($640,000) repairs compatibility symlink and exposes complete Gen B
    post_b = _make_mock_api_post_fn(mutate_first_nih_title="STANDALONE B", override_first_nih_amount=640000.0)
    man_b = hydrate_all(raw_dir=custom_raw, manifest_path=custom_manifest, write_manifest=True, post_fn=post_b)
    assert custom_raw.is_symlink()
    assert _run_fresh_verify_subprocess(custom_raw, custom_manifest).returncode == 0
    conn_b, man_b_seen = build_warehouse(raw_dir=custom_raw, manifest_path=custom_manifest, db_path=tmp_path / "standalone_b.duckdb")
    try:
        assert man_b_seen["sources"][0]["sha256"] == man_b["sources"][0]["sha256"]
        assert man_b_seen["sources"][0]["sha256"] != gen_a_sha
        amt_b = conn_b.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_b) == 640000.0
    finally:
        conn_b.close()


def test_first_canonical_migration_reader_paused_between_raw_fd_and_manifest_read(tmp_path: Path) -> None:
    """P1-1 regression: on a valid legacy canonical layout with NO snapshots/current, pause readers AFTER
    opening legacy raw_dir_fd and BEFORE reading manifest bytes; complete first canonical re-pin A ($500k) ->
    B ($575k); resume readers. Both verify and build_warehouse MUST detect the transition, retry coherently,
    and complete with matching Gen B manifest and $575k extract data (zero verification failure).
    """
    data_dir = tmp_path / "data"
    raw_dir = data_dir / "raw"
    manifest_path = data_dir / "source_manifest.json"
    prov_path = data_dir / "PROVENANCE.md"
    snapshots_dir = data_dir / SNAPSHOTS_DIR_NAME

    seed_root = tmp_path / "seed_legacy_p1"
    hydrate_all(
        raw_dir=seed_root / "raw",
        manifest_path=seed_root / "source_manifest.json",
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(mutate_first_nih_title="LEGACY P1 A", override_first_nih_amount=500000.0),
    )
    seed_snap = resolve_active_snapshot(seed_root / "raw", seed_root / "source_manifest.json")
    shutil.copytree(seed_snap.raw_dir, raw_dir)
    shutil.copy2(seed_snap.manifest_path, manifest_path)
    shutil.copy2(seed_snap.provenance_path, prov_path)
    assert raw_dir.is_dir() and not raw_dir.is_symlink()
    assert not snapshots_dir.exists()
    gen_a_sha = json.loads(manifest_path.read_text(encoding="utf-8"))["sources"][0]["sha256"]

    verify_fd_opened = threading.Event()
    build_fd_opened = threading.Event()
    release_readers = threading.Event()
    outcomes: dict[str, object] = {}

    def paused_verify() -> None:
        try:
            def hook(snap) -> None:
                outcomes["verify_initial_gen"] = snap.generation_id
                verify_fd_opened.set()
                assert release_readers.wait(timeout=15.0)

            m = verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path, on_after_raw_fd_open=hook)
            outcomes["verify_sha"] = m["sources"][0]["sha256"]
        except BaseException as exc:  # pragma: no cover
            outcomes["verify_err"] = exc

    def paused_build() -> None:
        try:
            def hook(snap) -> None:
                outcomes["build_initial_gen"] = snap.generation_id
                build_fd_opened.set()
                assert release_readers.wait(timeout=15.0)

            conn, m = build_warehouse(
                raw_dir=raw_dir,
                manifest_path=manifest_path,
                db_path=tmp_path / "p1_retry_build.duckdb",
                on_after_raw_fd_open=hook,
            )
            try:
                amt = conn.execute(
                    "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
                ).fetchone()[0]
                tot = conn.execute(
                    "SELECT ROUND(SUM(nih_fy22_25_award_amount), 2) FROM mart_grant_reconciliation"
                ).fetchone()[0]
                outcomes["build_sha"] = m["sources"][0]["sha256"]
                outcomes["build_amt"] = float(amt)
                outcomes["build_tot"] = float(tot)
            finally:
                conn.close()
        except BaseException as exc:  # pragma: no cover
            outcomes["build_err"] = exc

    tv = threading.Thread(target=paused_verify)
    tb = threading.Thread(target=paused_build)
    tv.start()
    tb.start()
    assert verify_fd_opened.wait(timeout=10.0)
    assert build_fd_opened.wait(timeout=10.0)
    assert outcomes["verify_initial_gen"] is None
    assert outcomes["build_initial_gen"] is None

    # Complete first canonical re-pin A ($500,000) -> B ($575,000) while BOTH readers hold legacy raw_dir_fd
    man_b = hydrate_all(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(mutate_first_nih_title="CANONICAL P1 B", override_first_nih_amount=575000.0),
    )
    gen_b_sha = man_b["sources"][0]["sha256"]
    assert gen_b_sha != gen_a_sha

    # Release readers -> BOTH must detect transition, retry coherently, and match Gen B ($575,000)!
    release_readers.set()
    tv.join(timeout=15.0)
    tb.join(timeout=15.0)
    assert "verify_err" not in outcomes, f"Paused verify failed: {outcomes.get('verify_err')}"
    assert "build_err" not in outcomes, f"Paused build failed: {outcomes.get('build_err')}"
    assert outcomes["verify_sha"] == gen_b_sha
    assert outcomes["build_sha"] == gen_b_sha
    assert outcomes["build_amt"] == 575000.0
    assert outcomes["build_tot"] == 12075000.0

    # Fresh build also sees Gen B ($575,000)
    conn_fresh, m_fresh = build_warehouse(raw_dir=raw_dir, manifest_path=manifest_path, db_path=tmp_path / "p1_fresh.duckdb")
    try:
        assert m_fresh["sources"][0]["sha256"] == gen_b_sha
        amt_f = conn_fresh.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_f) == 575000.0
    finally:
        conn_fresh.close()


def test_r16_grant_reaches_comparable_cohort_and_catalog_coverage(tmp_path: Path) -> None:
    """P1-2 regression: full source-backed NIH catalog (226 Grant/Cooperative Agreement source entries minus 1
    intramural-only SI2 override = 225 extramural-eligible codes verified against grants.nih.gov/funding/activity-codes)
    admits NIH-funded R16 ($500,000) into the comparable cohort while keeping RZZ in unrecognized review and N43/FI2 excluded.
    """
    assert NIH_CATALOG_SOURCE_GRANT_COOP_COUNT == 226
    assert NIH_INTRAMURAL_ONLY_GRANT_OVERRIDES == frozenset({"SI2"})
    assert len(NIH_GRANT_ACTIVITY_CODES) == 136
    assert len(NIH_COOP_AGREEMENT_ACTIVITY_CODES) == 89
    assert len(NIH_ELIGIBLE_GRANT_COOP_ACTIVITY_CODES) == 225
    assert "R16" in NIH_GRANT_ACTIVITY_CODES
    assert "SI2" not in NIH_ELIGIBLE_GRANT_COOP_ACTIVITY_CODES
    assert "RZZ" not in NIH_ELIGIBLE_GRANT_COOP_ACTIVITY_CODES
    assert classify_reporter_instrument_scope("R16") == "COMPARABLE_GRANT_OR_COOP_INSTRUMENT"
    assert classify_reporter_instrument_scope("FI2") == "OUT_OF_SCOPE_INSTRUMENT_NON_ASSISTANCE"
    assert classify_reporter_instrument_scope("SI2") == "OUT_OF_SCOPE_INSTRUMENT_NON_ASSISTANCE"
    assert classify_reporter_instrument_scope("RZZ") == "OUT_OF_SCOPE_INSTRUMENT_UNRECOGNIZED_REVIEW"

    ucsf = [i for i in INSTITUTIONS if i.slug == "ucsf"][0]
    extra_rows = [
        {
            "appl_id": 930001,
            "core_project_num": "R16GM150001",
            "project_num": "1R16GM150001-01",
            "activity_code": "R16",
            "fiscal_year": 2022,
            "award_amount": 500000.0,
            "direct_cost_amt": 350000.0,
            "indirect_cost_amt": 150000.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "GM", "abbreviation": "NIGMS", "name": "NIGMS"},
            "agency_ic_fundings": [{"code": "GM", "abbreviation": "NIGMS", "name": "NIGMS", "fy": 2022, "total_cost": 500000.0}],
            "project_title": "NIH Support for Research Excellence (SuRE) R16 Grant",
        },
        {
            "appl_id": 930002,
            "core_project_num": "RZZUNK00002",
            "project_num": "1RZZUNK00002-01",
            "activity_code": "RZZ",
            "fiscal_year": 2022,
            "award_amount": 333000.0,
            "direct_cost_amt": 222000.0,
            "indirect_cost_amt": 111000.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI"},
            "agency_ic_fundings": [{"code": "HL", "abbreviation": "NHLBI", "name": "NHLBI", "fy": 2022, "total_cost": 333000.0}],
            "project_title": "Genuinely Unrecognized RZZ Code",
        },
        {
            "appl_id": 930003,
            "core_project_num": "75N43022C09",
            "project_num": "75N43022C09-01",
            "activity_code": "N43",
            "fiscal_year": 2022,
            "award_amount": 420000.0,
            "direct_cost_amt": 300000.0,
            "indirect_cost_amt": 120000.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "AI", "abbreviation": "NIAID", "name": "NIAID"},
            "agency_ic_fundings": [{"code": "AI", "abbreviation": "NIAID", "name": "NIAID", "fy": 2022, "total_cost": 420000.0}],
            "project_title": "SBIR N43 Contract",
        },
        {
            "appl_id": 930004,
            "core_project_num": "FI2INT00001",
            "project_num": "1FI2INT00001-01",
            "activity_code": "FI2",
            "fiscal_year": 2022,
            "award_amount": 100000.0,
            "direct_cost_amt": 100000.0,
            "indirect_cost_amt": 0.0,
            "organization": {"org_name": ucsf.nih_org_name, "primary_uei": ucsf.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "GM", "abbreviation": "NIGMS", "name": "NIGMS"},
            "agency_ic_fundings": [{"code": "GM", "abbreviation": "NIGMS", "name": "NIGMS", "fy": 2022, "total_cost": 100000.0}],
            "project_title": "Intramural FI2 Other Mechanism",
        },
    ]
    raw_dir = tmp_path / "r16_pipe" / "raw"
    manifest_path = tmp_path / "r16_pipe" / "source_manifest.json"
    art_dir = tmp_path / "r16_pipe" / "artifacts"
    db_path = tmp_path / "r16_pipe" / "r16.duckdb"
    hydrate_all(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(extra_nih_rows_by_slug={"ucsf": extra_rows}),
    )
    summary = run_pipeline(raw_dir=raw_dir, manifest_path=manifest_path, db_path=db_path, artifacts_dir=art_dir)
    assert summary["warehouse_scale"]["sql_tests_passed"] == summary["warehouse_scale"]["sql_tests_total"] == 13

    # R16 ($500,000) MUST enter the comparable NIH cohort ($12,000,000 baseline + $500,000 = $12,500,000; 7 comparable NIH keys)!
    assert summary["reconciliation_totals"]["comparable_nih_keys"] == 7
    assert summary["reconciliation_totals"]["nih_fy22_25_obligations_usd"] == 12500000.0
    excl = summary["comparison_scope_exclusions"]
    assert excl["activity_code_catalog_source_grant_coop_count"] == 226
    assert excl["activity_code_catalog_intramural_overrides"] == ["SI2"]
    assert excl["activity_code_catalog_eligible_count"] == 225
    assert excl["observed_contract_codes"] == ["N43"]
    assert excl["observed_other_instrument_codes"] == ["FI2", "RZZ"]
    assert excl["excluded_instrument_keys"] == 3
    assert excl["excluded_instrument_obligations_usd"] == 853000.0

    # Verify directly in DuckDB that R16GM150001 is in mart_grant_reconciliation and NOT in exclusions
    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        r16_row = conn.execute(
            "SELECT primary_activity_code, nih_fy22_25_award_amount FROM mart_grant_reconciliation WHERE fain = 'R16GM150001'"
        ).fetchone()
        assert r16_row == ("R16", 500000.0)
        assert conn.execute(
            "SELECT COUNT(*) FROM nih_out_of_comparison_scope_awards WHERE fain = 'R16GM150001'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_custom_path_whitespace_rewritten_manifest_repin_sigkill_and_binding_guard(tmp_path: Path) -> None:
    """Seventh-pass P0 regression: standalone alternate --manifest + missing --raw-dir -> default hydrate restores
    Gen A ($500k) -> rewrite ONLY JSON whitespace in standalone manifest (parsed JSON identical, verify passes) ->
    re-pin to Gen B ($575k) killed BEFORE and IMMEDIATELY AFTER `current` switch. Also verifies an already-pinned
    reader finishes against Gen A and that the commit-point invariant guard fails closed if binding is broken.
    """
    seed_root = tmp_path / "seed_ws"
    post_a = _make_mock_api_post_fn(mutate_first_nih_title="WS GEN A", override_first_nih_amount=500000.0)
    hydrate_all(
        raw_dir=seed_root / "raw",
        manifest_path=seed_root / "source_manifest.json",
        write_manifest=True,
        post_fn=post_a,
    )
    seed_snap = resolve_active_snapshot(seed_root / "raw", seed_root / "source_manifest.json")
    orig_manifest_obj = json.loads(seed_snap.manifest_path.read_text(encoding="utf-8"))
    gen_a_source_sha = orig_manifest_obj["sources"][0]["sha256"]

    def setup_post_restore_whitespace_manifest(subdir: str) -> tuple[Path, Path, str]:
        c_raw = tmp_path / subdir / "custom_extracts"
        c_man = tmp_path / subdir / "meta" / "alt_pin.json"
        c_man.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(seed_snap.manifest_path, c_man)
        assert not c_raw.exists()
        # 1. Default hydrate restores matching Gen A extracts
        hydrate_all(raw_dir=c_raw, manifest_path=c_man, write_manifest=False, post_fn=post_a)
        assert c_man.is_file() and not c_man.is_symlink()
        assert _run_fresh_verify_subprocess(c_raw, c_man).returncode == 0

        # 2. Change ONLY JSON whitespace in the standalone manifest (compact single-line + trailing spaces)
        before_bytes = c_man.read_bytes()
        rewritten_text = json.dumps(orig_manifest_obj, separators=(",", ":")) + "   \n"
        c_man.write_text(rewritten_text, encoding="utf-8")
        assert c_man.read_bytes() != before_bytes
        assert json.loads(c_man.read_text(encoding="utf-8")) == orig_manifest_obj
        # Confirm verify still accepts the whitespace-rewritten standalone manifest
        assert _run_fresh_verify_subprocess(c_raw, c_man).returncode == 0
        return c_raw, c_man, sha256_file(c_man)

    # --- Case 1: SIGKILL BEFORE `current` switch -> fresh reader sees complete Gen A ($500k) ---
    raw_before, man_before, man_before_sha = setup_post_restore_whitespace_manifest("ws_before")
    k_before = _spawn_custom_sigkill_repin(
        tmp_path,
        tag="ws_before",
        custom_raw=raw_before,
        custom_manifest=man_before,
        new_first_amount=575000.0,
        new_title="WS GEN B",
        kill_step="before_activation_switch",
    )
    assert k_before.returncode == -signal.SIGKILL
    res_before = _run_fresh_verify_subprocess(raw_before, man_before)
    assert res_before.returncode == 0, res_before.stderr
    assert sha256_file(man_before) == man_before_sha
    conn_a, seen_a = build_warehouse(raw_dir=raw_before, manifest_path=man_before, db_path=tmp_path / "ws_a.duckdb")
    try:
        assert seen_a["sources"][0]["sha256"] == gen_a_source_sha
        amt_a = conn_a.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_a) == 500000.0
    finally:
        conn_a.close()

    # --- Case 2: SIGKILL IMMEDIATELY AFTER `current` switch + concurrent already-pinned Gen A reader ---
    raw_after, man_after, _ = setup_post_restore_whitespace_manifest("ws_after")

    reader_verified = threading.Event()
    release_reader = threading.Event()
    reader_out: dict[str, object] = {}

    def run_pinned_gen_a_reader() -> None:
        try:
            def on_ver(snap, m_seen) -> None:
                reader_out["verified_sha"] = m_seen["sources"][0]["sha256"]
                reader_verified.set()
                assert release_reader.wait(timeout=15.0)

            conn, m_ret = build_warehouse(
                raw_dir=raw_after,
                manifest_path=man_after,
                db_path=tmp_path / "ws_pinned_reader_a.duckdb",
                on_verified_snapshot=on_ver,
            )
            try:
                amt = conn.execute(
                    "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
                ).fetchone()[0]
                reader_out["returned_sha"] = m_ret["sources"][0]["sha256"]
                reader_out["amt"] = float(amt)
            finally:
                conn.close()
        except BaseException as exc:  # pragma: no cover
            reader_out["error"] = exc

    t_reader = threading.Thread(target=run_pinned_gen_a_reader)
    t_reader.start()
    assert reader_verified.wait(timeout=10.0)

    k_after = _spawn_custom_sigkill_repin(
        tmp_path,
        tag="ws_after",
        custom_raw=raw_after,
        custom_manifest=man_after,
        new_first_amount=575000.0,
        new_title="WS GEN B",
        kill_step="after_current_switch",
    )
    assert k_after.returncode == -signal.SIGKILL

    # Fresh CLI verify & build_warehouse MUST immediately see complete Gen B ($575,000) with ZERO byte-size mismatch!
    res_after = _run_fresh_verify_subprocess(raw_after, man_after)
    assert res_after.returncode == 0, res_after.stderr
    conn_b, seen_b = build_warehouse(raw_dir=raw_after, manifest_path=man_after, db_path=tmp_path / "ws_b.duckdb")
    try:
        assert seen_b["sources"][0]["sha256"] != gen_a_source_sha
        amt_b = conn_b.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_b) == 575000.0
    finally:
        conn_b.close()

    # Already-pinned Gen A reader MUST still finish cleanly against Gen A ($500,000)!
    release_reader.set()
    t_reader.join(timeout=15.0)
    assert "error" not in reader_out, f"Pinned Gen A reader failed: {reader_out.get('error')}"
    assert reader_out["returned_sha"] == gen_a_source_sha
    assert reader_out["amt"] == 500000.0

    # --- Case 3: Hard commit-point invariant guard refuses to advance `current` if manifest is unbound ---
    raw_guard, man_guard, _ = setup_post_restore_whitespace_manifest("ws_guard")
    standalone_a_bytes = man_guard.read_bytes()
    post_b = _make_mock_api_post_fn(mutate_first_nih_title="WS GUARD B", override_first_nih_amount=575000.0)

    def unbind_manifest_before_switch(step: str) -> None:
        if step == "before_activation_switch":
            # Simulate out-of-band unbinding of manifest_abs right before `current` switch
            man_guard.unlink()
            man_guard.write_bytes(standalone_a_bytes)

    with pytest.raises(ManifestError, match="not both bound to the commit point"):
        hydrate_all(
            raw_dir=raw_guard,
            manifest_path=man_guard,
            write_manifest=True,
            post_fn=post_b,
            on_promote_step=unbind_manifest_before_switch,
        )
    # Previous Gen A ($500,000) MUST remain untouched and verifiable!
    assert _run_fresh_verify_subprocess(raw_guard, man_guard).returncode == 0
    conn_g, seen_g = build_warehouse(raw_dir=raw_guard, manifest_path=man_guard, db_path=tmp_path / "ws_guard_a.duckdb")
    try:
        assert seen_g["sources"][0]["sha256"] == gen_a_source_sha
        amt_g = conn_g.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_g) == 500000.0
    finally:
        conn_g.close()

    # Missing unrelated alternate manifest still fails closed
    res_missing = _run_fresh_verify_subprocess(raw_after, tmp_path / "ws_after" / "meta" / "missing_unrelated.json")
    assert res_missing.returncode != 0
    assert "Manifest not found" in (res_missing.stderr + res_missing.stdout)


def test_si2_intramural_only_excluded_from_comparable_ledger_and_conserved(tmp_path: Path) -> None:
    """Seventh-pass P1 regression: SI2 is labeled Grant on NIH's detail page but explicitly restricted to
    intramural-only ('No extramural award can be issued using this activity code'). Confirm SI2 ($500,000)
    is excluded into OUT_OF_SCOPE_INSTRUMENT_NON_ASSISTANCE, never enters the comparable NIH ledger, and
    conserves $0.00 across all 13 SQL controls alongside R16 inclusion.
    """
    assert "SI2" in NIH_INTRAMURAL_ONLY_GRANT_OVERRIDES
    assert "SI2" in NIH_NON_ASSISTANCE_OTHER_ACTIVITY_CODES
    assert "SI2" not in NIH_GRANT_ACTIVITY_CODES
    assert "SI2" not in NIH_ELIGIBLE_GRANT_COOP_ACTIVITY_CODES
    assert classify_reporter_instrument_scope("SI2") == "OUT_OF_SCOPE_INSTRUMENT_NON_ASSISTANCE"

    umich = [i for i in INSTITUTIONS if i.slug == "umich"][0]
    extra_rows = [
        {
            "appl_id": 940001,
            "core_project_num": "SI2CA150001",
            "project_num": "1SI2CA150001-01",
            "activity_code": "SI2",
            "fiscal_year": 2022,
            "award_amount": 500000.0,
            "direct_cost_amt": 500000.0,
            "indirect_cost_amt": 0.0,
            "organization": {"org_name": umich.nih_org_name, "primary_uei": umich.uei, "dept_type": "MEDICINE"},
            "agency_ic_admin": {"code": "CA", "abbreviation": "NCI", "name": "NCI"},
            "agency_ic_fundings": [{"code": "CA", "abbreviation": "NCI", "name": "NCI", "fy": 2022, "total_cost": 500000.0}],
            "project_title": "Intramural Clinical Scholar Research Award (SI2)",
        }
    ]
    raw_dir = tmp_path / "si2_pipe" / "raw"
    manifest_path = tmp_path / "si2_pipe" / "source_manifest.json"
    art_dir = tmp_path / "si2_pipe" / "artifacts"
    db_path = tmp_path / "si2_pipe" / "si2.duckdb"
    hydrate_all(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(extra_nih_rows_by_slug={"umich": extra_rows}),
    )
    summary = run_pipeline(raw_dir=raw_dir, manifest_path=manifest_path, db_path=db_path, artifacts_dir=art_dir)
    assert summary["warehouse_scale"]["sql_tests_passed"] == summary["warehouse_scale"]["sql_tests_total"] == 13

    # SI2 MUST contribute $0 to comparable NIH obligations (stays at $12,000,000 baseline / 6 keys)
    assert summary["reconciliation_totals"]["comparable_nih_keys"] == 6
    assert summary["reconciliation_totals"]["nih_fy22_25_obligations_usd"] == 12000000.0

    excl = summary["comparison_scope_exclusions"]
    assert excl["activity_code_catalog_source_grant_coop_count"] == 226
    assert excl["activity_code_catalog_intramural_overrides"] == ["SI2"]
    assert excl["activity_code_catalog_eligible_count"] == 225
    assert excl["full_in_cohort_nih_obligations_usd"] == 12500000.0
    assert excl["excluded_instrument_keys"] == 1
    assert excl["excluded_instrument_obligations_usd"] == 500000.0
    assert excl["excluded_other_instrument_keys"] == 1
    assert excl["excluded_other_instrument_obligations_usd"] == 500000.0
    assert excl["observed_other_instrument_codes"] == ["SI2"]
    assert excl["observed_raw_nih_distinct_activity_codes"] == 2
    assert excl["observed_comparable_nih_distinct_activity_codes"] == 1

    # Confirm directly in DuckDB: zero presence in comparable mart, full $500k in exclusion table
    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM mart_grant_reconciliation WHERE fain = 'SI2CA150001'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM fct_nih_comparable_award_fy22_25 WHERE fain = 'SI2CA150001'"
        ).fetchone()[0] == 0
        si2_excl = conn.execute(
            """
            SELECT activity_code, comparison_scope, exclusion_category, nih_fy22_25_award_amount
            FROM nih_out_of_comparison_scope_awards
            WHERE fain = 'SI2CA150001'
            """
        ).fetchone()
        assert si2_excl == (
            "SI2",
            "OUT_OF_SCOPE_INSTRUMENT_NON_ASSISTANCE",
            "OUT_OF_SCOPE_INSTRUMENT",
            500000.0,
        )
    finally:
        conn.close()


def test_manifest_ownership_blocks_custom_and_canonical_takeovers(tmp_path: Path) -> None:
    """Eighth-pass P0 regression: prevent one hydration pair from taking over another pair's manifest
    across (1) two custom raw dirs sharing one manifest, (2) post-default-restore custom pair vs another
    raw dir, (3) legacy canonical layout vs custom --raw-dir override, and (4) established canonical
    layout vs custom --raw-dir override. Preserves legitimate same-pair re-pins and read-only verify.
    """
    post_500 = _make_mock_api_post_fn(mutate_first_nih_title="OWNERSHIP 500K", override_first_nih_amount=500000.0)
    post_575 = _make_mock_api_post_fn(mutate_first_nih_title="TAKEOVER 575K", override_first_nih_amount=575000.0)
    post_525 = _make_mock_api_post_fn(mutate_first_nih_title="SAME PAIR 525K", override_first_nih_amount=525000.0)

    # --- 1. Two custom raw directories sharing `shared-pin.json` ---
    cust_dir = tmp_path / "custom_shared"
    raw_a = cust_dir / "raw-A"
    raw_b = cust_dir / "raw-B"
    shared_pin = cust_dir / "shared-pin.json"
    shared_prov = cust_dir / "shared-pin.provenance.md"

    hydrate_all(raw_dir=raw_a, manifest_path=shared_pin, write_manifest=True, post_fn=post_500)
    assert _run_fresh_verify_subprocess(raw_a, shared_pin).returncode == 0
    orig_man_bytes = shared_pin.read_bytes()
    orig_prov_bytes = shared_prov.read_bytes()
    orig_man_link = os.readlink(shared_pin)
    orig_gen_a = resolve_active_snapshot(raw_a, shared_pin).generation_id
    orig_sha_a = json.loads(orig_man_bytes.decode("utf-8"))["sources"][0]["sha256"]

    # Conflicting re-pin with raw-B on shared-pin.json MUST fail closed before changing anything!
    with pytest.raises(ManifestError, match="Manifest ownership conflict"):
        hydrate_all(raw_dir=raw_b, manifest_path=shared_pin, write_manifest=True, post_fn=post_575)

    assert not raw_b.exists() and not raw_b.is_symlink()
    assert os.readlink(shared_pin) == orig_man_link
    assert shared_pin.read_bytes() == orig_man_bytes
    assert shared_prov.read_bytes() == orig_prov_bytes
    assert resolve_active_snapshot(raw_a, shared_pin).generation_id == orig_gen_a
    assert _run_fresh_verify_subprocess(raw_a, shared_pin).returncode == 0
    conn_a, man_a_seen = build_warehouse(raw_dir=raw_a, manifest_path=shared_pin, db_path=tmp_path / "own_a.duckdb")
    try:
        assert man_a_seen["sources"][0]["sha256"] == orig_sha_a
        amt_a = conn_a.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_a) == 500000.0
    finally:
        conn_a.close()

    # Legitimate same-pair re-pin on (raw-A, shared-pin.json) MUST still succeed!
    man_a2 = hydrate_all(raw_dir=raw_a, manifest_path=shared_pin, write_manifest=True, post_fn=post_525)
    assert _run_fresh_verify_subprocess(raw_a, shared_pin).returncode == 0
    conn_a2, _ = build_warehouse(raw_dir=raw_a, manifest_path=shared_pin, db_path=tmp_path / "own_a2.duckdb")
    try:
        amt_a2 = conn_a2.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_a2) == 525000.0
        assert man_a2["sources"][0]["sha256"] != orig_sha_a
    finally:
        conn_a2.close()

    # --- 1b. Post-default-restore custom pair (standalone manifest) ALSO blocks takeover by raw-B2 ---
    rest_dir = tmp_path / "custom_restored"
    raw_r1 = rest_dir / "raw-R1"
    raw_r2 = rest_dir / "raw-R2"
    rest_pin = rest_dir / "restored-pin.json"
    rest_dir.mkdir(parents=True, exist_ok=True)
    rest_pin.write_bytes(orig_man_bytes)
    hydrate_all(raw_dir=raw_r1, manifest_path=rest_pin, write_manifest=False, post_fn=post_500)
    assert rest_pin.is_file() and not rest_pin.is_symlink()
    with pytest.raises(ManifestError, match="Manifest ownership conflict"):
        hydrate_all(raw_dir=raw_r2, manifest_path=rest_pin, write_manifest=True, post_fn=post_575)
    assert not raw_r2.exists()
    assert rest_pin.read_bytes() == orig_man_bytes
    assert _run_fresh_verify_subprocess(raw_r1, rest_pin).returncode == 0

    # --- 2. Valid LEGACY canonical layout (no snapshots/current) vs custom --raw-dir override ---
    leg_data = tmp_path / "legacy_canon" / "data"
    leg_raw = leg_data / "raw"
    leg_man = leg_data / "source_manifest.json"
    leg_prov = leg_data / "PROVENANCE.md"
    leg_alt_raw = tmp_path / "legacy_canon" / "alt-raw"

    seed_leg = tmp_path / "seed_leg_own"
    hydrate_all(raw_dir=seed_leg / "raw", manifest_path=seed_leg / "source_manifest.json", write_manifest=True, post_fn=post_500)
    seed_leg_snap = resolve_active_snapshot(seed_leg / "raw", seed_leg / "source_manifest.json")
    shutil.copytree(seed_leg_snap.raw_dir, leg_raw)
    shutil.copy2(seed_leg_snap.manifest_path, leg_man)
    shutil.copy2(seed_leg_snap.provenance_path, leg_prov)
    leg_man_bytes = leg_man.read_bytes()
    leg_prov_bytes = leg_prov.read_bytes()
    assert not (leg_data / SNAPSHOTS_DIR_NAME / CURRENT_LINK_NAME).exists()

    with pytest.raises(ManifestError, match="Manifest ownership conflict"):
        hydrate_all(raw_dir=leg_alt_raw, manifest_path=leg_man, write_manifest=True, post_fn=post_575)

    assert not leg_alt_raw.exists()
    assert not leg_man.is_symlink() and leg_man.read_bytes() == leg_man_bytes
    assert not leg_prov.is_symlink() and leg_prov.read_bytes() == leg_prov_bytes
    assert not (leg_data / SNAPSHOTS_DIR_NAME / CURRENT_LINK_NAME).exists()
    assert _run_fresh_verify_subprocess(leg_raw, leg_man).returncode == 0
    conn_leg, _ = build_warehouse(raw_dir=leg_raw, manifest_path=leg_man, db_path=tmp_path / "own_leg.duckdb")
    try:
        amt_leg = conn_leg.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_leg) == 500000.0
    finally:
        conn_leg.close()

    # --- 3. Established canonical layout (snapshots/current exists) vs custom --raw-dir override ---
    est_data = tmp_path / "established_canon" / "data"
    est_raw = est_data / "raw"
    est_man = est_data / "source_manifest.json"
    est_prov = est_data / "PROVENANCE.md"
    est_alt_raw = tmp_path / "established_canon" / "alt-raw"

    hydrate_all(raw_dir=est_raw, manifest_path=est_man, write_manifest=True, post_fn=post_500)
    est_cur = est_data / SNAPSHOTS_DIR_NAME / CURRENT_LINK_NAME
    est_cur_target = os.readlink(est_cur)
    est_man_bytes = est_man.read_bytes()
    est_prov_bytes = est_prov.read_bytes()

    with pytest.raises(ManifestError, match="Manifest ownership conflict"):
        hydrate_all(raw_dir=est_alt_raw, manifest_path=est_man, write_manifest=True, post_fn=post_575)

    assert not est_alt_raw.exists()
    assert not est_man.is_symlink() and est_man.read_bytes() == est_man_bytes
    assert not est_prov.is_symlink() and est_prov.read_bytes() == est_prov_bytes
    assert os.readlink(est_cur) == est_cur_target
    assert _run_fresh_verify_subprocess(est_raw, est_man).returncode == 0
    # Read-only verification against an explicit raw directory copy using the tracked manifest still works!
    ro_copy_raw = tmp_path / "ro_copy_raw"
    shutil.copytree(resolve_active_snapshot(est_raw, est_man).raw_dir, ro_copy_raw)
    assert _run_fresh_verify_subprocess(ro_copy_raw, est_man).returncode == 0
    conn_est, _ = build_warehouse(raw_dir=est_raw, manifest_path=est_man, db_path=tmp_path / "own_est.duckdb")
    try:
        amt_est = conn_est.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_est) == 500000.0
    finally:
        conn_est.close()


def test_competing_concurrent_writers_sharing_manifest_only_one_claims_ownership(tmp_path: Path) -> None:
    """Eighth-pass P0 concurrency regression: two concurrent writers targeting different raw directories
    (`raw-A` $500k vs `raw-B` $575k) with the SAME brand-new manifest path serialize under the shared
    manifest path lock so ONLY ONE passes the ownership check and the loser leaves the winner's snapshot intact.
    """
    race_dir = tmp_path / "race_shared"
    raw_a = race_dir / "raw-A"
    raw_b = race_dir / "raw-B"
    shared_pin = race_dir / "shared-pin.json"

    post_a = _make_mock_api_post_fn(mutate_first_nih_title="RACE A 500K", override_first_nih_amount=500000.0)
    post_b = _make_mock_api_post_fn(mutate_first_nih_title="RACE B 575K", override_first_nih_amount=575000.0)

    barrier = threading.Barrier(2, timeout=15.0)
    results: dict[str, dict[str, object]] = {}

    def run_writer(name: str, target_raw: Path, post_fn) -> None:
        def on_step(step: str) -> None:
            if step == "before_writer_lock":
                barrier.wait()

        try:
            m = hydrate_all(
                raw_dir=target_raw,
                manifest_path=shared_pin,
                write_manifest=True,
                post_fn=post_fn,
                on_promote_step=on_step,
            )
            results[name] = {"ok": True, "sha": m["sources"][0]["sha256"]}
        except BaseException as exc:
            results[name] = {"ok": False, "exc": exc}

    t1 = threading.Thread(target=run_writer, args=("A", raw_a, post_a))
    t2 = threading.Thread(target=run_writer, args=("B", raw_b, post_b))
    t1.start()
    t2.start()
    t1.join(timeout=30.0)
    t2.join(timeout=30.0)

    winners = [k for k, v in results.items() if v.get("ok") is True]
    losers = [k for k, v in results.items() if v.get("ok") is False]
    assert len(winners) == 1 and len(losers) == 1, f"Expected 1 winner & 1 loser, got {results}"
    loser_exc = results[losers[0]]["exc"]
    assert isinstance(loser_exc, ManifestError)
    assert "Manifest ownership conflict" in str(loser_exc)

    winner = winners[0]
    winner_raw = raw_a if winner == "A" else raw_b
    loser_raw = raw_b if winner == "A" else raw_a
    expected_amt = 500000.0 if winner == "A" else 575000.0

    # Loser NEVER created its raw directory; winner's pair verifies cleanly in a fresh process & DuckDB build!
    assert not loser_raw.exists() and not loser_raw.is_symlink()
    res_verify = _run_fresh_verify_subprocess(winner_raw, shared_pin)
    assert res_verify.returncode == 0, res_verify.stderr
    conn, m_seen = build_warehouse(raw_dir=winner_raw, manifest_path=shared_pin, db_path=tmp_path / "race_win.duckdb")
    try:
        assert m_seen["sources"][0]["sha256"] == results[winner]["sha"]
        amt = conn.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt) == expected_amt
    finally:
        conn.close()


def test_canonical_mirror_recovery_after_sigkill_between_switch_and_mirrors(tmp_path: Path) -> None:
    """Eighth-pass P1 regression: kill a canonical re-pin immediately after `snapshots/current` switches
    (Gen A $500k -> Gen B $575k) and BEFORE tracked `source_manifest.json` and `PROVENANCE.md` refresh.
    Confirm stale default refresh still fails closed, offline `recover-mirrors` verifies the active generation
    and restores BOTH tracked mirrors idempotently, and copying the recovered manifest + extracts into a fresh
    scratch directory passes offline verification and builds $575k in DuckDB.
    """
    data_dir = tmp_path / "canon_rec" / "data"
    raw_dir = data_dir / "raw"
    manifest_path = data_dir / "source_manifest.json"
    prov_path = data_dir / "PROVENANCE.md"

    post_a = _make_mock_api_post_fn(mutate_first_nih_title="CANON REC A", override_first_nih_amount=500000.0)
    post_b = _make_mock_api_post_fn(mutate_first_nih_title="CANON REC B", override_first_nih_amount=575000.0)
    man_a = hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=True, post_fn=post_a)
    gen_a_sha = man_a["sources"][0]["sha256"]
    gen_a_man_bytes = manifest_path.read_bytes()
    gen_a_prov_bytes = prov_path.read_bytes()

    # Subprocess canonical re-pin to Gen B ($575,000) killed IMMEDIATELY after `snapshots/current` switch
    # and BEFORE tracked mirror updates!
    k_after = _spawn_custom_sigkill_repin(
        tmp_path,
        tag="canon_mirror_crash",
        custom_raw=raw_dir,
        custom_manifest=manifest_path,
        new_first_amount=575000.0,
        new_title="CANON REC B",
        kill_step="after_activation_switch",
    )
    assert k_after.returncode == -signal.SIGKILL

    # 1. Active verification sees complete Gen B, while tracked mirrors are still stale Gen A!
    res_active = _run_fresh_verify_subprocess(raw_dir, manifest_path)
    assert res_active.returncode == 0, res_active.stderr
    active_snap = resolve_active_snapshot(raw_dir=raw_dir, manifest_path=manifest_path)
    active_gen_dir = active_snap.manifest_path.parent
    gen_b_man_bytes = active_snap.manifest_path.read_bytes()
    gen_b_prov_bytes = active_snap.provenance_path.read_bytes()
    gen_b_sha = json.loads(gen_b_man_bytes.decode("utf-8"))["sources"][0]["sha256"]
    assert gen_b_sha != gen_a_sha
    assert manifest_path.read_bytes() == gen_a_man_bytes
    assert prov_path.read_bytes() == gen_a_prov_bytes

    # Copying stale tracked manifest + active extracts into a clean scratch directory MUST fail verify!
    stale_copy = tmp_path / "stale_clone"
    shutil.copytree(active_snap.raw_dir, stale_copy / "raw")
    shutil.copy2(manifest_path, stale_copy / "source_manifest.json")
    assert _run_fresh_verify_subprocess(stale_copy / "raw", stale_copy / "source_manifest.json").returncode != 0

    # Stale default refresh (Gen A data) MUST still fail closed and leave Gen B active!
    with pytest.raises(ManifestError, match="Live API snapshot differs from active pinned manifest"):
        hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=False, post_fn=post_a)
    assert resolve_active_snapshot(raw_dir, manifest_path).manifest_path.parent == active_gen_dir

    # 2. Run offline CLI `recover-mirrors` (zero network calls) -> restores BOTH tracked mirrors from verified Gen B!
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_ROOT)
    rec_cli = subprocess.run(
        [
            sys.executable,
            "-m",
            "federal_grant_audit.hydrate",
            "recover-mirrors",
            "--raw-dir",
            str(raw_dir),
            "--manifest",
            str(manifest_path),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert rec_cli.returncode == 0, rec_cli.stderr
    assert manifest_path.read_bytes() == gen_b_man_bytes
    assert prov_path.read_bytes() == gen_b_prov_bytes

    # 3. Safe to rerun idempotently (offline Python API)
    rec_man = recover_canonical_mirrors(raw_dir=raw_dir, manifest_path=manifest_path)
    assert rec_man["sources"][0]["sha256"] == gen_b_sha
    assert manifest_path.read_bytes() == gen_b_man_bytes
    assert prov_path.read_bytes() == gen_b_prov_bytes

    # 4. Copy recovered tracked manifest + active extracts into a brand-new scratch dir (no snapshots/) -> PASSES verify & DuckDB build!
    clean_clone = tmp_path / "recovered_clone"
    shutil.copytree(raw_dir, clean_clone / "raw")
    shutil.copy2(manifest_path, clean_clone / "source_manifest.json")
    shutil.copy2(prov_path, clean_clone / "PROVENANCE.md")
    res_clean = _run_fresh_verify_subprocess(clean_clone / "raw", clean_clone / "source_manifest.json")
    assert res_clean.returncode == 0, res_clean.stderr
    conn_clean, m_clean = build_warehouse(
        raw_dir=clean_clone / "raw",
        manifest_path=clean_clone / "source_manifest.json",
        db_path=tmp_path / "rec_clone.duckdb",
    )
    try:
        assert m_clean["sources"][0]["sha256"] == gen_b_sha
        amt_clean = conn_clean.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_clean) == 575000.0
    finally:
        conn_clean.close()

    # 5. Also verify matching default hydrate repairs stale tracked mirrors on no-op (after re-pinning with post_b and re-staling mirrors)
    man_c = hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=True, post_fn=post_b)
    gen_c_sha = man_c["sources"][0]["sha256"]
    gen_c_man_bytes = manifest_path.read_bytes()
    gen_c_prov_bytes = prov_path.read_bytes()
    manifest_path.write_bytes(gen_a_man_bytes)
    prov_path.write_bytes(gen_a_prov_bytes)
    assert manifest_path.read_bytes() != gen_c_man_bytes
    noop_man = hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=False, post_fn=post_b)
    assert noop_man["sources"][0]["sha256"] == gen_c_sha
    assert manifest_path.read_bytes() == gen_c_man_bytes
    assert prov_path.read_bytes() == gen_c_prov_bytes


def test_custom_repin_protects_standalone_canonical_raw_and_generation_raw(tmp_path: Path) -> None:
    """Ninth-pass Finding 1 (P1): custom re-pins with an alternate manifest MUST fail closed before
    altering either (A) a standalone legacy canonical `raw/` directory or (B) the resolved `raw/`
    directory inside an active snapshot generation (`snapshots/gen_*/raw` or `snapshots/current/raw`
    or `.snapshots_*/gen_*/raw`). Original pairs MUST still verify and build $500k in a fresh process.
    """
    post_500 = _make_mock_api_post_fn(mutate_first_nih_title="PROTECT RAW 500K", override_first_nih_amount=500000.0)
    post_575 = _make_mock_api_post_fn(mutate_first_nih_title="HIJACK RAW 575K", override_first_nih_amount=575000.0)

    # --- Case A: standalone legacy canonical `data/raw` (plain dir, no snapshots/current) ---
    seed_root = tmp_path / "seed_f1"
    hydrate_all(raw_dir=seed_root / "raw", manifest_path=seed_root / "source_manifest.json", write_manifest=True, post_fn=post_500)
    seed_snap = resolve_active_snapshot(seed_root / "raw", seed_root / "source_manifest.json")

    leg_data = tmp_path / "leg_canon" / "data"
    leg_raw = leg_data / "raw"
    leg_man = leg_data / "source_manifest.json"
    leg_prov = leg_data / "PROVENANCE.md"
    shutil.copytree(seed_snap.raw_dir, leg_raw)
    shutil.copy2(seed_snap.manifest_path, leg_man)
    shutil.copy2(seed_snap.provenance_path, leg_prov)
    assert leg_raw.is_dir() and not leg_raw.is_symlink()
    leg_man_bytes = leg_man.read_bytes()
    leg_prov_bytes = leg_prov.read_bytes()
    leg_raw_files = {p.name: p.read_bytes() for p in leg_raw.iterdir() if p.is_file()}

    alt_same_dir = leg_data / "alt_manifest.json"
    with pytest.raises(ManifestError, match="Raw-directory ownership conflict"):
        hydrate_all(raw_dir=leg_raw, manifest_path=alt_same_dir, write_manifest=True, post_fn=post_575)
    assert not alt_same_dir.exists() and not alt_same_dir.is_symlink()

    alt_other_dir = tmp_path / "other_meta" / "alt_manifest_2.json"
    with pytest.raises(ManifestError, match="Raw-directory ownership conflict"):
        hydrate_all(raw_dir=leg_raw, manifest_path=alt_other_dir, write_manifest=True, post_fn=post_575)
    assert not alt_other_dir.exists() and not alt_other_dir.is_symlink()

    # Symlink alias pointing to standalone canonical `raw/` is also rejected
    alias_raw = tmp_path / "alias_to_leg_raw"
    os.symlink(leg_raw, alias_raw)
    alt_alias_man = tmp_path / "other_meta" / "alt_alias.json"
    with pytest.raises(ManifestError, match="Raw-directory ownership conflict"):
        hydrate_all(raw_dir=alias_raw, manifest_path=alt_alias_man, write_manifest=True, post_fn=post_575)
    assert not alt_alias_man.exists()

    # Legacy canonical pair MUST remain completely intact and pass in a fresh process
    assert leg_raw.is_dir() and not leg_raw.is_symlink()
    assert {p.name: p.read_bytes() for p in leg_raw.iterdir() if p.is_file()} == leg_raw_files
    assert leg_man.read_bytes() == leg_man_bytes
    assert leg_prov.read_bytes() == leg_prov_bytes
    assert _run_fresh_verify_subprocess(leg_raw, leg_man).returncode == 0
    conn_a, _ = build_warehouse(raw_dir=leg_raw, manifest_path=leg_man, db_path=tmp_path / "f1_leg.duckdb")
    try:
        amt_a = conn_a.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_a) == 500000.0
    finally:
        conn_a.close()

    # --- Case B: resolved `raw/` directory inside an active canonical generation (and custom generation) ---
    act_data = tmp_path / "act_canon" / "data"
    act_raw = act_data / "raw"
    act_man = act_data / "source_manifest.json"
    hydrate_all(raw_dir=act_raw, manifest_path=act_man, write_manifest=True, post_fn=post_500)
    act_snap = resolve_active_snapshot(act_raw, act_man)
    gen_dir = act_snap.manifest_path.parent
    gen_raw = act_snap.raw_dir
    assert gen_raw.is_dir() and not gen_raw.is_symlink()
    gen_entries_before = sorted(p.name for p in gen_dir.iterdir())
    gen_raw_files_before = {p.name: p.read_bytes() for p in gen_raw.iterdir() if p.is_file()}

    # B1: targeting concrete `snapshots/gen_.../raw` with alternate manifest
    alt_gen_man = tmp_path / "alt_gen_meta" / "hijack_gen.json"
    with pytest.raises(ManifestError, match="Snapshot-store ownership conflict"):
        hydrate_all(raw_dir=gen_raw, manifest_path=alt_gen_man, write_manifest=True, post_fn=post_575)
    assert not alt_gen_man.exists()

    # B2: targeting `snapshots/current/raw` with alternate manifest
    alt_cur_man = tmp_path / "alt_gen_meta" / "hijack_cur.json"
    with pytest.raises(ManifestError, match="Snapshot-store ownership conflict"):
        hydrate_all(
            raw_dir=act_data / SNAPSHOTS_DIR_NAME / CURRENT_LINK_NAME / "raw",
            manifest_path=alt_cur_man,
            write_manifest=True,
            post_fn=post_575,
        )
    assert not alt_cur_man.exists()

    # B3: targeting concrete `snapshots/gen_.../raw` + `snapshots/gen_.../source_manifest.json` (looks canonical by filename!)
    with pytest.raises(ManifestError, match="Snapshot-store ownership conflict"):
        hydrate_all(raw_dir=gen_raw, manifest_path=act_snap.manifest_path, write_manifest=True, post_fn=post_575)

    # Confirm zero mutation inside the immutable generation directory (not even a lock subdir!)
    assert gen_raw.is_dir() and not gen_raw.is_symlink()
    assert sorted(p.name for p in gen_dir.iterdir()) == gen_entries_before
    assert {p.name: p.read_bytes() for p in gen_raw.iterdir() if p.is_file()} == gen_raw_files_before
    assert _run_fresh_verify_subprocess(act_raw, act_man).returncode == 0
    # Read-only verify on the concrete generation paths directly still works!
    assert _run_fresh_verify_subprocess(gen_raw, act_snap.manifest_path).returncode == 0
    conn_b, _ = build_warehouse(raw_dir=act_raw, manifest_path=act_man, db_path=tmp_path / "f1_act.duckdb")
    try:
        amt_b = conn_b.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_b) == 500000.0
    finally:
        conn_b.close()

    # B4: resolved `raw/` inside a custom store `.snapshots_*/gen_*/raw` is also protected
    cust_raw = tmp_path / "cust_prot" / "raw-C"
    cust_man = tmp_path / "cust_prot" / "pin-C.json"
    hydrate_all(raw_dir=cust_raw, manifest_path=cust_man, write_manifest=True, post_fn=post_500)
    cust_snap = resolve_active_snapshot(cust_raw, cust_man)
    with pytest.raises(ManifestError, match="Snapshot-store ownership conflict"):
        hydrate_all(
            raw_dir=cust_snap.raw_dir,
            manifest_path=tmp_path / "cust_prot" / "other.json",
            write_manifest=True,
            post_fn=post_575,
        )
    assert _run_fresh_verify_subprocess(cust_raw, cust_man).returncode == 0


def test_pre_upgrade_f44f65f_default_restore_preserves_manifest_ownership(tmp_path: Path) -> None:
    """Ninth-pass Finding 2 (P1): an actual pre-upgrade `f44f65f` custom default restore leaves a regular
    manifest file, a `.snapshots_<stem>_<tag>/current` store with NO `owner.json`, and `raw-A -> current/raw`.
    After upgrading, a conflicting custom `raw-B` MUST be rejected before altering the manifest (including after
    whitespace-only edits), while legitimate same-pair re-pin of `raw-A` succeeds and upgrades cleanly with `owner.json`.
    """
    post_500 = _make_mock_api_post_fn(mutate_first_nih_title="F44F65F RESTORE 500K", override_first_nih_amount=500000.0)
    post_575 = _make_mock_api_post_fn(mutate_first_nih_title="CONFLICT 575K", override_first_nih_amount=575000.0)
    post_525 = _make_mock_api_post_fn(mutate_first_nih_title="UPGRADE REPIN 525K", override_first_nih_amount=525000.0)

    seed_root = tmp_path / "seed_f2"
    hydrate_all(raw_dir=seed_root / "raw", manifest_path=seed_root / "source_manifest.json", write_manifest=True, post_fn=post_500)
    seed_snap = resolve_active_snapshot(seed_root / "raw", seed_root / "source_manifest.json")

    work = tmp_path / "pre_upgrade_restore"
    work.mkdir(parents=True, exist_ok=True)
    raw_a = work / "raw-A"
    raw_b = work / "raw-B"
    shared_pin = work / "shared-pin.json"

    # Materialize exact `f44f65f` default-restore on-disk state: regular manifest, store with NO `owner.json`, symlinked `raw-A`
    shutil.copy2(seed_snap.manifest_path, shared_pin)
    store_a = hydrate_mod._custom_snapshot_store_dir(
        hydrate_mod._norm_abs_path(raw_a),
        hydrate_mod._norm_abs_path(shared_pin),
    )
    gen_dir = store_a / "gen_1700000000000_f44f65f_a"
    shutil.copytree(seed_snap.raw_dir, gen_dir / "raw")
    shutil.copy2(seed_snap.manifest_path, gen_dir / "source_manifest.json")
    shutil.copy2(seed_snap.provenance_path, gen_dir / "PROVENANCE.md")
    os.symlink(gen_dir.name, store_a / CURRENT_LINK_NAME)
    os.symlink(os.path.relpath(store_a / CURRENT_LINK_NAME / "raw", raw_a.parent), raw_a)

    assert shared_pin.is_file() and not shared_pin.is_symlink()
    assert not (store_a / "owner.json").exists()
    assert _run_fresh_verify_subprocess(raw_a, shared_pin).returncode == 0
    orig_pin_bytes = shared_pin.read_bytes()

    # 1. Conflicting custom `raw-B` targeting `shared-pin.json` MUST be rejected before touching anything
    with pytest.raises(ManifestError, match="Manifest ownership conflict"):
        hydrate_all(raw_dir=raw_b, manifest_path=shared_pin, write_manifest=True, post_fn=post_575)
    assert not raw_b.exists() and not raw_b.is_symlink()
    assert shared_pin.is_file() and not shared_pin.is_symlink()
    assert shared_pin.read_bytes() == orig_pin_bytes
    assert _run_fresh_verify_subprocess(raw_a, shared_pin).returncode == 0

    # 2. Still rejects conflicting `raw-B` even after a whitespace-only reformat of regular `shared-pin.json`
    parsed_pin = json.loads(orig_pin_bytes.decode("utf-8"))
    compact_bytes = (json.dumps(parsed_pin, separators=(",", ":")) + "  \n").encode("utf-8")
    shared_pin.write_bytes(compact_bytes)
    assert _run_fresh_verify_subprocess(raw_a, shared_pin).returncode == 0
    with pytest.raises(ManifestError, match="Manifest ownership conflict"):
        hydrate_all(raw_dir=raw_b, manifest_path=shared_pin, write_manifest=True, post_fn=post_575)
    assert not raw_b.exists()
    assert shared_pin.read_bytes() == compact_bytes
    conn_a, _ = build_warehouse(raw_dir=raw_a, manifest_path=shared_pin, db_path=tmp_path / "f2_orig.duckdb")
    try:
        amt_a = conn_a.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_a) == 500000.0
    finally:
        conn_a.close()

    # 3. Legitimate same-pair re-pin on `(raw-A, shared-pin.json)` succeeds, writes `owner.json`, and updates to $525k
    man_a2 = hydrate_all(raw_dir=raw_a, manifest_path=shared_pin, write_manifest=True, post_fn=post_525)
    assert (store_a / "owner.json").is_file()
    assert shared_pin.is_symlink()
    assert _run_fresh_verify_subprocess(raw_a, shared_pin).returncode == 0
    conn_a2, m_a2 = build_warehouse(raw_dir=raw_a, manifest_path=shared_pin, db_path=tmp_path / "f2_repin.duckdb")
    try:
        assert m_a2["sources"][0]["sha256"] == man_a2["sources"][0]["sha256"]
        amt_a2 = conn_a2.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_a2) == 525000.0
    finally:
        conn_a2.close()


def test_pre_upgrade_f44f65f_symlinked_parent_custom_pair_upgrade_and_conflict(tmp_path: Path) -> None:
    """Ninth-pass Finding 3 (P2): recognize pre-upgrade `f44f65f` custom pairs created through a symlinked
    parent directory (whose lexical `os.path.abspath` store ID differs from ancestor-normalized `_norm_abs_path`).
    After upgrade, readers MUST still pin one committed generation (`generation_id is not None`), same-pair
    re-pins MUST succeed (via either symlinked or real parent without creating duplicate stores), and
    conflicting pairs MUST be rejected. Covers both bound (`--write-manifest`) and default-restore pairs.
    """
    post_500 = _make_mock_api_post_fn(mutate_first_nih_title="SYMLINK PARENT 500K", override_first_nih_amount=500000.0)
    post_525 = _make_mock_api_post_fn(mutate_first_nih_title="SYMLINK PARENT 525K", override_first_nih_amount=525000.0)
    post_550 = _make_mock_api_post_fn(mutate_first_nih_title="SYMLINK PARENT 550K", override_first_nih_amount=550000.0)
    post_575 = _make_mock_api_post_fn(mutate_first_nih_title="SYMLINK CONFLICT 575K", override_first_nih_amount=575000.0)

    seed_root = tmp_path / "seed_f3"
    hydrate_all(raw_dir=seed_root / "raw", manifest_path=seed_root / "source_manifest.json", write_manifest=True, post_fn=post_500)
    seed_snap = resolve_active_snapshot(seed_root / "raw", seed_root / "source_manifest.json")

    real_parent = tmp_path / "real_workspace_dir"
    real_parent.mkdir(parents=True, exist_ok=True)
    sym_parent = tmp_path / "symlinked_parent_alias"
    os.symlink(real_parent, sym_parent)

    sym_raw_a = sym_parent / "raw-A"
    sym_raw_b = sym_parent / "raw-B"
    sym_pin = sym_parent / "pin.json"
    sym_prov = sym_parent / "pin.provenance.md"
    real_raw_a = real_parent / "raw-A"
    real_raw_b = real_parent / "raw-B"
    real_pin = real_parent / "pin.json"

    # Compute exact `f44f65f` store name (lexical abspath through `sym_parent`) and assert it differs from normalized store name!
    legacy_store_name = hydrate_mod._custom_snapshot_store_dir(
        Path(os.path.abspath(str(sym_raw_a))),
        Path(os.path.abspath(str(sym_pin))),
    ).name
    norm_store_name = hydrate_mod._custom_snapshot_store_dir(
        hydrate_mod._norm_abs_path(sym_raw_a),
        hydrate_mod._norm_abs_path(sym_pin),
    ).name
    assert legacy_store_name != norm_store_name

    # Build exact `f44f65f` bound pair layout (NO `owner.json`, symlinks pointing through `legacy_store/current`)
    legacy_store = real_parent / legacy_store_name
    gen_legacy = legacy_store / "gen_1700000000000_legacy_a"
    shutil.copytree(seed_snap.raw_dir, gen_legacy / "raw")
    shutil.copy2(seed_snap.manifest_path, gen_legacy / "source_manifest.json")
    shutil.copy2(seed_snap.provenance_path, gen_legacy / "PROVENANCE.md")
    os.symlink(gen_legacy.name, legacy_store / CURRENT_LINK_NAME)
    os.symlink(f"{legacy_store_name}/{CURRENT_LINK_NAME}/raw", real_raw_a)
    os.symlink(f"{legacy_store_name}/{CURRENT_LINK_NAME}/source_manifest.json", real_pin)
    os.symlink(f"{legacy_store_name}/{CURRENT_LINK_NAME}/PROVENANCE.md", real_parent / "pin.provenance.md")
    assert not (legacy_store / "owner.json").exists()

    # 1. Readers MUST pin one committed generation via BOTH symlinked and real parent paths!
    snap_sym = resolve_active_snapshot(sym_raw_a, sym_pin)
    snap_real = resolve_active_snapshot(real_raw_a, real_pin)
    assert snap_sym.generation_id == gen_legacy.name
    assert snap_real.generation_id == gen_legacy.name
    assert snap_sym.snapshots_dir == legacy_store.resolve()
    assert snap_real.snapshots_dir == legacy_store.resolve()
    assert _run_fresh_verify_subprocess(sym_raw_a, sym_pin).returncode == 0
    assert _run_fresh_verify_subprocess(real_raw_a, real_pin).returncode == 0

    # 2. Conflicting pairs (`raw-B` via BOTH symlinked and real parent) MUST be rejected!
    with pytest.raises(ManifestError, match="Manifest ownership conflict"):
        hydrate_all(raw_dir=sym_raw_b, manifest_path=sym_pin, write_manifest=True, post_fn=post_575)
    with pytest.raises(ManifestError, match="Manifest ownership conflict"):
        hydrate_all(raw_dir=real_raw_b, manifest_path=real_pin, write_manifest=True, post_fn=post_575)
    assert not real_raw_b.exists() and not sym_raw_b.exists()
    assert resolve_active_snapshot(sym_raw_a, sym_pin).generation_id == gen_legacy.name

    # 3. Same-pair re-pin via `sym_parent` succeeds, reuses `legacy_store`, writes normalized `owner.json`, updates to $525k
    hydrate_all(raw_dir=sym_raw_a, manifest_path=sym_pin, write_manifest=True, post_fn=post_525)
    assert (legacy_store / "owner.json").is_file()
    stores_after_sym = [p.name for p in real_parent.iterdir() if p.name.startswith(".snapshots_pin_")]
    assert stores_after_sym == [legacy_store_name]
    snap_after_sym = resolve_active_snapshot(sym_raw_a, sym_pin)
    assert snap_after_sym.generation_id is not None and snap_after_sym.generation_id != gen_legacy.name
    assert _run_fresh_verify_subprocess(sym_raw_a, sym_pin).returncode == 0
    assert _run_fresh_verify_subprocess(real_raw_a, real_pin).returncode == 0

    # 4. Subsequent same-pair re-pin via `real_parent` ALSO reuses `legacy_store` and updates to $550k
    hydrate_all(raw_dir=real_raw_a, manifest_path=real_pin, write_manifest=True, post_fn=post_550)
    stores_after_real = [p.name for p in real_parent.iterdir() if p.name.startswith(".snapshots_pin_")]
    assert stores_after_real == [legacy_store_name]
    assert _run_fresh_verify_subprocess(sym_raw_a, sym_pin).returncode == 0
    conn_550, _ = build_warehouse(raw_dir=sym_raw_a, manifest_path=sym_pin, db_path=tmp_path / "f3_550.duckdb")
    try:
        amt_550 = conn_550.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_550) == 550000.0
    finally:
        conn_550.close()

    # 5. Pre-upgrade `f44f65f` default-restore pair created via `sym_parent` (regular manifest, no `owner.json`):
    #    blocks conflicting `raw-B2` (and unprovable stem-only reuse via `real_parent`), while exact lexical-pair
    #    re-pin via `sym_parent` upgrades cleanly with `owner.json` so subsequent `real_parent` re-pin succeeds.
    sym_raw_a2 = sym_parent / "raw-A2"
    sym_pin2 = sym_parent / "pin2.json"
    real_raw_a2 = real_parent / "raw-A2"
    real_pin2 = real_parent / "pin2.json"
    shutil.copy2(seed_snap.manifest_path, real_pin2)
    leg_store2_name = hydrate_mod._custom_snapshot_store_dir(
        Path(os.path.abspath(str(sym_raw_a2))),
        Path(os.path.abspath(str(sym_pin2))),
    ).name
    leg_store2 = real_parent / leg_store2_name
    gen2 = leg_store2 / "gen_1700000000000_restore_a2"
    shutil.copytree(seed_snap.raw_dir, gen2 / "raw")
    shutil.copy2(seed_snap.manifest_path, gen2 / "source_manifest.json")
    shutil.copy2(seed_snap.provenance_path, gen2 / "PROVENANCE.md")
    os.symlink(gen2.name, leg_store2 / CURRENT_LINK_NAME)
    os.symlink(f"{leg_store2_name}/{CURRENT_LINK_NAME}/raw", real_raw_a2)
    assert real_pin2.is_file() and not real_pin2.is_symlink()
    assert not (leg_store2 / "owner.json").exists()

    with pytest.raises(ManifestError, match="Manifest ownership conflict"):
        hydrate_all(raw_dir=real_parent / "raw-B2", manifest_path=real_pin2, write_manifest=True, post_fn=post_575)
    with pytest.raises(ManifestError, match="Manifest ownership conflict"):
        hydrate_all(raw_dir=sym_parent / "raw-B2", manifest_path=sym_pin2, write_manifest=True, post_fn=post_575)
    # Upgrade via exact original symlinked pair (full lexical pair-hash proof), then verify resolved path re-pin works too!
    hydrate_all(raw_dir=sym_raw_a2, manifest_path=sym_pin2, write_manifest=True, post_fn=post_525)
    assert (leg_store2 / "owner.json").is_file()
    hydrate_all(raw_dir=real_raw_a2, manifest_path=real_pin2, write_manifest=True, post_fn=post_550)
    assert [p.name for p in real_parent.iterdir() if p.name.startswith(".snapshots_pin2_")] == [leg_store2_name]
    assert resolve_active_snapshot(sym_raw_a2, sym_pin2).generation_id is not None
    assert _run_fresh_verify_subprocess(sym_raw_a2, sym_pin2).returncode == 0
    assert _run_fresh_verify_subprocess(real_raw_a2, real_pin2).returncode == 0
    assert sym_prov.is_symlink()


def test_recover_canonical_mirrors_rejects_stale_or_tampered_generation_provenance(tmp_path: Path) -> None:
    """Ninth-pass Finding 4 (P2): `recover-mirrors` MUST validate active generation `PROVENANCE.md`
    against the verified manifest before modifying either tracked mirror. A stale prior generation's
    `PROVENANCE.md` placed inside the active generation MUST fail closed without publishing the stale
    digest, while valid recovery succeeds and is safe to repeat idempotently.
    """
    data_dir = tmp_path / "rec_prov" / "data"
    raw_dir = data_dir / "raw"
    manifest_path = data_dir / "source_manifest.json"
    prov_path = data_dir / "PROVENANCE.md"

    post_a = _make_mock_api_post_fn(mutate_first_nih_title="PROV GEN A", override_first_nih_amount=500000.0)
    post_b = _make_mock_api_post_fn(mutate_first_nih_title="PROV GEN B", override_first_nih_amount=575000.0)
    man_a = hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=True, post_fn=post_a)
    gen_a_digest_prefix = man_a["sources"][0]["sha256"][:16]
    gen_a_prov_bytes = prov_path.read_bytes()
    assert gen_a_digest_prefix in gen_a_prov_bytes.decode("utf-8")

    man_b = hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=True, post_fn=post_b)
    gen_b_digest_prefix = man_b["sources"][0]["sha256"][:16]
    assert gen_b_digest_prefix != gen_a_digest_prefix
    gen_b_man_bytes = manifest_path.read_bytes()
    gen_b_prov_bytes = prov_path.read_bytes()
    assert gen_b_digest_prefix in gen_b_prov_bytes.decode("utf-8")

    active_snap = resolve_active_snapshot(raw_dir=raw_dir, manifest_path=manifest_path)
    active_gen_prov = active_snap.provenance_path

    # Plant sentinel tracked mirrors and replace active Gen B's PROVENANCE.md with stale Gen A provenance!
    sentinel_man = b'{"sentinel":"stale-tracked-manifest"}\n'
    sentinel_prov = b"# SENTINEL TRACKED PROVENANCE\n"
    manifest_path.write_bytes(sentinel_man)
    prov_path.write_bytes(sentinel_prov)
    active_gen_prov.write_bytes(gen_a_prov_bytes)

    # 1. Python API MUST fail closed without publishing stale Gen A digest or touching either tracked mirror
    with pytest.raises(ManifestError, match="does not match verified manifest"):
        recover_canonical_mirrors(raw_dir=raw_dir, manifest_path=manifest_path)
    assert manifest_path.read_bytes() == sentinel_man
    assert prov_path.read_bytes() == sentinel_prov
    assert gen_a_digest_prefix not in prov_path.read_text(encoding="utf-8")

    # 2. CLI `recover-mirrors` MUST also exit non-zero and leave both mirrors untouched
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_ROOT)
    cli_fail = subprocess.run(
        [
            sys.executable,
            "-m",
            "federal_grant_audit.hydrate",
            "recover-mirrors",
            "--raw-dir",
            str(raw_dir),
            "--manifest",
            str(manifest_path),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert cli_fail.returncode != 0
    assert "does not match verified manifest" in (cli_fail.stderr + cli_fail.stdout)
    assert manifest_path.read_bytes() == sentinel_man
    assert prov_path.read_bytes() == sentinel_prov

    # 3. Restore valid Gen B provenance in active generation -> recovery succeeds and is safe to repeat idempotently
    active_gen_prov.write_bytes(gen_b_prov_bytes)
    rec1 = recover_canonical_mirrors(raw_dir=raw_dir, manifest_path=manifest_path)
    assert rec1["sources"][0]["sha256"] == man_b["sources"][0]["sha256"]
    assert manifest_path.read_bytes() == gen_b_man_bytes
    assert prov_path.read_bytes() == gen_b_prov_bytes
    assert gen_b_digest_prefix in prov_path.read_text(encoding="utf-8")
    assert gen_a_digest_prefix not in prov_path.read_text(encoding="utf-8")

    rec2 = recover_canonical_mirrors(raw_dir=raw_dir, manifest_path=manifest_path)
    assert rec2["sources"][0]["sha256"] == man_b["sources"][0]["sha256"]
    assert manifest_path.read_bytes() == gen_b_man_bytes
    assert prov_path.read_bytes() == gen_b_prov_bytes


def test_recover_canonical_mirrors_reports_obstructed_raw_path_and_preserves_state(tmp_path: Path) -> None:
    """Ninth-pass Finding 5 (P2): when a regular file occupies canonical `data/raw`, `recover-mirrors`
    MUST report the obstruction, preserve the obstructing file verbatim, and leave BOTH tracked mirrors
    completely untouched. Removing the obstruction lets recovery complete cleanly.
    """
    data_dir = tmp_path / "rec_obstruct" / "data"
    raw_dir = data_dir / "raw"
    manifest_path = data_dir / "source_manifest.json"
    prov_path = data_dir / "PROVENANCE.md"

    post_a = _make_mock_api_post_fn(mutate_first_nih_title="OBSTRUCT A", override_first_nih_amount=500000.0)
    post_b = _make_mock_api_post_fn(mutate_first_nih_title="OBSTRUCT B", override_first_nih_amount=575000.0)
    hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=True, post_fn=post_a)
    stale_man_bytes = manifest_path.read_bytes()
    stale_prov_bytes = prov_path.read_bytes()

    hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=True, post_fn=post_b)
    gen_b_man_bytes = manifest_path.read_bytes()
    gen_b_prov_bytes = prov_path.read_bytes()

    # Make tracked mirrors stale (Gen A) AND place a regular file at `data/raw`
    manifest_path.write_bytes(stale_man_bytes)
    prov_path.write_bytes(stale_prov_bytes)
    raw_dir.unlink()
    obstruct_bytes = b"REGULAR_FILE_OCCUPYING_DATA_RAW_DO_NOT_OVERWRITE\n"
    raw_dir.write_bytes(obstruct_bytes)
    assert raw_dir.is_file() and not raw_dir.is_symlink()

    # 1. Python API reports obstruction, preserves file, and leaves BOTH tracked mirrors untouched
    with pytest.raises(ManifestError, match="Raw path obstruction"):
        recover_canonical_mirrors(raw_dir=raw_dir, manifest_path=manifest_path)
    assert raw_dir.is_file() and not raw_dir.is_symlink()
    assert raw_dir.read_bytes() == obstruct_bytes
    assert manifest_path.read_bytes() == stale_man_bytes
    assert prov_path.read_bytes() == stale_prov_bytes

    # 2. CLI `recover-mirrors` also exits non-zero and preserves the file and both mirrors
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_ROOT)
    cli_obs = subprocess.run(
        [
            sys.executable,
            "-m",
            "federal_grant_audit.hydrate",
            "recover-mirrors",
            "--raw-dir",
            str(raw_dir),
            "--manifest",
            str(manifest_path),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert cli_obs.returncode != 0
    assert "obstruction" in (cli_obs.stderr + cli_obs.stdout).lower()
    assert raw_dir.is_file() and not raw_dir.is_symlink()
    assert raw_dir.read_bytes() == obstruct_bytes
    assert manifest_path.read_bytes() == stale_man_bytes
    assert prov_path.read_bytes() == stale_prov_bytes

    # 3. After user clears the obstructing file, recovery restores symlink and both tracked mirrors
    raw_dir.unlink()
    recover_canonical_mirrors(raw_dir=raw_dir, manifest_path=manifest_path)
    assert raw_dir.is_symlink()
    assert manifest_path.read_bytes() == gen_b_man_bytes
    assert prov_path.read_bytes() == gen_b_prov_bytes
    assert _run_fresh_verify_subprocess(raw_dir, manifest_path).returncode == 0


def test_report_markdown_derives_positive_obligation_count_from_current_snapshot(tmp_path: Path) -> None:
    """Ninth-pass Finding 6 (P2): `AUDIT_REPORT.md` MUST derive its positive FY 2022+ obligation award
    count (and missing-end-date / null-outlay counts) from the current snapshot instead of hardcoding `4,957`.
    On a mocked refresh with 12 positive FY 2022+ awards, JSON and Markdown MUST agree on `12`.
    """
    raw_dir = tmp_path / "mock_report" / "raw"
    manifest_path = tmp_path / "mock_report" / "source_manifest.json"
    art_dir = tmp_path / "mock_report" / "artifacts"
    db_path = tmp_path / "mock_report" / "mock_report.duckdb"

    hydrate_all(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        write_manifest=True,
        post_fn=_make_mock_api_post_fn(),
    )
    summary = run_pipeline(raw_dir=raw_dir, manifest_path=manifest_path, db_path=db_path, artifacts_dir=art_dir)
    assert summary["warehouse_scale"]["sql_tests_passed"] == summary["warehouse_scale"]["sql_tests_total"] == 13

    pos_n = summary["outlay_liquidation"]["clean_fy22_plus_positive_obligation_awards"]
    assert pos_n == 12
    report_md = (art_dir / "AUDIT_REPORT.md").read_text(encoding="utf-8")
    assert f"Triage score bands & systematic MUS (`{pos_n:,}` positive FY 2022+ awards):" in report_md
    assert "4,957" not in report_md
    assert "awards with missing end dates (`0` with `$0` obligations/outlays, `0` with null outlays)" in report_md


def test_pre_upgrade_f44f65f_same_stem_manifest_cannot_hijack_store_and_exact_pair_works(tmp_path: Path) -> None:
    """Tenth-pass P1-1 regression: require full `(raw_dir, manifest_path)` pair identity before reusing a
    pre-upgrade `f44f65f` custom store without `owner.json` (never infer ownership from filename stem alone).
    Verifies:
      1. Direct `f44f65f` default-restore (`raw-A` + `shared-pin.json`) rejects a conflicting re-pin using
         `raw-A` + `shared-pin.toml` (both with distinct valid JSON and with copied manifest JSON) before
         altering either manifest, `raw-A` symlink, or `current`; original pair passes fresh subprocess verify.
      2. Same-pair re-pin still succeeds through BOTH a symlinked parent AND its resolved path (covering
         direct default-restore stores, symlinked-parent bound stores re-pinned resolved-first then symlinked,
         and symlinked-parent default-restore stores upgraded via exact lexical pair then resolved path).
    """
    post_500 = _make_mock_api_post_fn(mutate_first_nih_title="STEM GUARD 500K", override_first_nih_amount=500000.0)
    post_525 = _make_mock_api_post_fn(mutate_first_nih_title="STEM GUARD 525K", override_first_nih_amount=525000.0)
    post_550 = _make_mock_api_post_fn(mutate_first_nih_title="STEM GUARD 550K", override_first_nih_amount=550000.0)
    post_575 = _make_mock_api_post_fn(mutate_first_nih_title="STEM HIJACK 575K", override_first_nih_amount=575000.0)

    seed_root = tmp_path / "seed_p1_stem"
    hydrate_all(raw_dir=seed_root / "raw", manifest_path=seed_root / "source_manifest.json", write_manifest=True, post_fn=post_500)
    seed_snap = resolve_active_snapshot(seed_root / "raw", seed_root / "source_manifest.json")

    real_parent = tmp_path / "real_stem_dir"
    real_parent.mkdir(parents=True, exist_ok=True)
    sym_parent = tmp_path / "sym_stem_dir"
    os.symlink(real_parent, sym_parent)

    # --- Part A: Exact review reproducer — `f44f65f` default restore on (raw-A, shared-pin.json) vs shared-pin.toml ---
    raw_a = real_parent / "raw-A"
    pin_json = real_parent / "shared-pin.json"
    pin_toml = real_parent / "shared-pin.toml"
    shutil.copy2(seed_snap.manifest_path, pin_json)

    store_a = hydrate_mod._custom_snapshot_store_dir(
        hydrate_mod._norm_abs_path(raw_a),
        hydrate_mod._norm_abs_path(pin_json),
    )
    gen_a = store_a / "gen_1700000000000_f44f65f_shared"
    shutil.copytree(seed_snap.raw_dir, gen_a / "raw")
    shutil.copy2(seed_snap.manifest_path, gen_a / "source_manifest.json")
    shutil.copy2(seed_snap.provenance_path, gen_a / "PROVENANCE.md")
    os.symlink(gen_a.name, store_a / CURRENT_LINK_NAME)
    os.symlink(os.path.relpath(store_a / CURRENT_LINK_NAME / "raw", raw_a.parent), raw_a)
    assert pin_json.is_file() and not pin_json.is_symlink()
    assert not (store_a / "owner.json").exists()
    assert _run_fresh_verify_subprocess(raw_a, pin_json).returncode == 0

    orig_json_bytes = pin_json.read_bytes()
    orig_raw_link = os.readlink(raw_a)
    orig_cur_link = os.readlink(store_a / CURRENT_LINK_NAME)

    # A1: `shared-pin.toml` containing separate valid JSON MUST fail before mutating anything
    alt_toml_bytes = b'{"note": "separate valid json with matching filename stem"}\n'
    pin_toml.write_bytes(alt_toml_bytes)
    with pytest.raises(ManifestError, match="ownership conflict"):
        hydrate_all(raw_dir=raw_a, manifest_path=pin_toml, write_manifest=True, post_fn=post_575)
    assert pin_json.is_file() and not pin_json.is_symlink() and pin_json.read_bytes() == orig_json_bytes
    assert pin_toml.is_file() and not pin_toml.is_symlink() and pin_toml.read_bytes() == alt_toml_bytes
    assert os.readlink(raw_a) == orig_raw_link
    assert os.readlink(store_a / CURRENT_LINK_NAME) == orig_cur_link
    assert [p.name for p in real_parent.iterdir() if p.name.startswith(".snapshots_shared-pin_")] == [store_a.name]

    # A2: `shared-pin.toml` containing an EXACT COPY of `shared-pin.json`'s valid manifest JSON MUST ALSO fail!
    pin_toml.write_bytes(orig_json_bytes)
    with pytest.raises(ManifestError, match="ownership conflict"):
        hydrate_all(raw_dir=raw_a, manifest_path=pin_toml, write_manifest=True, post_fn=post_575)
    assert pin_json.is_file() and not pin_json.is_symlink() and pin_json.read_bytes() == orig_json_bytes
    assert pin_toml.is_file() and not pin_toml.is_symlink() and pin_toml.read_bytes() == orig_json_bytes
    assert os.readlink(raw_a) == orig_raw_link
    assert os.readlink(store_a / CURRENT_LINK_NAME) == orig_cur_link
    assert [p.name for p in real_parent.iterdir() if p.name.startswith(".snapshots_shared-pin_")] == [store_a.name]

    # Original pair MUST still verify in a fresh subprocess and build $500,000 in DuckDB!
    assert _run_fresh_verify_subprocess(raw_a, pin_json).returncode == 0
    conn_a, _ = build_warehouse(raw_dir=raw_a, manifest_path=pin_json, db_path=tmp_path / "stem_orig.duckdb")
    try:
        amt_a = conn_a.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_a) == 500000.0
    finally:
        conn_a.close()

    # Legitimate same-pair re-pin of `(raw-A, shared-pin.json)` succeeds via BOTH symlinked and resolved parent!
    hydrate_all(raw_dir=sym_parent / "raw-A", manifest_path=sym_parent / "shared-pin.json", write_manifest=True, post_fn=post_525)
    assert (store_a / "owner.json").is_file()
    hydrate_all(raw_dir=raw_a, manifest_path=pin_json, write_manifest=True, post_fn=post_550)
    assert [p.name for p in real_parent.iterdir() if p.name.startswith(".snapshots_shared-pin_")] == [store_a.name]
    assert pin_toml.is_file() and not pin_toml.is_symlink() and pin_toml.read_bytes() == orig_json_bytes
    assert _run_fresh_verify_subprocess(raw_a, pin_json).returncode == 0
    assert _run_fresh_verify_subprocess(sym_parent / "raw-A", sym_parent / "shared-pin.json").returncode == 0

    # --- Part B: Symlinked-parent `f44f65f` bound pair (`pair-b.json` vs `pair-b.toml`) ---
    sym_raw_b = sym_parent / "raw-B"
    sym_pin_b = sym_parent / "pair-b.json"
    real_raw_b = real_parent / "raw-B"
    real_pin_b = real_parent / "pair-b.json"
    real_toml_b = real_parent / "pair-b.toml"
    real_toml_b.write_bytes(orig_json_bytes)

    store_b_name = hydrate_mod._custom_snapshot_store_dir(
        Path(os.path.abspath(str(sym_raw_b))),
        Path(os.path.abspath(str(sym_pin_b))),
    ).name
    assert store_b_name != hydrate_mod._custom_snapshot_store_dir(
        hydrate_mod._norm_abs_path(sym_raw_b),
        hydrate_mod._norm_abs_path(sym_pin_b),
    ).name
    store_b = real_parent / store_b_name
    gen_b = store_b / "gen_1700000000000_f44f65f_bound_b"
    shutil.copytree(seed_snap.raw_dir, gen_b / "raw")
    shutil.copy2(seed_snap.manifest_path, gen_b / "source_manifest.json")
    shutil.copy2(seed_snap.provenance_path, gen_b / "PROVENANCE.md")
    os.symlink(gen_b.name, store_b / CURRENT_LINK_NAME)
    os.symlink(f"{store_b_name}/{CURRENT_LINK_NAME}/raw", real_raw_b)
    os.symlink(f"{store_b_name}/{CURRENT_LINK_NAME}/source_manifest.json", real_pin_b)
    os.symlink(f"{store_b_name}/{CURRENT_LINK_NAME}/PROVENANCE.md", real_parent / "pair-b.provenance.md")
    assert not (store_b / "owner.json").exists()

    # Conflicting same-stem `pair-b.toml` rejected through BOTH symlinked and resolved parents
    for r_arg, m_arg in ((sym_raw_b, sym_parent / "pair-b.toml"), (real_raw_b, real_toml_b)):
        with pytest.raises(ManifestError, match="ownership conflict"):
            hydrate_all(raw_dir=r_arg, manifest_path=m_arg, write_manifest=True, post_fn=post_575)
    assert os.readlink(store_b / CURRENT_LINK_NAME) == gen_b.name
    assert real_toml_b.is_file() and not real_toml_b.is_symlink() and real_toml_b.read_bytes() == orig_json_bytes
    assert _run_fresh_verify_subprocess(sym_raw_b, sym_pin_b).returncode == 0
    assert _run_fresh_verify_subprocess(real_raw_b, real_pin_b).returncode == 0

    # Legitimate same-pair re-pin works immediately via RESOLVED path FIRST (full-pair symlink proof) AND then symlinked parent!
    hydrate_all(raw_dir=real_raw_b, manifest_path=real_pin_b, write_manifest=True, post_fn=post_525)
    assert (store_b / "owner.json").is_file()
    hydrate_all(raw_dir=sym_raw_b, manifest_path=sym_pin_b, write_manifest=True, post_fn=post_550)
    assert [p.name for p in real_parent.iterdir() if p.name.startswith(".snapshots_pair-b_")] == [store_b_name]
    assert _run_fresh_verify_subprocess(sym_raw_b, sym_pin_b).returncode == 0
    assert _run_fresh_verify_subprocess(real_raw_b, real_pin_b).returncode == 0

    # --- Part C: Symlinked-parent `f44f65f` default-restore pair (`pair-c.json` vs `pair-c.toml`) ---
    sym_raw_c = sym_parent / "raw-C"
    sym_pin_c = sym_parent / "pair-c.json"
    real_raw_c = real_parent / "raw-C"
    real_pin_c = real_parent / "pair-c.json"
    real_toml_c = real_parent / "pair-c.toml"
    shutil.copy2(seed_snap.manifest_path, real_pin_c)
    real_toml_c.write_bytes(orig_json_bytes)

    store_c_name = hydrate_mod._custom_snapshot_store_dir(
        Path(os.path.abspath(str(sym_raw_c))),
        Path(os.path.abspath(str(sym_pin_c))),
    ).name
    store_c = real_parent / store_c_name
    gen_c = store_c / "gen_1700000000000_f44f65f_restore_c"
    shutil.copytree(seed_snap.raw_dir, gen_c / "raw")
    shutil.copy2(seed_snap.manifest_path, gen_c / "source_manifest.json")
    shutil.copy2(seed_snap.provenance_path, gen_c / "PROVENANCE.md")
    os.symlink(gen_c.name, store_c / CURRENT_LINK_NAME)
    os.symlink(f"{store_c_name}/{CURRENT_LINK_NAME}/raw", real_raw_c)
    assert not (store_c / "owner.json").exists()

    # Conflicting same-stem `pair-c.toml` rejected through BOTH symlinked and resolved parents
    for r_arg, m_arg in ((sym_raw_c, sym_parent / "pair-c.toml"), (real_raw_c, real_toml_c)):
        with pytest.raises(ManifestError, match="ownership conflict"):
            hydrate_all(raw_dir=r_arg, manifest_path=m_arg, write_manifest=True, post_fn=post_575)
    assert os.readlink(store_c / CURRENT_LINK_NAME) == gen_c.name
    assert real_pin_c.is_file() and not real_pin_c.is_symlink() and real_pin_c.read_bytes() == orig_json_bytes
    assert real_toml_c.is_file() and not real_toml_c.is_symlink() and real_toml_c.read_bytes() == orig_json_bytes
    assert _run_fresh_verify_subprocess(sym_raw_c, sym_pin_c).returncode == 0

    # Legitimate same-pair re-pin succeeds via original symlinked parent (lexical full-pair hash), upgrading
    # with `owner.json` + bound manifest so subsequent re-pin through resolved parent also succeeds!
    hydrate_all(raw_dir=sym_raw_c, manifest_path=sym_pin_c, write_manifest=True, post_fn=post_525)
    assert (store_c / "owner.json").is_file()
    hydrate_all(raw_dir=real_raw_c, manifest_path=real_pin_c, write_manifest=True, post_fn=post_550)
    assert [p.name for p in real_parent.iterdir() if p.name.startswith(".snapshots_pair-c_")] == [store_c_name]
    assert _run_fresh_verify_subprocess(sym_raw_c, sym_pin_c).returncode == 0
    assert _run_fresh_verify_subprocess(real_raw_c, real_pin_c).returncode == 0


def test_canonical_pin_protected_when_raw_absent_incomplete_or_corrupt(tmp_path: Path) -> None:
    """Tenth-pass P1-2 regression: protect tracked canonical `data/source_manifest.json` and
    `data/PROVENANCE.md` from custom `--raw-dir` takeover when `data/raw` and `snapshots/current` are
    absent (clean checkout), incomplete, or fail verification — while preserving subsequent canonical
    restoration, first-time custom pairs with their own manifest, and legitimate same-pair re-pins.
    """
    post_500 = _make_mock_api_post_fn(mutate_first_nih_title="CANON PIN 500K", override_first_nih_amount=500000.0)
    post_575 = _make_mock_api_post_fn(mutate_first_nih_title="ALT CLAIM 575K", override_first_nih_amount=575000.0)
    post_525 = _make_mock_api_post_fn(mutate_first_nih_title="CUSTOM REPIN 525K", override_first_nih_amount=525000.0)

    seed_root = tmp_path / "seed_p1_canon"
    hydrate_all(raw_dir=seed_root / "raw", manifest_path=seed_root / "source_manifest.json", write_manifest=True, post_fn=post_500)
    seed_snap = resolve_active_snapshot(seed_root / "raw", seed_root / "source_manifest.json")

    def _assert_canonical_protected_and_restorable(case_name: str, setup_raw_fn) -> Path:
        data_dir = tmp_path / case_name / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        canon_raw = data_dir / "raw"
        canon_man = data_dir / "source_manifest.json"
        canon_prov = data_dir / "PROVENANCE.md"
        shutil.copy2(seed_snap.manifest_path, canon_man)
        shutil.copy2(seed_snap.provenance_path, canon_prov)
        setup_raw_fn(canon_raw)

        man_bytes_before = canon_man.read_bytes()
        prov_bytes_before = canon_prov.read_bytes()
        alt_raw = tmp_path / case_name / "alt_raw"
        alt_man = data_dir / "alt_pin.json"

        # 1. Custom `--raw-dir` with tracked canonical `source_manifest.json` MUST fail in both re-pin and default modes!
        with pytest.raises(ManifestError, match="Manifest ownership conflict"):
            hydrate_all(raw_dir=alt_raw, manifest_path=canon_man, write_manifest=True, post_fn=post_575)
        with pytest.raises(ManifestError, match="Manifest ownership conflict"):
            hydrate_all(raw_dir=alt_raw, manifest_path=canon_man, write_manifest=False, post_fn=post_500)

        # 2. Custom alternate manifest targeting canonical `data/raw` MUST also fail!
        with pytest.raises(ManifestError, match="Raw-directory ownership conflict"):
            hydrate_all(raw_dir=canon_raw, manifest_path=alt_man, write_manifest=True, post_fn=post_575)

        # Assert neither tracked file changed, both stay regular files, and no alternate raw/manifest or current was created
        assert not alt_raw.exists() and not alt_raw.is_symlink()
        assert not alt_man.exists() and not alt_man.is_symlink()
        assert not (data_dir / SNAPSHOTS_DIR_NAME / CURRENT_LINK_NAME).exists()
        assert canon_man.is_file() and not canon_man.is_symlink() and canon_man.read_bytes() == man_bytes_before
        assert canon_prov.is_file() and not canon_prov.is_symlink() and canon_prov.read_bytes() == prov_bytes_before

        # 3. Subsequent canonical restore against original pin MUST succeed and pass fresh subprocess verify + DuckDB!
        restored = hydrate_all(raw_dir=canon_raw, manifest_path=canon_man, write_manifest=False, post_fn=post_500)
        assert restored["sources"][0]["sha256"] == json.loads(man_bytes_before.decode("utf-8"))["sources"][0]["sha256"]
        assert canon_man.is_file() and not canon_man.is_symlink() and canon_man.read_bytes() == man_bytes_before
        assert canon_prov.is_file() and not canon_prov.is_symlink() and canon_prov.read_bytes() == prov_bytes_before
        assert _run_fresh_verify_subprocess(canon_raw, canon_man).returncode == 0
        conn, _ = build_warehouse(raw_dir=canon_raw, manifest_path=canon_man, db_path=tmp_path / f"{case_name}.duckdb")
        try:
            amt = conn.execute(
                "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
            ).fetchone()[0]
            assert float(amt) == 500000.0
        finally:
            conn.close()
        return data_dir

    # Case A: Clean checkout — tracked files present, NO `data/raw`, NO `snapshots/current`
    clean_data = _assert_canonical_protected_and_restorable("clean_checkout", lambda _r: None)

    # Case B: Incomplete canonical `data/raw/` (only 3 of 12 files present; fails verify)
    def setup_incomplete(raw_dir: Path) -> None:
        raw_dir.mkdir(parents=True, exist_ok=True)
        for src_file in sorted(seed_snap.raw_dir.iterdir())[:3]:
            shutil.copy2(src_file, raw_dir / src_file.name)
        assert _run_fresh_verify_subprocess(raw_dir, raw_dir.parent / "source_manifest.json").returncode != 0

    _assert_canonical_protected_and_restorable("incomplete_raw", setup_incomplete)

    # Case C: Corrupted canonical `data/raw/` (all 12 files present, one tampered; fails verify)
    def setup_corrupt(raw_dir: Path) -> None:
        shutil.copytree(seed_snap.raw_dir, raw_dir)
        target_file = sorted(raw_dir.iterdir())[0]
        target_file.write_bytes(target_file.read_bytes() + b"\n")
        assert _run_fresh_verify_subprocess(raw_dir, raw_dir.parent / "source_manifest.json").returncode != 0

    _assert_canonical_protected_and_restorable("corrupt_raw", setup_corrupt)

    # Case D: First-time custom pairs with their own manifest AND legitimate same-pair re-pins still work!
    own_raw = tmp_path / "clean_checkout" / "custom_own_raw"
    own_man = clean_data / "custom_own_pin.json"
    hydrate_all(raw_dir=own_raw, manifest_path=own_man, write_manifest=True, post_fn=post_575)
    assert _run_fresh_verify_subprocess(own_raw, own_man).returncode == 0
    hydrate_all(raw_dir=own_raw, manifest_path=own_man, write_manifest=True, post_fn=post_525)
    assert _run_fresh_verify_subprocess(own_raw, own_man).returncode == 0
    # And canonical snapshot in `clean_data` still verifies cleanly!
    assert _run_fresh_verify_subprocess(clean_data / "raw", clean_data / "source_manifest.json").returncode == 0


def test_case_insensitive_aliases_blocked_for_canonical_manifest_and_raw(tmp_path: Path) -> None:
    """Eleventh-pass P1 regression (reproduced cases 1 & 2 + custom aliases on a real case-insensitive volume):
    case variants such as `SOURCE_MANIFEST.json`, `Raw`, `DATA/SOURCE_MANIFEST.json`, and `SNAPSHOTS/CURRENT/RAW`
    MUST resolve to the same filesystem entry for ownership checks and locks, fail closed before altering
    manifests/provenance/raw/pointers, and leave canonical restore and fresh CLI verification intact.
    """
    if not hydrate_mod._is_path_case_insensitive(tmp_path):
        pytest.skip("Requires a case-insensitive filesystem volume")

    post_500 = _make_mock_api_post_fn(mutate_first_nih_title="CI ALIAS 500K", override_first_nih_amount=500000.0)
    post_525 = _make_mock_api_post_fn(mutate_first_nih_title="CI ALIAS 525K", override_first_nih_amount=525000.0)
    post_575 = _make_mock_api_post_fn(mutate_first_nih_title="CI HIJACK 575K", override_first_nih_amount=575000.0)

    seed_root = tmp_path / "seed_ci_alias"
    hydrate_all(raw_dir=seed_root / "raw", manifest_path=seed_root / "source_manifest.json", write_manifest=True, post_fn=post_500)
    seed_snap = resolve_active_snapshot(seed_root / "raw", seed_root / "source_manifest.json")

    # --- Case 1: clean canonical checkout (source_manifest.json + PROVENANCE.md, no raw/, no snapshots/current) ---
    c1_data = tmp_path / "case1_clean" / "data"
    c1_data.mkdir(parents=True, exist_ok=True)
    c1_raw = c1_data / "raw"
    c1_man = c1_data / "source_manifest.json"
    c1_prov = c1_data / "PROVENANCE.md"
    shutil.copy2(seed_snap.manifest_path, c1_man)
    shutil.copy2(seed_snap.provenance_path, c1_prov)
    c1_man_bytes = c1_man.read_bytes()
    c1_prov_bytes = c1_prov.read_bytes()
    c1_alt_raw = tmp_path / "case1_clean" / "alt_raw"

    # Canonical writer and alias writer MUST share manifest, provenance, and canonical store locks!
    canon_locks = {
        hydrate_mod._path_identity_key(p)
        for p in hydrate_mod._hydrate_writer_lock_files(
            hydrate_mod._norm_abs_path(c1_raw),
            hydrate_mod._norm_abs_path(c1_man),
            hydrate_mod._custom_provenance_path(hydrate_mod._norm_abs_path(c1_man)),
        )
    }
    alias_man_norm = hydrate_mod._norm_abs_path(c1_data / "SOURCE_MANIFEST.json")
    alias_locks = {
        hydrate_mod._path_identity_key(p)
        for p in hydrate_mod._hydrate_writer_lock_files(
            hydrate_mod._norm_abs_path(c1_alt_raw),
            alias_man_norm,
            hydrate_mod._custom_provenance_path(alias_man_norm),
        )
    }
    shared_c1 = canon_locks & alias_locks
    assert len(shared_c1) == 3

    # Conflicting re-pins/restores via `SOURCE_MANIFEST.json`, `DATA/SOURCE_MANIFEST.json`, and uncreated `data/Raw` MUST fail!
    with pytest.raises(ManifestError, match="Manifest ownership conflict"):
        hydrate_all(raw_dir=c1_alt_raw, manifest_path=c1_data / "SOURCE_MANIFEST.json", write_manifest=True, post_fn=post_575)
    with pytest.raises(ManifestError, match="Manifest ownership conflict"):
        hydrate_all(raw_dir=c1_alt_raw, manifest_path=c1_data / "SOURCE_MANIFEST.json", write_manifest=False, post_fn=post_500)
    with pytest.raises(ManifestError, match="Manifest ownership conflict"):
        hydrate_all(
            raw_dir=c1_alt_raw,
            manifest_path=tmp_path / "case1_clean" / "DATA" / "SOURCE_MANIFEST.json",
            write_manifest=True,
            post_fn=post_575,
        )
    with pytest.raises(ManifestError, match="Raw-directory ownership conflict"):
        hydrate_all(raw_dir=c1_data / "Raw", manifest_path=c1_data / "alt_pin.json", write_manifest=True, post_fn=post_575)

    assert not c1_alt_raw.exists() and not c1_alt_raw.is_symlink()
    assert not (c1_data / "alt_pin.json").exists()
    assert not c1_raw.exists() and not c1_raw.is_symlink()
    assert not (c1_data / SNAPSHOTS_DIR_NAME / CURRENT_LINK_NAME).exists()
    assert c1_man.is_file() and not c1_man.is_symlink() and c1_man.read_bytes() == c1_man_bytes
    assert c1_prov.is_file() and not c1_prov.is_symlink() and c1_prov.read_bytes() == c1_prov_bytes

    # Subsequent canonical restoration MUST succeed against the original pin and pass fresh CLI verify!
    hydrate_all(raw_dir=c1_raw, manifest_path=c1_man, write_manifest=False, post_fn=post_500)
    assert c1_man.is_file() and not c1_man.is_symlink() and c1_man.read_bytes() == c1_man_bytes
    assert c1_prov.is_file() and not c1_prov.is_symlink() and c1_prov.read_bytes() == c1_prov_bytes
    assert _run_fresh_verify_subprocess(c1_raw, c1_man).returncode == 0
    conn1, _ = build_warehouse(raw_dir=c1_raw, manifest_path=c1_man, db_path=tmp_path / "ci_c1.duckdb")
    try:
        amt1 = conn1.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt1) == 500000.0
    finally:
        conn1.close()

    # --- Case 2: valid legacy canonical `raw/` + custom re-pin using `Raw` and alternate manifest ---
    c2_data = tmp_path / "case2_legacy" / "data"
    c2_raw = c2_data / "raw"
    c2_man = c2_data / "source_manifest.json"
    c2_prov = c2_data / "PROVENANCE.md"
    shutil.copytree(seed_snap.raw_dir, c2_raw)
    shutil.copy2(seed_snap.manifest_path, c2_man)
    shutil.copy2(seed_snap.provenance_path, c2_prov)
    c2_man_bytes = c2_man.read_bytes()
    c2_prov_bytes = c2_prov.read_bytes()
    c2_raw_files = {p.name: p.read_bytes() for p in c2_raw.iterdir() if p.is_file()}

    c2_canon_locks = {
        hydrate_mod._path_identity_key(p)
        for p in hydrate_mod._hydrate_writer_lock_files(
            hydrate_mod._norm_abs_path(c2_raw),
            hydrate_mod._norm_abs_path(c2_man),
            hydrate_mod._custom_provenance_path(hydrate_mod._norm_abs_path(c2_man)),
        )
    }
    c2_alias_raw_locks = {
        hydrate_mod._path_identity_key(p)
        for p in hydrate_mod._hydrate_writer_lock_files(
            hydrate_mod._norm_abs_path(c2_data / "Raw"),
            hydrate_mod._norm_abs_path(c2_data / "alt_pin.json"),
            hydrate_mod._custom_provenance_path(hydrate_mod._norm_abs_path(c2_data / "alt_pin.json")),
        )
    }
    assert len(c2_canon_locks & c2_alias_raw_locks) == 2

    with pytest.raises(ManifestError, match="Raw-directory ownership conflict"):
        hydrate_all(raw_dir=c2_data / "Raw", manifest_path=c2_data / "alt_pin.json", write_manifest=True, post_fn=post_575)
    with pytest.raises(ManifestError, match="Raw-directory ownership conflict"):
        hydrate_all(
            raw_dir=tmp_path / "case2_legacy" / "DATA" / "RAW",
            manifest_path=c2_data / "alt_pin_2.json",
            write_manifest=True,
            post_fn=post_575,
        )

    assert c2_raw.is_dir() and not c2_raw.is_symlink()
    assert {p.name: p.read_bytes() for p in c2_raw.iterdir() if p.is_file()} == c2_raw_files
    assert c2_man.is_file() and not c2_man.is_symlink() and c2_man.read_bytes() == c2_man_bytes
    assert c2_prov.is_file() and not c2_prov.is_symlink() and c2_prov.read_bytes() == c2_prov_bytes
    assert not (c2_data / "alt_pin.json").exists()
    assert not (c2_data / SNAPSHOTS_DIR_NAME / CURRENT_LINK_NAME).exists()

    # Original legacy canonical pair MUST still pass fresh CLI verification & build $500,000!
    v2 = _run_fresh_verify_subprocess(c2_raw, c2_man)
    assert v2.returncode == 0, v2.stderr
    conn2, _ = build_warehouse(raw_dir=c2_raw, manifest_path=c2_man, db_path=tmp_path / "ci_c2.duckdb")
    try:
        amt2 = conn2.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt2) == 500000.0
    finally:
        conn2.close()

    # Established canonical snapshot store accessed via case alias (`SNAPSHOTS/CURRENT/RAW`) is also blocked
    hydrate_all(raw_dir=c2_raw, manifest_path=c2_man, write_manifest=True, post_fn=post_500)
    cur_before = os.readlink(c2_data / SNAPSHOTS_DIR_NAME / CURRENT_LINK_NAME)
    with pytest.raises(ManifestError, match="Snapshot-store ownership conflict"):
        hydrate_all(
            raw_dir=c2_data / "SNAPSHOTS" / "CURRENT" / "RAW",
            manifest_path=c2_data / "alt_pin_3.json",
            write_manifest=True,
            post_fn=post_575,
        )
    assert os.readlink(c2_data / SNAPSHOTS_DIR_NAME / CURRENT_LINK_NAME) == cur_before
    assert _run_fresh_verify_subprocess(c2_raw, c2_man).returncode == 0

    # --- Case 3: existing custom store preserves ownership & same-pair compatibility across case aliases ---
    cust = tmp_path / "case3_custom"
    c3_raw = cust / "raw-A"
    c3_man = cust / "shared-pin.json"
    hydrate_all(raw_dir=c3_raw, manifest_path=c3_man, write_manifest=True, post_fn=post_500)
    orig_store_names = [p.name for p in cust.iterdir() if p.name.startswith(".snapshots_")]
    assert len(orig_store_names) == 1
    orig_cur = os.readlink(cust / orig_store_names[0] / CURRENT_LINK_NAME)

    with pytest.raises(ManifestError, match="Manifest ownership conflict"):
        hydrate_all(raw_dir=cust / "raw-B", manifest_path=cust / "SHARED-PIN.json", write_manifest=True, post_fn=post_575)
    with pytest.raises(ManifestError, match="Raw-directory ownership conflict"):
        hydrate_all(raw_dir=cust / "RAW-A", manifest_path=cust / "other-pin.json", write_manifest=True, post_fn=post_575)
    assert os.readlink(cust / orig_store_names[0] / CURRENT_LINK_NAME) == orig_cur

    # Legitimate same-pair re-pin & pinned reader via case aliases reuse the exact existing store!
    snap_alias = resolve_active_snapshot(cust / "RAW-A", cust / "SHARED-PIN.json")
    assert snap_alias.generation_id is not None
    hydrate_all(raw_dir=cust / "RAW-A", manifest_path=cust / "SHARED-PIN.json", write_manifest=True, post_fn=post_525)
    assert [p.name for p in cust.iterdir() if p.name.startswith(".snapshots_")] == orig_store_names
    assert _run_fresh_verify_subprocess(c3_raw, c3_man).returncode == 0


def test_case_insensitive_competing_alias_writers_share_lock_and_serialize(tmp_path: Path) -> None:
    """Eleventh-pass P1 concurrency regression on a real case-insensitive volume:
    1. Case variants targeting the SAME as-yet-uncreated manifest or raw directory share the exact same
       writer lock file before either entry exists.
    2. Competing concurrent writers racing on uncreated `shared-pin.json` vs `SHARED-PIN.json` (and on
       uncreated `shared-raw` vs `SHARED-RAW`) serialize cleanly so only one claims ownership and the
       loser fails closed without altering the winner's snapshot.
    """
    if not hydrate_mod._is_path_case_insensitive(tmp_path):
        pytest.skip("Requires a case-insensitive filesystem volume")

    post_500 = _make_mock_api_post_fn(mutate_first_nih_title="RACE CI 500K", override_first_nih_amount=500000.0)
    post_575 = _make_mock_api_post_fn(mutate_first_nih_title="RACE CI 575K", override_first_nih_amount=575000.0)

    # 1. Exact lock sharing for as-yet-uncreated case variants (manifest, provenance, and raw dir)
    uncreated = tmp_path / "uncreated_locks"
    uncreated.mkdir(parents=True, exist_ok=True)
    m_lo = hydrate_mod._norm_abs_path(uncreated / "new-pin.json")
    m_hi = hydrate_mod._norm_abs_path(uncreated / "NEW-PIN.json")
    assert hydrate_mod._path_lock_file(m_lo, "manifest") == hydrate_mod._path_lock_file(m_hi, "manifest")
    assert hydrate_mod._path_lock_file(
        hydrate_mod._custom_provenance_path(m_lo), "prov"
    ) == hydrate_mod._path_lock_file(hydrate_mod._custom_provenance_path(m_hi), "prov")
    r_lo = hydrate_mod._norm_abs_path(uncreated / "new-raw")
    r_hi = hydrate_mod._norm_abs_path(uncreated / "NEW-RAW")
    assert hydrate_mod._path_lock_file(r_lo, "raw") == hydrate_mod._path_lock_file(r_hi, "raw")

    # 2. Competing concurrent writers targeting uncreated `shared-pin.json` vs `SHARED-PIN.json`
    race_m = tmp_path / "race_manifest_case"
    race_m.mkdir(parents=True, exist_ok=True)
    barrier_m = threading.Barrier(2, timeout=15.0)
    out_m: dict[str, dict[str, object]] = {}

    def run_m(name: str, r_path: Path, m_path: Path, post_fn) -> None:
        def on_step(step: str) -> None:
            if step == "before_writer_lock":
                barrier_m.wait()

        try:
            res = hydrate_all(raw_dir=r_path, manifest_path=m_path, write_manifest=True, post_fn=post_fn, on_promote_step=on_step)
            out_m[name] = {"ok": True, "sha": res["sources"][0]["sha256"]}
        except BaseException as exc:
            out_m[name] = {"ok": False, "exc": exc}

    t1 = threading.Thread(target=run_m, args=("lo", race_m / "raw-A", race_m / "shared-pin.json", post_500))
    t2 = threading.Thread(target=run_m, args=("hi", race_m / "raw-B", race_m / "SHARED-PIN.json", post_575))
    t1.start()
    t2.start()
    t1.join(timeout=30.0)
    t2.join(timeout=30.0)

    winners_m = [k for k, v in out_m.items() if v.get("ok") is True]
    losers_m = [k for k, v in out_m.items() if v.get("ok") is False]
    assert len(winners_m) == 1 and len(losers_m) == 1, f"Expected 1 winner & 1 loser, got {out_m}"
    assert isinstance(out_m[losers_m[0]]["exc"], ManifestError)
    assert "Manifest ownership conflict" in str(out_m[losers_m[0]]["exc"])
    w_m = winners_m[0]
    win_raw_m = race_m / ("raw-A" if w_m == "lo" else "raw-B")
    lose_raw_m = race_m / ("raw-B" if w_m == "lo" else "raw-A")
    win_man_m = race_m / ("shared-pin.json" if w_m == "lo" else "SHARED-PIN.json")
    exp_amt_m = 500000.0 if w_m == "lo" else 575000.0
    assert not lose_raw_m.exists() and not lose_raw_m.is_symlink()
    assert _run_fresh_verify_subprocess(win_raw_m, win_man_m).returncode == 0
    conn_m, _ = build_warehouse(raw_dir=win_raw_m, manifest_path=win_man_m, db_path=tmp_path / "race_ci_m.duckdb")
    try:
        amt_m = conn_m.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_m) == exp_amt_m
    finally:
        conn_m.close()

    # 3. Competing concurrent writers targeting uncreated `shared-raw` vs `SHARED-RAW`
    race_r = tmp_path / "race_raw_case"
    race_r.mkdir(parents=True, exist_ok=True)
    barrier_r = threading.Barrier(2, timeout=15.0)
    out_r: dict[str, dict[str, object]] = {}

    def run_r(name: str, r_path: Path, m_path: Path, post_fn) -> None:
        def on_step(step: str) -> None:
            if step == "before_writer_lock":
                barrier_r.wait()

        try:
            res = hydrate_all(raw_dir=r_path, manifest_path=m_path, write_manifest=True, post_fn=post_fn, on_promote_step=on_step)
            out_r[name] = {"ok": True, "sha": res["sources"][0]["sha256"]}
        except BaseException as exc:
            out_r[name] = {"ok": False, "exc": exc}

    t3 = threading.Thread(target=run_r, args=("lo", race_r / "shared-raw", race_r / "pin-A.json", post_500))
    t4 = threading.Thread(target=run_r, args=("hi", race_r / "SHARED-RAW", race_r / "pin-B.json", post_575))
    t3.start()
    t4.start()
    t3.join(timeout=30.0)
    t4.join(timeout=30.0)

    winners_r = [k for k, v in out_r.items() if v.get("ok") is True]
    losers_r = [k for k, v in out_r.items() if v.get("ok") is False]
    assert len(winners_r) == 1 and len(losers_r) == 1, f"Expected 1 winner & 1 loser, got {out_r}"
    assert isinstance(out_r[losers_r[0]]["exc"], ManifestError)
    assert "Raw-directory ownership conflict" in str(out_r[losers_r[0]]["exc"])
    w_r = winners_r[0]
    win_raw_r = race_r / ("shared-raw" if w_r == "lo" else "SHARED-RAW")
    win_man_r = race_r / ("pin-A.json" if w_r == "lo" else "pin-B.json")
    lose_man_r = race_r / ("pin-B.json" if w_r == "lo" else "pin-A.json")
    exp_amt_r = 500000.0 if w_r == "lo" else 575000.0
    assert not lose_man_r.exists() and not lose_man_r.is_symlink()
    assert _run_fresh_verify_subprocess(win_raw_r, win_man_r).returncode == 0
    conn_r, _ = build_warehouse(raw_dir=win_raw_r, manifest_path=win_man_r, db_path=tmp_path / "race_ci_r.duckdb")
    try:
        amt_r = conn_r.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_r) == exp_amt_r
    finally:
        conn_r.close()


def test_case_sensitive_filesystem_preserves_distinct_case_paths_and_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Eleventh-pass P1 companion check: on case-sensitive filesystems (`_is_path_case_insensitive == False`),
    differently cased spellings remain distinct paths, distinct canonical checks, and distinct lock keys.
    """
    monkeypatch.setattr(hydrate_mod, "_is_path_case_insensitive", lambda _p: False)
    d = tmp_path / "cs_sim"
    d.mkdir(parents=True, exist_ok=True)
    (d / "source_manifest.json").write_text("{}", encoding="utf-8")

    assert hydrate_mod._norm_abs_path(d / "SOURCE_MANIFEST.json").name == "SOURCE_MANIFEST.json"
    assert hydrate_mod._norm_abs_path(d / "Raw").name == "Raw"
    assert not hydrate_mod._paths_equal(d / "raw", d / "Raw")
    assert not hydrate_mod._paths_equal(d / "source_manifest.json", d / "SOURCE_MANIFEST.json")
    assert not hydrate_mod._is_canonical_snapshot_layout(d / "Raw", d / "source_manifest.json")
    assert not hydrate_mod._is_canonical_snapshot_layout(d / "raw", d / "SOURCE_MANIFEST.json")
    assert hydrate_mod._canonical_raw_dir_is_owned(d / "Raw") is None
    assert hydrate_mod._path_lock_file(d / "shared-pin.json", "manifest") != hydrate_mod._path_lock_file(
        d / "SHARED-PIN.json", "manifest"
    )
    assert hydrate_mod._path_lock_file(d / "raw", "raw") != hydrate_mod._path_lock_file(d / "Raw", "raw")
    cs_canon = {
        str(p)
        for p in hydrate_mod._hydrate_writer_lock_files(
            hydrate_mod._norm_abs_path(d / "raw"),
            hydrate_mod._norm_abs_path(d / "source_manifest.json"),
            hydrate_mod._custom_provenance_path(hydrate_mod._norm_abs_path(d / "source_manifest.json")),
        )
    }
    cs_upper = {
        str(p)
        for p in hydrate_mod._hydrate_writer_lock_files(
            hydrate_mod._norm_abs_path(tmp_path / "alt_raw"),
            hydrate_mod._norm_abs_path(d / "SOURCE_MANIFEST.json"),
            hydrate_mod._custom_provenance_path(hydrate_mod._norm_abs_path(d / "SOURCE_MANIFEST.json")),
        )
    }
    assert cs_canon.isdisjoint(cs_upper)


def test_direct_generation_manifest_link_cannot_bypass_current_commit_point(tmp_path: Path) -> None:
    """Twelfth-pass P1 regression: `_link_targets_path` MUST preserve the `current` component rather than
    resolving through `current`. Replacing a custom manifest (or raw) symlink with a direct link to Gen A's
    concrete generation directory MUST NOT count as bound through `current`; attempting to re-pin to Gen B
    MUST fail before advancing `current` (never leaving mixed raw=B / manifest=A), and fresh CLI verify +
    DuckDB MUST still see coherent Snapshot A ($500,000). Legitimate case-aliased `CURRENT` links remain valid.
    """
    post_500 = _make_mock_api_post_fn(mutate_first_nih_title="COMMIT POINT A", override_first_nih_amount=500000.0)
    post_575 = _make_mock_api_post_fn(mutate_first_nih_title="COMMIT POINT B", override_first_nih_amount=575000.0)

    work = tmp_path.resolve() / "direct_gen_link"
    c_raw = work / "raw-A"
    c_man = work / "pin.json"
    hydrate_all(raw_dir=c_raw, manifest_path=c_man, write_manifest=True, post_fn=post_500)
    snap_a = resolve_active_snapshot(c_raw, c_man)
    assert snap_a.snapshots_dir is not None and snap_a.generation_id is not None
    cur_link = snap_a.snapshots_dir / CURRENT_LINK_NAME
    cur_target_before = os.readlink(cur_link)

    # Confirm legitimate case-aliased `CURRENT` link still matches on case-insensitive volumes
    if hydrate_mod._is_path_case_insensitive(work):
        alias_link = work / "alias_case_manifest.json"
        os.symlink(
            os.path.relpath(snap_a.snapshots_dir / "CURRENT" / "SOURCE_MANIFEST.JSON", work),
            alias_link,
        )
        assert hydrate_mod._link_targets_path(alias_link, cur_link / "source_manifest.json") is True
        alias_link.unlink()

    # 1. Replace `pin.json` symlink with a direct link to Gen A's concrete `source_manifest.json` (bypassing `current`)
    c_man.unlink()
    direct_man_rel = os.path.relpath(snap_a.manifest_path, c_man.parent)
    os.symlink(direct_man_rel, c_man)
    assert os.readlink(c_man) == direct_man_rel
    assert hydrate_mod._link_targets_path(c_man, cur_link / "source_manifest.json") is False
    assert _run_fresh_verify_subprocess(c_raw, c_man).returncode == 0

    # Re-pin attempt MUST fail closed before advancing `current` (both in-process and subprocess with SIGKILL hook)
    with pytest.raises(ManifestError, match="Manifest ownership conflict"):
        hydrate_all(raw_dir=c_raw, manifest_path=c_man, write_manifest=True, post_fn=post_575)
    sub = _spawn_custom_sigkill_repin(
        tmp_path.resolve(),
        tag="direct_gen_p1",
        custom_raw=c_raw,
        custom_manifest=c_man,
        new_first_amount=575000.0,
        new_title="COMMIT POINT B",
        kill_step="after_current_switch",
    )
    assert sub.returncode != 0 and sub.returncode != -signal.SIGKILL
    assert os.readlink(cur_link) == cur_target_before
    assert os.readlink(c_man) == direct_man_rel

    # Fresh CLI verify & DuckDB build MUST still see coherent Snapshot A ($500,000)!
    res_v = _run_fresh_verify_subprocess(c_raw, c_man)
    assert res_v.returncode == 0, res_v.stderr
    conn_a, _ = build_warehouse(raw_dir=c_raw, manifest_path=c_man, db_path=tmp_path / "p1_direct_a.duckdb")
    try:
        amt_a = conn_a.execute(
            "SELECT award_amount FROM raw_nih_projects WHERE source_institution_slug = 'umich' AND fiscal_year = 2022"
        ).fetchone()[0]
        assert float(amt_a) == 500000.0
    finally:
        conn_a.close()

    # 2. Symmetric check: direct link on `raw-A` to concrete `gen_.../raw` ALSO fails `_link_targets_path` & rejects re-pin
    c_man.unlink()
    os.symlink(os.path.relpath(cur_link / "source_manifest.json", c_man.parent), c_man)
    c_raw.unlink()
    os.symlink(os.path.relpath(snap_a.raw_dir, c_raw.parent), c_raw)
    assert hydrate_mod._link_targets_path(c_raw, cur_link / "raw") is False
    with pytest.raises(ManifestError, match="Raw-directory ownership conflict"):
        hydrate_all(raw_dir=c_raw, manifest_path=c_man, write_manifest=True, post_fn=post_575)
    assert os.readlink(cur_link) == cur_target_before
    assert _run_fresh_verify_subprocess(c_raw, c_man).returncode == 0


def test_recover_canonical_mirrors_promptly_reports_fifo_obstruction_without_hanging(tmp_path: Path) -> None:
    """Twelfth-pass P2 regression: path normalization MUST NOT block when a FIFO (named pipe) occupies
    canonical `data/raw` with no writer. Bounded subprocess `recover-mirrors` MUST exit promptly with a
    nonzero obstruction error while preserving the FIFO, both tracked mirrors, and `snapshots/current`,
    and while preserving leaf-symlink canonicalization behavior.
    """
    if not hasattr(os, "mkfifo"):
        pytest.skip("Platform does not support os.mkfifo")

    post_a = _make_mock_api_post_fn(mutate_first_nih_title="FIFO GEN A", override_first_nih_amount=500000.0)
    post_b = _make_mock_api_post_fn(mutate_first_nih_title="FIFO GEN B", override_first_nih_amount=575000.0)

    data_dir = tmp_path.resolve() / "fifo_obstruct" / "data"
    raw_dir = data_dir / "raw"
    manifest_path = data_dir / "source_manifest.json"
    prov_path = data_dir / "PROVENANCE.md"

    hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=True, post_fn=post_a)
    stale_man_bytes = manifest_path.read_bytes()
    stale_prov_bytes = prov_path.read_bytes()

    hydrate_all(raw_dir=raw_dir, manifest_path=manifest_path, write_manifest=True, post_fn=post_b)
    cur_link = data_dir / SNAPSHOTS_DIR_NAME / CURRENT_LINK_NAME
    cur_target_before = os.readlink(cur_link)

    # Plant stale tracked mirrors and replace `data/raw` symlink with a FIFO (no writer!)
    manifest_path.write_bytes(stale_man_bytes)
    prov_path.write_bytes(stale_prov_bytes)
    raw_dir.unlink()
    os.mkfifo(raw_dir)
    assert stat.S_ISFIFO(os.lstat(raw_dir).st_mode)

    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_ROOT)
    cli = subprocess.run(
        [
            sys.executable,
            "-m",
            "federal_grant_audit.hydrate",
            "recover-mirrors",
            "--raw-dir",
            str(raw_dir),
            "--manifest",
            str(manifest_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=5.0,
    )
    assert cli.returncode != 0
    assert "obstruction" in (cli.stderr + cli.stdout).lower()
    assert stat.S_ISFIFO(os.lstat(raw_dir).st_mode)
    assert manifest_path.read_bytes() == stale_man_bytes
    assert prov_path.read_bytes() == stale_prov_bytes
    assert os.readlink(cur_link) == cur_target_before

    # Verify leaf-symlink canonicalization is still preserved (broken symlink not dereferenced)
    broken_link = data_dir / "BrokenLeafLink"
    os.symlink("does_not_exist_target", broken_link)
    if hydrate_mod._is_path_case_insensitive(data_dir):
        assert hydrate_mod._norm_abs_path(data_dir / "brokenleaflink").name == "BrokenLeafLink"
    else:
        assert hydrate_mod._norm_abs_path(broken_link).name == "BrokenLeafLink"
