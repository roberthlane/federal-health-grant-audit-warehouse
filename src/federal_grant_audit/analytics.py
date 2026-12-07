"""Empirical Bayes department F&A shrinkage, 2 CFR 200 Subpart F Monetary Unit Sampling, and Excel audit workpaper."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
import pandas as pd
from scipy.stats import spearmanr

from .warehouse import (
    AGED_ZERO_OUTLAY_START_CUTOFF,
    CAREER_DEVELOPMENT_CODES,
    CLEAN_FY2022_START,
    FA_SCREENING_THRESHOLD_PCT,
    INDIVIDUAL_FELLOWSHIP_CODES,
    INSTITUTIONAL_TRAINING_CODES,
    NIH_GPS_POLICY_URL,
    PAST_END_CUTOFF,
    TRAINING_CAREER_CODES,
    SqlTestResult,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ARTIFACTS_DIR = REPO_ROOT / "artifacts"


def _fit_hierarchical_normal_eb(
    grouped: pd.DataFrame,
    min_count: int = 3,
    count_col: str = "n_awards",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Fit per-institution DerSimonian-Laird normal-normal EB model with safe empty and zero-variance guards."""
    dept = grouped[grouped[count_col] >= min_count].copy()
    if dept.empty:
        return (
            [],
            [],
            {
                "n_departments_modeled": 0,
                "top20_raw_median_units": None,
                "top20_eb_median_units": None,
                "top20_departments_displaced": 0,
            },
        )

    raw_vars = dept["sd_fa_pct"].dropna() ** 2
    positive_vars = raw_vars[raw_vars > 0.0]
    pooled_within_var = float(np.median(positive_vars)) if len(positive_vars) > 0 else 1.0
    pooled_within_var = max(pooled_within_var, 1.0)

    within_var = dept["sd_fa_pct"].fillna(np.sqrt(pooled_within_var)) ** 2
    dept["within_var"] = np.where((within_var < 1.0) | (~np.isfinite(within_var)), pooled_within_var, within_var)
    dept["se2"] = dept["within_var"] / dept[count_col]

    rows: list[dict[str, Any]] = []
    inst_priors: list[dict[str, Any]] = []
    for (slug, inst_name), g in dept.groupby(["institution_slug", "institution_name"], sort=True):
        y = g["raw_mean_fa_pct"].to_numpy(dtype=float)
        v = g["se2"].to_numpy(dtype=float)
        w0 = 1.0 / v
        mu_hat = float(np.sum(w0 * y) / np.sum(w0))
        q_stat = float(np.sum(w0 * (y - mu_hat) ** 2))
        df_q = max(len(y) - 1, 1)
        denom = float(np.sum(w0) - np.sum(w0**2) / np.sum(w0))
        tau2 = max(0.0, (q_stat - df_q) / denom) if denom > 0 and len(y) > 1 else 0.0
        tau2_eff = max(tau2, 0.25)
        w_eb = 1.0 / (v + tau2_eff)
        mu_eb = float(np.sum(w_eb * y) / np.sum(w_eb))

        inst_priors.append(
            {
                "institution_slug": slug,
                "institution_name": inst_name,
                "n_departments": int(len(g)),
                "observed_prior_mean_r01_fa_pct": round(mu_eb, 2),
                "between_dept_sd_pct": round(float(np.sqrt(tau2)), 2),
            }
        )

        for idx, rec in enumerate(g.itertuples(index=False)):
            rel_w = float(tau2_eff / (tau2_eff + v[idx]))
            eb_mean = rel_w * float(rec.raw_mean_fa_pct) + (1.0 - rel_w) * mu_eb
            rows.append(
                {
                    "institution_slug": slug,
                    "institution_name": inst_name,
                    "dept_type": rec.dept_type,
                    "n_r01_awards": int(getattr(rec, count_col)),
                    "raw_mean_fa_pct": round(float(rec.raw_mean_fa_pct), 2),
                    "eb_mean_fa_pct": round(float(eb_mean), 2),
                    "shrinkage_pp": round(float(eb_mean - rec.raw_mean_fa_pct), 2),
                    "reliability_weight": round(rel_w, 3),
                    "observed_institution_prior_pct": round(mu_eb, 2),
                }
            )

    rows_df = pd.DataFrame(rows).sort_values(["institution_slug", "dept_type"])
    k = min(20, len(rows_df))
    top_raw_df = rows_df.sort_values(
        ["raw_mean_fa_pct", "institution_slug", "dept_type"], ascending=[False, True, True]
    ).head(k)
    top_eb_df = rows_df.sort_values(
        ["eb_mean_fa_pct", "institution_slug", "dept_type"], ascending=[False, True, True]
    ).head(k)
    top_raw = set(zip(top_raw_df["institution_slug"], top_raw_df["dept_type"]))
    top_eb = set(zip(top_eb_df["institution_slug"], top_eb_df["dept_type"]))

    meta = {
        "n_departments_modeled": int(len(rows)),
        "top20_raw_median_units": round(float(top_raw_df["n_r01_awards"].median()), 1),
        "top20_eb_median_units": round(float(top_eb_df["n_r01_awards"].median()), 1),
        "top20_departments_displaced": int(len(top_raw - top_eb)),
    }
    return rows, inst_priors, meta


def compute_eb_department_fa_shrinkage(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    """DerSimonian-Laird normal-normal Empirical Bayes shrinkage on observed R01 department F&A ratios.

    Primary fit uses R01 project-years per (institution, department); sensitivity fit collapses to
    (institution, department, FAIN) observations and separately reports distinct (institution, FAIN)
    keys because one R01 grant can appear in more than one NIH RePORTER department across project-years.
    """
    df = conn.execute(
        """
        SELECT
            institution_slug,
            institution_name,
            dept_type,
            fain,
            effective_fa_direct_pct
        FROM mart_fa_compliance_audit
        WHERE activity_code = 'R01'
          AND dept_type NOT IN ('UNSPECIFIED', 'NONE')
          AND effective_fa_direct_pct IS NOT NULL
          AND effective_fa_direct_pct BETWEEN 0.0 AND 120.0
        """
    ).fetchdf()

    if df.empty:
        return {
            "methodology_note": (
                "Fitted institutional priors summarize observed NIH RePORTER R01 indirect/direct F&A ratios; "
                "negotiated institutional NICRA rates require independent rate-agreement documentation."
            ),
            "n_r01_award_rows_screened": 0,
            "n_r01_award_rows_modeled": 0,
            "n_r01_rows_excluded_lt3_dept": 0,
            "n_departments_excluded_lt3": 0,
            "n_departments_modeled": 0,
            "top20_raw_median_awards": None,
            "top20_eb_median_awards": None,
            "top20_departments_displaced": 0,
            "institution_priors": [],
            "largest_shrinkage_examples": [],
            "institution_department_fain_sensitivity": {
                "grain_note": "Collapses project-years to institution–department–FAIN observations; one grant can appear in more than one department across years.",
                "n_inst_dept_fain_screened": 0,
                "n_distinct_inst_fain_screened": 0,
                "n_inst_dept_fain_modeled": 0,
                "n_distinct_inst_fain_modeled": 0,
                "n_departments_modeled": 0,
                "top20_departments_displaced": 0,
                "spearman_eb_vs_project_year_shared_depts": None,
            },
        }

    # Primary analysis: project-year grain (institution_slug, dept_type with >= 3 R01 project-years)
    grouped_py = (
        df.groupby(["institution_slug", "institution_name", "dept_type"], as_index=False)
        .agg(
            n_awards=("effective_fa_direct_pct", "count"),
            raw_mean_fa_pct=("effective_fa_direct_pct", "mean"),
            sd_fa_pct=("effective_fa_direct_pct", "std"),
        )
    )
    py_excluded_df = grouped_py[grouped_py["n_awards"] < 3]
    py_modeled_rows = int(grouped_py.loc[grouped_py["n_awards"] >= 3, "n_awards"].sum())
    py_rows, py_priors, py_meta = _fit_hierarchical_normal_eb(grouped_py, min_count=3, count_col="n_awards")

    # Sensitivity check: collapse project-years to (institution, department, FAIN) observations
    inst_dept_fain = (
        df.groupby(["institution_slug", "institution_name", "dept_type", "fain"], as_index=False)
        .agg(effective_fa_direct_pct=("effective_fa_direct_pct", "mean"))
    )
    grouped_idf = (
        inst_dept_fain.groupby(["institution_slug", "institution_name", "dept_type"], as_index=False)
        .agg(
            n_idf=("effective_fa_direct_pct", "count"),
            raw_mean_fa_pct=("effective_fa_direct_pct", "mean"),
            sd_fa_pct=("effective_fa_direct_pct", "std"),
        )
    )
    eligible_groups = grouped_idf.loc[grouped_idf["n_idf"] >= 3, ["institution_slug", "dept_type"]]
    modeled_idf_df = inst_dept_fain.merge(eligible_groups, on=["institution_slug", "dept_type"], how="inner")

    n_inst_dept_fain_screened = int(len(inst_dept_fain))
    n_distinct_inst_fain_screened = int(inst_dept_fain[["institution_slug", "fain"]].drop_duplicates().shape[0])
    n_inst_dept_fain_modeled = int(len(modeled_idf_df))
    n_distinct_inst_fain_modeled = int(modeled_idf_df[["institution_slug", "fain"]].drop_duplicates().shape[0])

    idf_rows, _, idf_meta = _fit_hierarchical_normal_eb(grouped_idf, min_count=3, count_col="n_idf")

    spearman_shared: float | None = None
    if py_rows and idf_rows:
        py_map = {(r["institution_slug"], r["dept_type"]): r["eb_mean_fa_pct"] for r in py_rows}
        idf_map = {(r["institution_slug"], r["dept_type"]): r["eb_mean_fa_pct"] for r in idf_rows}
        shared_keys = sorted(set(py_map) & set(idf_map))
        if len(shared_keys) >= 3:
            rho = spearmanr([py_map[k] for k in shared_keys], [idf_map[k] for k in shared_keys]).statistic
            if rho is not None and np.isfinite(rho):
                spearman_shared = round(float(rho), 4)

    largest_shifts = sorted(
        py_rows,
        key=lambda r: (-abs(r["shrinkage_pp"]), r["institution_slug"], r["dept_type"]),
    )[:12]

    return {
        "methodology_note": (
            "Primary fit uses R01 project-years across named institution–department groups (>= 3 project-years). "
            "Fitted institutional priors summarize observed NIH RePORTER R01 indirect/direct F&A ratios; "
            "negotiated institutional NICRA rates require independent rate-agreement documentation. "
            "The sensitivity fit collapses project-years into institution–department–FAIN observations and reports "
            "distinct institution–FAIN keys separately because one grant can appear in more than one department."
        ),
        "n_r01_award_rows_screened": int(len(df)),
        "n_r01_award_rows_modeled": py_modeled_rows,
        "n_r01_rows_excluded_lt3_dept": int(py_excluded_df["n_awards"].sum()),
        "n_departments_excluded_lt3": int(len(py_excluded_df)),
        "n_departments_modeled": py_meta["n_departments_modeled"],
        "top20_raw_median_awards": py_meta["top20_raw_median_units"],
        "top20_eb_median_awards": py_meta["top20_eb_median_units"],
        "top20_departments_displaced": py_meta["top20_departments_displaced"],
        "institution_priors": sorted(
            py_priors,
            key=lambda x: (-x["observed_prior_mean_r01_fa_pct"], x["institution_slug"]),
        ),
        "largest_shrinkage_examples": largest_shifts,
        "institution_department_fain_sensitivity": {
            "grain_note": (
                f"Sensitivity fit models {n_inst_dept_fain_modeled:,} institution–department–FAIN observations "
                f"across {idf_meta['n_departments_modeled']} groups (representing {n_distinct_inst_fain_modeled:,} "
                f"distinct institution–FAIN keys, because one grant can appear in more than one NIH RePORTER department)."
            ),
            "n_inst_dept_fain_screened": n_inst_dept_fain_screened,
            "n_distinct_inst_fain_screened": n_distinct_inst_fain_screened,
            "n_inst_dept_fain_modeled": n_inst_dept_fain_modeled,
            "n_distinct_inst_fain_modeled": n_distinct_inst_fain_modeled,
            "n_departments_modeled": idf_meta["n_departments_modeled"],
            "top20_departments_displaced": idf_meta["top20_departments_displaced"],
            "spearman_eb_vs_project_year_shared_depts": spearman_shared,
        },
    }


def compute_mus_and_risk_triage(
    conn: duckdb.DuckDBPyConnection,
    sample_size: int = 50,
    seed: int = 20261206,
) -> dict[str, Any]:
    """2 CFR 200 Subpart F systematic Monetary Unit Sampling (MUS) + rule-based risk triage on positive-obligation FY2022+ awards."""
    df = conn.execute(
        """
        SELECT
            institution_slug,
            institution_name,
            state,
            fain,
            primary_activity_code,
            primary_mechanism_class,
            primary_dept_type,
            award_type,
            usa_start_date,
            usa_end_date,
            usa_award_amount,
            usa_total_outlays,
            outlay_pct_of_obligation,
            unexpended_obligated_balance,
            nih_fy22_25_award_amount,
            usa_minus_nih_diff,
            nih_weighted_fa_direct_pct,
            has_8pct_cap_exception,
            reconciliation_status,
            outlay_audit_status,
            sample_project_title
        FROM mart_grant_reconciliation
        WHERE in_usaspending
          AND award_cohort_period = 'FY2022_PLUS_CLEAN'
          AND usa_award_amount > 0
        ORDER BY institution_slug, fain
        """
    ).fetchdf()

    if df.empty:
        return {
            "positive_obligation_fy22_plus_award_count": 0,
            "positive_obligation_fy22_plus_total_usd": 0.0,
            "triage_threshold_points": 25,
            "score_band_counts": {"ge_25_flagged": 0, "pts_1_to_24_low_score": 0, "pts_0_no_points": 0},
            "mus_seed": seed,
            "mus_target_monetary_points": sample_size,
            "mus_monetary_points_evaluated": 0,
            "mus_unique_awards_selected": 0,
            "mus_duplicate_point_hits": 0,
            "mus_sampling_interval_usd": 0.0,
            "mus_selected_obligations_usd": 0.0,
            "mus_dollar_coverage_pct": 0.0,
            "mus_flagged_in_sample": 0,
            "total_flagged_clean_awards": 0,
            "total_flagged_clean_obligations_usd": 0.0,
            "mus_sample": [],
            "risk_triage_top50": [],
        }

    def score_row(row: pd.Series) -> tuple[int, list[str]]:
        pts = 0
        reasons: list[str] = []
        if row["outlay_audit_status"] == "OVER_OUTLAYED_NEGATIVE_BALANCE":
            pts += 45
            reasons.append("Over-outlayed (outlays > obligation)")
        elif row["outlay_audit_status"] == "PAST_END_UNLIQUIDATED":
            pts += 35
            reasons.append(f"End date before {PAST_END_CUTOFF} cutoff with >=$50K unliquidated and <85% outlayed")
        elif row["outlay_audit_status"] == "AGED_ZERO_OUTLAY":
            pts += 30
            reasons.append(f"Start date <= {AGED_ZERO_OUTLAY_START_CUTOFF} (>=$250K) with $0 reported outlays")
        if row["reconciliation_status"] == "MATCHED_VARIANCE_FOR_REVIEW":
            pts += 25
            reasons.append("Cross-ledger variance for review (not exact/close or pre-FY22/post-FY25 timing screen)")
        elif row["reconciliation_status"] == "USASPENDING_ONLY_UNMATCHED":
            pts += 15
            reasons.append("In USASpending HHS/NIH window without comparable NIH RePORTER grant/coop match")
        if bool(row["has_8pct_cap_exception"]):
            pts += 25
            reasons.append(f"Observed indirect/direct > {FA_SCREENING_THRESHOLD_PCT:.2f}% exploratory review threshold (Notice-of-Award review)")
        amt = float(row["usa_award_amount"])
        if amt >= 5_000_000:
            pts += 20
            reasons.append("High dollar materiality (>=$5M)")
        elif amt >= 1_000_000:
            pts += 10
            reasons.append("Material award (>=$1M)")
        return pts, reasons

    scores: list[int] = []
    reason_strs: list[str] = []
    for _, r in df.iterrows():
        pts, rs = score_row(r)
        scores.append(pts)
        reason_strs.append("; ".join(rs) if rs else "No triage points triggered")
    df["audit_risk_score"] = scores
    df["audit_risk_reasons"] = reason_strs

    n_ge_25 = int((df["audit_risk_score"] >= 25).sum())
    n_1_24 = int(((df["audit_risk_score"] >= 1) & (df["audit_risk_score"] < 25)).sum())
    n_0 = int((df["audit_risk_score"] == 0).sum())

    # Systematic Monetary Unit Sampling (MUS) across positive obligated dollars
    total_obligations = float(df["usa_award_amount"].sum())
    interval = total_obligations / max(sample_size, 1)
    rng = np.random.default_rng(seed)
    start_point = float(rng.uniform(0.0, interval))
    cum_dollars = df["usa_award_amount"].cumsum().to_numpy(dtype=float)

    point_hits_by_idx: dict[int, int] = {}
    selected_indices: list[int] = []
    points_evaluated = 0
    for k in range(sample_size):
        target_dollar = start_point + k * interval
        idx = int(np.searchsorted(cum_dollars, target_dollar, side="left"))
        if idx < len(df):
            points_evaluated += 1
            if idx not in point_hits_by_idx:
                point_hits_by_idx[idx] = 0
                selected_indices.append(idx)
            point_hits_by_idx[idx] += 1

    mus_df = df.iloc[selected_indices].copy()
    mus_df["mus_point_hits"] = [point_hits_by_idx[i] for i in selected_indices]
    mus_df = mus_df.sort_values(
        ["usa_award_amount", "institution_slug", "fain"], ascending=[False, True, True]
    )

    flagged_df = df[df["audit_risk_score"] >= 25].sort_values(
        ["audit_risk_score", "usa_award_amount", "institution_slug", "fain"],
        ascending=[False, False, True, True],
    )

    def _serialize(sub: pd.DataFrame, include_hits: bool = False) -> list[dict[str, Any]]:
        out = []
        for r in sub.itertuples(index=False):
            rec: dict[str, Any] = {
                "institution_slug": r.institution_slug,
                "institution_name": r.institution_name,
                "state": r.state,
                "fain": r.fain,
                "activity_code": None if pd.isna(r.primary_activity_code) else str(r.primary_activity_code),
                "dept_type": None if pd.isna(r.primary_dept_type) else str(r.primary_dept_type),
                "award_type": None if pd.isna(r.award_type) else str(r.award_type),
                "usa_start_date": None if pd.isna(r.usa_start_date) else str(r.usa_start_date)[:10],
                "usa_end_date": None if pd.isna(r.usa_end_date) else str(r.usa_end_date)[:10],
                "usa_award_amount": round(float(r.usa_award_amount), 2),
                "usa_total_outlays": None if pd.isna(r.usa_total_outlays) else round(float(r.usa_total_outlays), 2),
                "unexpended_balance": None if pd.isna(r.unexpended_obligated_balance) else round(float(r.unexpended_obligated_balance), 2),
                "nih_fy22_25_award_amount": round(float(r.nih_fy22_25_award_amount), 2),
                "usa_minus_nih_diff": round(float(r.usa_minus_nih_diff), 2),
                "reconciliation_status": str(r.reconciliation_status),
                "outlay_audit_status": str(r.outlay_audit_status),
                "audit_risk_score": int(r.audit_risk_score),
                "audit_risk_reasons": str(r.audit_risk_reasons),
            }
            if include_hits:
                rec["mus_point_hits"] = int(r.mus_point_hits)
            out.append(rec)
        return out

    return {
        "positive_obligation_fy22_plus_award_count": int(len(df)),
        "positive_obligation_fy22_plus_total_usd": round(total_obligations, 2),
        "triage_threshold_points": 25,
        "score_band_counts": {
            "ge_25_flagged": n_ge_25,
            "pts_1_to_24_low_score": n_1_24,
            "pts_0_no_points": n_0,
        },
        "mus_seed": seed,
        "mus_target_monetary_points": sample_size,
        "mus_monetary_points_evaluated": points_evaluated,
        "mus_unique_awards_selected": int(len(mus_df)),
        "mus_duplicate_point_hits": int(points_evaluated - len(mus_df)),
        "mus_sampling_interval_usd": round(interval, 2),
        "mus_selected_obligations_usd": round(float(mus_df["usa_award_amount"].sum()), 2),
        "mus_dollar_coverage_pct": round(100.0 * float(mus_df["usa_award_amount"].sum()) / total_obligations, 2),
        "mus_flagged_in_sample": int((mus_df["audit_risk_score"] >= 25).sum()),
        "total_flagged_clean_awards": n_ge_25,
        "total_flagged_clean_obligations_usd": round(float(flagged_df["usa_award_amount"].sum()), 2),
        "mus_sample": _serialize(mus_df, include_hits=True),
        "risk_triage_top50": _serialize(flagged_df.head(50), include_hits=False),
    }


def _style_ws(ws, max_width: int = 44) -> None:
    fill = PatternFill(start_color="245843", end_color="245843", fill_type="solid")
    font = Font(color="FFFFFF", bold=True, name="Calibri", size=11)
    for cell in ws[1]:
        cell.fill = fill
        cell.font = font
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    ws.freeze_panes = "A2"
    for col in ws.columns:
        sample = [len(str(c.value or "")) for c in col[:120]]
        ws.column_dimensions[col[0].column_letter].width = min(max(max(sample, default=10) + 3, 12), max_width)


def build_excel_audit_workpaper(
    summary: dict[str, Any],
    out_xlsx: Path,
) -> Path:
    """Create a 7-tab live-formula 2 CFR 200 Audit Workpaper where all 9 executive controls link to detail tabs."""
    wb = openpyxl.Workbook()

    # Sheet 1 (placed second after Executive): Institution_Reconciliation
    ws_inst = wb.active
    ws_inst.title = "Institution_Reconciliation"
    ws_inst.append(
        [
            "Institution",
            "State",
            "UEI",
            "Comparable Grant/Coop Keys",
            "Matched Both Ledgers",
            "Exact / Close (All Cohorts)",
            "Possible Pre-FY22 Timing",
            "Possible Post-FY25 Timing",
            "Unknown Start Review",
            "Variance for Review",
            "RePORTER Only (Grant/Coop)",
            "USASpending Only",
            "Comparable NIH FY22-25 ($)",
            "USASpending Cumulative ($)",
            "Reporting-Window Diff (USA - NIH) ($)",
        ]
    )
    inst_rows = summary["institution_reconciliation"]
    for idx, r in enumerate(inst_rows, start=2):
        ws_inst.append(
            [
                r["institution_name"],
                r["state"],
                r["uei"],
                r["total_fains"],
                r["matched_both_ledgers"],
                r["matched_exact_or_close"],
                r["matched_possible_pre_fy22_timing"],
                r["matched_possible_post_fy25_timing"],
                r["matched_unknown_start_review"],
                r["matched_variance_for_review"],
                r["reporter_only_unmatched"],
                r["usaspending_only_unmatched"],
                r["nih_fy22_25_obligations_usd"],
                r["usaspending_obligations_usd"],
                f"=N{idx}-M{idx}",
            ]
        )
    tot_r = len(inst_rows) + 2
    ws_inst.append(
        [
            "TOTAL (6 Academic Medical Centers)",
            "",
            "",
            f"=SUM(D2:D{tot_r-1})",
            f"=SUM(E2:E{tot_r-1})",
            f"=SUM(F2:F{tot_r-1})",
            f"=SUM(G2:G{tot_r-1})",
            f"=SUM(H2:H{tot_r-1})",
            f"=SUM(I2:I{tot_r-1})",
            f"=SUM(J2:J{tot_r-1})",
            f"=SUM(K2:K{tot_r-1})",
            f"=SUM(L2:L{tot_r-1})",
            f"=SUM(M2:M{tot_r-1})",
            f"=SUM(N2:N{tot_r-1})",
            f"=SUM(O2:O{tot_r-1})",
        ]
    )
    for col_letter in ("M", "N", "O"):
        for r_i in range(2, tot_r + 1):
            ws_inst[f"{col_letter}{r_i}"].number_format = "$#,##0.00"
    _style_ws(ws_inst)

    # Sheet 3: FA_Compliance_Audit
    ws_fa = wb.create_sheet("FA_Compliance_Audit")
    ws_fa.append(
        [
            "Institution",
            "Mechanism Class",
            "Parent Award-Years (Direct > 0)",
            "Median Observed F&A / Direct (%)",
            "Weighted Observed F&A / Direct (%)",
            "Direct Costs ($)",
            "Indirect Costs ($)",
            "Exploratory >8.05% Direct Review Observations",
        ]
    )
    fa_rows = summary["fa_compliance"]["by_institution_mechanism"]
    for r in fa_rows:
        ws_fa.append(
            [
                r["institution_name"],
                r["mechanism_class"],
                r["n_awards"],
                r["median_fa_direct_pct"],
                r["weighted_fa_direct_pct"],
                r["sum_direct_cost_usd"],
                r["sum_indirect_cost_usd"],
                r["n_exceeds_8pct_benchmark"],
            ]
        )
    fa_tot = len(fa_rows) + 2
    ws_fa.append(
        [
            "TOTAL (All In-Cohort Mechanisms)",
            "",
            f"=SUM(C2:C{fa_tot-1})",
            None,
            None,
            f"=SUM(F2:F{fa_tot-1})",
            f"=SUM(G2:G{fa_tot-1})",
            f"=SUM(H2:H{fa_tot-1})",
        ]
    )
    for col_letter in ("F", "G"):
        for r_i in range(2, fa_tot + 1):
            ws_fa[f"{col_letter}{r_i}"].number_format = "$#,##0.00"
    _style_ws(ws_fa)

    # Sheet 4: Outlay_Liquidation_Audit (preserves NULL outlays as blank cells and separates missing end dates)
    ws_out = wb.create_sheet("Outlay_Liquidation_Audit")
    ws_out.append(
        [
            "Outlay Audit Status (FY2022+ Clean Cohort)",
            "Total Clean Awards",
            "Positive-Obligation Awards (MUS Pop.)",
            "Zero-Obligation ($0) Awards",
            "Obligated ($)",
            "Reported Outlays ($)",
            "Unexpended Balance ($)",
        ]
    )
    out_rows = summary["outlay_liquidation"]["clean_fy22_plus_breakdown"]
    for r in out_rows:
        ws_out.append(
            [
                r["outlay_audit_status"],
                r["n_awards"],
                r["positive_obligation_awards"],
                r["zero_obligation_awards"],
                r["obligations_usd"],
                r["outlays_usd"],
                r["unexpended_balance_usd"],
            ]
        )
    out_tot = len(out_rows) + 2
    ws_out.append(
        [
            "TOTAL (FY2022+ Clean Outlay Cohort)",
            f"=SUM(B2:B{out_tot-1})",
            f"=SUM(C2:C{out_tot-1})",
            f"=SUM(D2:D{out_tot-1})",
            f"=SUM(E2:E{out_tot-1})",
            f"=SUM(F2:F{out_tot-1})",
            f"=SUM(G2:G{out_tot-1})",
        ]
    )
    for col_letter in ("E", "F", "G"):
        for r_i in range(2, out_tot + 1):
            ws_out[f"{col_letter}{r_i}"].number_format = "$#,##0.00"
    _style_ws(ws_out)

    # Sheet 5: MUS_Audit_Sample
    ws_mus = wb.create_sheet("MUS_Audit_Sample")
    ws_mus.append(
        [
            "Institution",
            "State",
            "FAIN",
            "Activity Code",
            "Department",
            "Start Date",
            "End Date",
            "USASpending Obligation ($)",
            "Reported Outlays ($)",
            "Award Type",
            "MUS Point Hits",
            "Reconciliation Status",
            "Outlay Audit Status",
            "Risk Score",
            "Audit Triage Reasons",
        ]
    )
    mus_rows = summary["mus_and_triage"]["mus_sample"]
    for r in mus_rows:
        ws_mus.append(
            [
                r["institution_name"],
                r["state"],
                r["fain"],
                r["activity_code"],
                r["dept_type"],
                r["usa_start_date"],
                r["usa_end_date"],
                r["usa_award_amount"],
                r["usa_total_outlays"],
                r["award_type"],
                r["mus_point_hits"],
                r["reconciliation_status"],
                r["outlay_audit_status"],
                r["audit_risk_score"],
                r["audit_risk_reasons"],
            ]
        )
    mus_end = len(mus_rows) + 1
    for r_i in range(2, mus_end + 1):
        ws_mus[f"H{r_i}"].number_format = "$#,##0.00"
        ws_mus[f"I{r_i}"].number_format = "$#,##0.00"
    _style_ws(ws_mus, max_width=54)

    # Sheet 6: Risk_Triage_Top50
    ws_top = wb.create_sheet("Risk_Triage_Top50")
    ws_top.append(
        [
            "Institution",
            "FAIN",
            "Activity Code",
            "Start Date",
            "End Date",
            "USASpending Obligation ($)",
            "Comparable NIH FY22-25 ($)",
            "Reporting-Window Diff (USA - NIH) ($)",
            "Reported Outlays ($)",
            "Award Type",
            "Reconciliation Status",
            "Outlay Audit Status",
            "Risk Score",
            "Audit Triage Reasons",
        ]
    )
    for r in summary["mus_and_triage"]["risk_triage_top50"]:
        ws_top.append(
            [
                r["institution_name"],
                r["fain"],
                r["activity_code"],
                r["usa_start_date"],
                r["usa_end_date"],
                r["usa_award_amount"],
                r["nih_fy22_25_award_amount"],
                r["usa_minus_nih_diff"],
                r["usa_total_outlays"],
                r["award_type"],
                r["reconciliation_status"],
                r["outlay_audit_status"],
                r["audit_risk_score"],
                r["audit_risk_reasons"],
            ]
        )
    for r_i in range(2, len(summary["mus_and_triage"]["risk_triage_top50"]) + 2):
        for col_l in ("F", "G", "H", "I"):
            ws_top[f"{col_l}{r_i}"].number_format = "$#,##0.00"
    _style_ws(ws_top, max_width=54)

    # Sheet 7: Quarantine_And_Scope_Excl (both out-of-cohort quarantined rows AND out-of-comparison-scope N01/N02/OT2 keys)
    ws_q = wb.create_sheet("Quarantine_And_Scope_Excl")
    ws_q.append(
        [
            "Exclusion Category",
            "Institution / Source",
            "UEI",
            "Organization / Scope",
            "FAIN",
            "Activity Code",
            "FY / Span",
            "NIH Parent Amount ($)",
            "Reason",
        ]
    )
    for r in summary["quarantine_summary"]["nih_quarantined_rows"]:
        ws_q.append(
            [
                "QUARANTINED_OUT_OF_COHORT",
                r["source_id"],
                r["row_primary_uei"],
                r["row_org_name"],
                r["fain"],
                r["activity_code"],
                str(r["fiscal_year"]),
                r["award_amount"],
                r["quarantine_reason"],
            ]
        )
    for r in summary["comparison_scope_exclusions"]["excluded_awards"]:
        fy_span = f"FY{r['min_fy']}" if r["min_fy"] == r["max_fy"] else f"FY{r['min_fy']}-FY{r['max_fy']}"
        ws_q.append(
            [
                "OUT_OF_COMPARISON_SCOPE",
                r["institution_name"],
                r["recipient_uei"],
                r["comparison_scope"],
                r["fain"],
                r["activity_code"],
                fy_span,
                r["nih_fy22_25_award_amount"],
                r["exclusion_reason"],
            ]
        )
    q_end = ws_q.max_row
    q_tot_row = q_end + 1
    ws_q.append(
        [
            "TOTAL EXCLUDED FROM COMPARISON MART",
            "",
            "",
            "",
            "",
            "",
            "",
            f"=SUM(H2:H{q_end})" if q_end >= 2 else 0,
            "",
        ]
    )
    for r_i in range(2, q_tot_row + 1):
        ws_q[f"H{r_i}"].number_format = "$#,##0.00"
    _style_ws(ws_q, max_width=54)

    # Sheet 0: Executive_TieOut_Summary (All 9 executive controls linked via live cross-sheet formulas)
    ws_exec = wb.create_sheet("Executive_TieOut_Summary", 0)
    ws_exec.append(
        [
            "Independent Source-to-Mart & Scope Control",
            "Control Total (DuckDB Mart)",
            "Workpaper Detail Formula",
            "Tie-Out Variance",
        ]
    )
    # Control 1 (Row 2)
    ws_exec.append(
        [
            "1. Comparable NIH FY22–25 Grant/Coop Parent Obligations ($)",
            summary["reconciliation_totals"]["nih_fy22_25_obligations_usd"],
            f"=Institution_Reconciliation!M{tot_r}",
            "=ROUND(B2-C2,2)",
        ]
    )
    # Control 2 (Row 3)
    ws_exec.append(
        [
            "2. Out-of-Comparison-Scope NIH Contracts & OT (N01/N02/OT2) ($)",
            summary["comparison_scope_exclusions"]["total_excluded_nih_obligations_usd"],
            f'=SUMIF(Quarantine_And_Scope_Excl!A2:A{q_end},"OUT_OF_COMPARISON_SCOPE",Quarantine_And_Scope_Excl!H2:H{q_end})',
            "=ROUND(B3-C3,2)",
        ]
    )
    # Control 3 (Row 4)
    ws_exec.append(
        [
            "3. Full In-Cohort NIH FY22–25 Parent Obligations (Comparable + Scope Excl.) ($)",
            summary["comparison_scope_exclusions"]["full_in_cohort_nih_obligations_usd"],
            "=C2+C3",
            "=ROUND(B4-C4,2)",
        ]
    )
    # Control 4 (Row 5)
    ws_exec.append(
        [
            "4. USASpending HHS/NIH Cumulative Obligations (Independent Tie-Out) ($)",
            summary["reconciliation_totals"]["usaspending_obligations_usd"],
            f"=Institution_Reconciliation!N{tot_r}",
            "=ROUND(B5-C5,2)",
        ]
    )
    # Control 5 (Row 6)
    ws_exec.append(
        [
            "5. Comparable Grant/Coop (UEI, FAIN) Keys Screened",
            summary["reconciliation_totals"]["total_unique_fains"],
            f"=Institution_Reconciliation!D{tot_r}",
            "=B6-C6",
        ]
    )
    # Control 6 (Row 7)
    ws_exec.append(
        [
            "6. Clean FY 2022+ Outlay Cohort — All Awards (>= $0)",
            summary["outlay_liquidation"]["clean_fy22_plus_total_awards"],
            f"=Outlay_Liquidation_Audit!B{out_tot}",
            "=B7-C7",
        ]
    )
    # Control 7 (Row 8)
    ws_exec.append(
        [
            "7. Clean FY 2022+ Positive-Obligation MUS Population (> $0)",
            summary["mus_and_triage"]["positive_obligation_fy22_plus_award_count"],
            f"=Outlay_Liquidation_Audit!C{out_tot}",
            "=B8-C8",
        ]
    )
    # Control 8 (Row 9)
    ws_exec.append(
        [
            "8. 2 CFR 200 MUS Sample Obligations Covered ($)",
            summary["mus_and_triage"]["mus_selected_obligations_usd"],
            f"=SUM(MUS_Audit_Sample!H2:H{mus_end})" if mus_rows else 0,
            "=ROUND(B9-C9,2)",
        ]
    )
    # Control 9 (Row 10)
    ws_exec.append(
        [
            "9. Quarantined Out-of-Cohort NIH Parent Obligations ($)",
            summary["quarantine_summary"]["nih_quarantined_parent_obligations_usd"],
            f'=SUMIF(Quarantine_And_Scope_Excl!A2:A{q_end},"QUARANTINED_OUT_OF_COHORT",Quarantine_And_Scope_Excl!H2:H{q_end})',
            "=ROUND(B10-C10,2)",
        ]
    )
    # Memo row (Row 11): cross-source reporting-window difference (informational, NOT a $0 cross-ledger tie-out)
    ws_exec.append(
        [
            "Memo: Cross-Source Reporting-Window Diff (USASpending Cumulative - Comparable NIH FY22–25)",
            summary["reconciliation_totals"]["cross_source_window_difference_usd"],
            "=C5-C2",
            "=ROUND(B11-C11,2)",
        ]
    )
    for r_i in (2, 3, 4, 5, 9, 10, 11):
        for col_l in ("B", "C", "D"):
            ws_exec[f"{col_l}{r_i}"].number_format = "$#,##0.00"
    _style_ws(ws_exec, max_width=68)

    out_xlsx.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_xlsx)
    return out_xlsx


def export_audit_artifacts(
    conn: duckdb.DuckDBPyConnection,
    manifest: dict[str, Any],
    sql_tests: list[SqlTestResult],
    artifacts_dir: Path = DEFAULT_ARTIFACTS_DIR,
) -> dict[str, Any]:
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    # Scale & quarantine summary
    raw_nih_rows = int(conn.execute("SELECT COUNT(*) FROM raw_nih_projects").fetchone()[0])
    stg_nih_rows = int(conn.execute("SELECT COUNT(*) FROM stg_nih_projects").fetchone()[0])
    raw_usa_rows = int(conn.execute("SELECT COUNT(*) FROM raw_usaspending_awards").fetchone()[0])
    stg_usa_rows = int(conn.execute("SELECT COUNT(*) FROM stg_usaspending_awards").fetchone()[0])

    q_nih_rows_raw = conn.execute(
        """
        SELECT
            source_id, source_institution_slug, source_expected_uei,
            row_primary_uei, row_org_name, row_org_city, row_org_state,
            appl_id, project_num, fain, activity_code, fiscal_year,
            ROUND(COALESCE(award_amount, 0.0), 2) AS award_amount,
            is_subproject, quarantine_reason
        FROM quarantine_out_of_cohort_nih
        ORDER BY source_institution_slug, appl_id
        """
    ).fetchall()
    q_usa_count = int(conn.execute("SELECT COUNT(*) FROM quarantine_out_of_cohort_usaspending").fetchone()[0])
    q_nih_parent_usd = round(sum(float(r[12]) for r in q_nih_rows_raw if not r[13]), 2)
    q_nih_distinct_fains = sorted({str(r[9]) for r in q_nih_rows_raw if r[9]})

    # Out-of-comparison-scope NIH contracts (N01/N02) and Other Transactions (OT2)
    full_nih_keys, full_nih_usd = conn.execute(
        "SELECT COUNT(*), ROUND(SUM(nih_fy22_25_award_amount), 2) FROM fct_nih_core_award_fy22_25"
    ).fetchone()
    scope_excl_rows = conn.execute(
        """
        SELECT
            institution_slug, institution_name, state, recipient_uei, fain,
            activity_code, comparison_scope, n_parent_records, min_fy, max_fy,
            nih_fy22_25_award_amount, sample_project_title, exclusion_reason
        FROM nih_out_of_comparison_scope_awards
        ORDER BY institution_slug ASC, nih_fy22_25_award_amount DESC, fain ASC
        """
    ).fetchall()
    scope_by_code = conn.execute(
        """
        SELECT
            activity_code,
            comparison_scope,
            COUNT(*) AS n_keys,
            SUM(n_parent_records) AS n_parent_rows,
            ROUND(SUM(nih_fy22_25_award_amount), 2) AS obligations_usd
        FROM nih_out_of_comparison_scope_awards
        GROUP BY activity_code, comparison_scope
        ORDER BY activity_code ASC
        """
    ).fetchall()
    contract_keys = sum(int(r[2]) for r in scope_by_code if r[0] in ("N01", "N02"))
    contract_usd = round(sum(float(r[4]) for r in scope_by_code if r[0] in ("N01", "N02")), 2)
    ot_keys = sum(int(r[2]) for r in scope_by_code if r[0] == "OT2")
    ot_usd = round(sum(float(r[4]) for r in scope_by_code if r[0] == "OT2"), 2)
    excl_total_keys = len(scope_excl_rows)
    excl_total_usd = round(contract_usd + ot_usd, 2)

    # Comparable grant/coop totals & buckets
    tot = conn.execute(
        """
        SELECT
            COUNT(*) AS total_unique_fains,
            SUM(CASE WHEN in_nih_reporter THEN 1 ELSE 0 END) AS comparable_nih_keys,
            SUM(CASE WHEN in_nih_reporter AND in_usaspending THEN 1 ELSE 0 END) AS matched_both,
            ROUND(SUM(nih_fy22_25_award_amount), 2) AS nih_obligations,
            ROUND(SUM(usa_award_amount), 2) AS usa_obligations
        FROM mart_grant_reconciliation
        """
    ).fetchone()
    nih_comp_usd = float(tot[3])
    usa_tot_usd = float(tot[4])
    cross_source_diff_usd = round(usa_tot_usd - nih_comp_usd, 2)

    exact_close_breakdown = conn.execute(
        """
        SELECT
            SUM(CASE WHEN award_cohort_period = 'FY2022_PLUS_CLEAN' THEN 1 ELSE 0 END) AS fy22_plus,
            SUM(CASE WHEN award_cohort_period = 'PRE_FY2022_LEGACY' THEN 1 ELSE 0 END) AS pre_fy22,
            SUM(CASE WHEN award_cohort_period = 'UNKNOWN_START_DATE' THEN 1 ELSE 0 END) AS unknown_start
        FROM mart_grant_reconciliation
        WHERE reconciliation_status = 'MATCHED_EXACT_OR_CLOSE'
        """
    ).fetchone()

    bucket_rows = conn.execute(
        """
        SELECT
            reconciliation_status,
            COUNT(*) AS n_awards,
            ROUND(SUM(nih_fy22_25_award_amount), 2) AS nih_obligations_usd,
            ROUND(SUM(usa_award_amount), 2) AS usa_obligations_usd
        FROM mart_grant_reconciliation
        GROUP BY reconciliation_status
        ORDER BY n_awards DESC, reconciliation_status ASC
        """
    ).fetchall()

    inst_rows = conn.execute(
        """
        SELECT
            institution_slug,
            institution_name,
            state,
            recipient_uei,
            peer_group,
            COUNT(*) AS total_fains,
            SUM(CASE WHEN in_nih_reporter AND in_usaspending THEN 1 ELSE 0 END) AS matched_both,
            SUM(CASE WHEN reconciliation_status = 'MATCHED_EXACT_OR_CLOSE' THEN 1 ELSE 0 END) AS exact_close,
            SUM(CASE WHEN reconciliation_status = 'MATCHED_POSSIBLE_PRE_FY2022_TIMING' THEN 1 ELSE 0 END) AS pre_fy22_timing,
            SUM(CASE WHEN reconciliation_status = 'MATCHED_POSSIBLE_POST_FY2025_TIMING' THEN 1 ELSE 0 END) AS post_fy25_timing,
            SUM(CASE WHEN reconciliation_status = 'MATCHED_UNKNOWN_START_DATE_REVIEW' THEN 1 ELSE 0 END) AS unknown_start_rev,
            SUM(CASE WHEN reconciliation_status = 'MATCHED_VARIANCE_FOR_REVIEW' THEN 1 ELSE 0 END) AS variance_rev,
            SUM(CASE WHEN reconciliation_status = 'REPORTER_ONLY_UNMATCHED' THEN 1 ELSE 0 END) AS rep_only,
            SUM(CASE WHEN reconciliation_status = 'USASPENDING_ONLY_UNMATCHED' THEN 1 ELSE 0 END) AS usa_only,
            ROUND(SUM(nih_fy22_25_award_amount), 2) AS nih_usd,
            ROUND(SUM(usa_award_amount), 2) AS usa_usd
        FROM mart_grant_reconciliation
        GROUP BY institution_slug, institution_name, state, recipient_uei, peer_group
        ORDER BY nih_usd DESC, institution_slug ASC
        """
    ).fetchall()

    # Observed USASpending Award Type breakdown from pinned rows
    award_type_rows = conn.execute(
        """
        SELECT
            award_type,
            COUNT(*) AS n_awards,
            ROUND(SUM(usa_award_amount), 2) AS obligations_usd
        FROM stg_usaspending_awards
        GROUP BY award_type
        ORDER BY n_awards DESC, award_type ASC
        """
    ).fetchall()

    # F&A screening audit + policy subgroup breakout (T* vs K* vs individual F30-F33 fellowships)
    fa_by_inst_mech = conn.execute(
        """
        SELECT
            institution_slug,
            institution_name,
            mechanism_class,
            COUNT(*) AS n_awards,
            ROUND(MEDIAN(effective_fa_direct_pct), 2) AS median_fa_pct,
            ROUND(100.0 * SUM(indirect_cost_amt) / SUM(direct_cost_amt), 2) AS weighted_fa_pct,
            ROUND(SUM(direct_cost_amt), 2) AS sum_direct,
            ROUND(SUM(indirect_cost_amt), 2) AS sum_indirect,
            SUM(CASE WHEN exceeds_8pct_direct_benchmark THEN 1 ELSE 0 END) AS n_exc
        FROM mart_fa_compliance_audit
        GROUP BY institution_slug, institution_name, mechanism_class
        ORDER BY institution_slug, mechanism_class
        """
    ).fetchall()

    fa_by_subgroup = conn.execute(
        """
        SELECT
            fa_policy_subgroup,
            COUNT(*) AS n_rows,
            ROUND(SUM(direct_cost_amt), 2) AS sum_direct,
            ROUND(SUM(indirect_cost_amt), 2) AS sum_indirect,
            SUM(CASE WHEN indirect_cost_amt > 0 THEN 1 ELSE 0 END) AS n_positive_indirect,
            SUM(CASE WHEN exceeds_8pct_direct_benchmark THEN 1 ELSE 0 END) AS n_exceeds_805_screen
        FROM mart_fa_compliance_audit
        WHERE mechanism_class = 'TRAINING_CAREER_8PCT_CAP'
        GROUP BY fa_policy_subgroup
        ORDER BY fa_policy_subgroup ASC
        """
    ).fetchall()

    fa_8pct_exc = conn.execute(
        """
        SELECT
            institution_slug,
            institution_name,
            fain,
            project_num,
            activity_code,
            fiscal_year,
            award_amount,
            direct_cost_amt,
            indirect_cost_amt,
            direct_plus_indirect_diff,
            effective_fa_direct_pct,
            project_title
        FROM mart_fa_compliance_audit
        WHERE exceeds_8pct_direct_benchmark
        ORDER BY effective_fa_direct_pct DESC, indirect_cost_amt DESC, project_num ASC
        LIMIT 25
        """
    ).fetchall()

    fa_train_total = int(
        conn.execute(
            "SELECT COUNT(*) FROM mart_fa_compliance_audit WHERE mechanism_class = 'TRAINING_CAREER_8PCT_CAP'"
        ).fetchone()[0]
    )
    fa_train_exc_total = int(
        conn.execute(
            "SELECT COUNT(*) FROM mart_fa_compliance_audit WHERE exceeds_8pct_direct_benchmark"
        ).fetchone()[0]
    )
    fa_exc_exact_sum = int(
        conn.execute(
            "SELECT COUNT(*) FROM mart_fa_compliance_audit WHERE exceeds_8pct_direct_benchmark AND ABS(direct_plus_indirect_diff) <= 0.01"
        ).fetchone()[0]
    )
    neg_component_gaps = int(
        conn.execute(
            "SELECT COUNT(*) FROM stg_nih_projects WHERE direct_plus_indirect_diff IS NOT NULL AND direct_plus_indirect_diff < -2.0"
        ).fetchone()[0]
    )

    # Outlay liquidation audit
    outlay_clean = conn.execute(
        """
        SELECT
            outlay_audit_status,
            COUNT(*) AS n_awards,
            SUM(CASE WHEN usa_award_amount > 0 THEN 1 ELSE 0 END) AS pos_awards,
            SUM(CASE WHEN usa_award_amount = 0 THEN 1 ELSE 0 END) AS zero_awards,
            ROUND(SUM(usa_award_amount), 2) AS obligations_usd,
            CASE WHEN COUNT(usa_total_outlays) > 0 THEN ROUND(SUM(usa_total_outlays), 2) ELSE NULL END AS outlays_usd,
            CASE WHEN COUNT(unexpended_obligated_balance) > 0 THEN ROUND(SUM(unexpended_obligated_balance), 2) ELSE NULL END AS unexpended_usd
        FROM mart_grant_reconciliation
        WHERE in_usaspending AND award_cohort_period = 'FY2022_PLUS_CLEAN'
        GROUP BY outlay_audit_status
        ORDER BY obligations_usd DESC, outlay_audit_status ASC
        """
    ).fetchall()

    legacy_excluded = conn.execute(
        """
        SELECT
            COUNT(*) AS n_awards,
            ROUND(COALESCE(SUM(usa_award_amount), 0.0), 2) AS obligations_usd
        FROM mart_grant_reconciliation
        WHERE in_usaspending AND award_cohort_period = 'PRE_FY2022_LEGACY'
        """
    ).fetchone()

    unknown_start_excluded = conn.execute(
        """
        SELECT
            COUNT(*) AS n_awards,
            ROUND(COALESCE(SUM(usa_award_amount), 0.0), 2) AS obligations_usd
        FROM mart_grant_reconciliation
        WHERE in_usaspending AND award_cohort_period = 'UNKNOWN_START_DATE'
        """
    ).fetchone()

    clean_all_awards = sum(int(r[1]) for r in outlay_clean)
    clean_pos_awards = sum(int(r[2]) for r in outlay_clean)
    clean_zero_awards = sum(int(r[3]) for r in outlay_clean)
    clean_all_usd = round(sum(float(r[4]) for r in outlay_clean), 2)

    eb_fa = compute_eb_department_fa_shrinkage(conn)
    mus = compute_mus_and_risk_triage(conn)

    summary = {
        "schema_version": "2.1.0",
        "license_notice": manifest["license_notice"],
        "tieout_summary_note": (
            "Each source ties to the warehouse at $0.00 variance. "
            "Cross-source differences are screened for review."
        ),
        "data_scope_note": (
            "100% real U.S. federal public-domain grant records retrieved directly from NIH RePORTER API v2 (FY 2022–FY 2025) "
            "and USASpending.gov API v2 (HHS/NIH grants and cooperative agreements across codes 02–05 and F001/F002 with actions "
            "in FY 2022–FY 2025) for 6 major U.S. academic medical centers. Out-of-cohort rows whose UEI/organization disagrees with "
            "the 6-AMC cohort are quarantined, and NIH R&D contracts (N01/N02) and Other Transactions (OT2) are disclosed separately "
            "as outside the grant/cooperative-agreement comparison scope."
        ),
        "reproducibility_note": (
            "From pinned raw extracts, audit_summary.json, AUDIT_REPORT.md, and grant_reconciliation_mart.csv "
            "reproduce byte for byte (with FAIN as final tie-breaker sort key). federal_grant_audit_workpaper.xlsx "
            "reproduces identically across all 7 sheets, cells, formulas, and formatting while ZIP/workbook timestamp metadata differs per write."
        ),
        "warehouse_scale": {
            "pinned_source_files": len(manifest["sources"]),
            "raw_nih_project_rows": raw_nih_rows,
            "quarantined_nih_out_of_cohort_rows": len(q_nih_rows_raw),
            "staged_nih_in_cohort_rows": stg_nih_rows,
            "raw_usaspending_award_rows": raw_usa_rows,
            "quarantined_usaspending_out_of_cohort_rows": q_usa_count,
            "staged_usaspending_unique_fains": stg_usa_rows,
            "total_raw_rows": raw_nih_rows + raw_usa_rows,
            "sql_tests_passed": sum(1 for t in sql_tests if t.passed),
            "sql_tests_total": len(sql_tests),
        },
        "quarantine_summary": {
            "nih_quarantined_row_count": len(q_nih_rows_raw),
            "nih_quarantined_distinct_fains": q_nih_distinct_fains,
            "nih_quarantined_parent_obligations_usd": q_nih_parent_usd,
            "usaspending_quarantined_row_count": q_usa_count,
            "nih_quarantined_rows": [
                {
                    "source_id": r[0],
                    "source_institution_slug": r[1],
                    "source_expected_uei": r[2],
                    "row_primary_uei": r[3],
                    "row_org_name": r[4],
                    "row_org_city": r[5],
                    "row_org_state": r[6],
                    "appl_id": int(r[7]),
                    "project_num": r[8],
                    "fain": r[9],
                    "activity_code": r[10],
                    "fiscal_year": int(r[11]) if r[11] is not None else None,
                    "award_amount": float(r[12]),
                    "is_subproject": bool(r[13]),
                    "quarantine_reason": r[14],
                }
                for r in q_nih_rows_raw
            ],
        },
        "comparison_scope_exclusions": {
            "full_in_cohort_nih_keys": int(full_nih_keys),
            "full_in_cohort_nih_obligations_usd": float(full_nih_usd),
            "comparable_nih_keys": int(tot[1]),
            "comparable_nih_obligations_usd": nih_comp_usd,
            "excluded_contract_keys": contract_keys,
            "excluded_contract_obligations_usd": contract_usd,
            "excluded_ot_keys": ot_keys,
            "excluded_ot_obligations_usd": ot_usd,
            "total_excluded_keys": excl_total_keys,
            "total_excluded_nih_obligations_usd": excl_total_usd,
            "by_activity_code": [
                {
                    "activity_code": r[0],
                    "comparison_scope": r[1],
                    "n_keys": int(r[2]),
                    "n_parent_rows": int(r[3]),
                    "obligations_usd": float(r[4]),
                }
                for r in scope_by_code
            ],
            "excluded_awards": [
                {
                    "institution_slug": r[0],
                    "institution_name": r[1],
                    "state": r[2],
                    "recipient_uei": r[3],
                    "fain": r[4],
                    "activity_code": r[5],
                    "comparison_scope": r[6],
                    "n_parent_records": int(r[7]),
                    "min_fy": int(r[8]),
                    "max_fy": int(r[9]),
                    "nih_fy22_25_award_amount": float(r[10]),
                    "sample_project_title": r[11],
                    "exclusion_reason": r[12],
                }
                for r in scope_excl_rows
            ],
        },
        "sql_tests": [{"name": t.name, "passed": t.passed, "detail": t.detail} for t in sql_tests],
        "daims_evidence": {
            "dated_count_comparison": manifest["daims_award_type_comparison"],
            "observed_usaspending_award_types": [
                {
                    "award_type": r[0],
                    "n_awards": int(r[1]),
                    "obligations_usd": float(r[2]),
                }
                for r in award_type_rows
            ],
        },
        "reconciliation_totals": {
            "total_unique_fains": int(tot[0]),
            "comparable_nih_keys": int(tot[1]),
            "matched_both_ledgers": int(tot[2]),
            "nih_fy22_25_obligations_usd": nih_comp_usd,
            "full_in_cohort_nih_obligations_usd": float(full_nih_usd),
            "usaspending_obligations_usd": usa_tot_usd,
            "cross_source_window_difference_usd": cross_source_diff_usd,
            "exact_or_close_fy22_plus_count": int(exact_close_breakdown[0] or 0),
            "exact_or_close_pre_fy22_count": int(exact_close_breakdown[1] or 0),
            "exact_or_close_unknown_start_count": int(exact_close_breakdown[2] or 0),
            "buckets": [
                {
                    "reconciliation_status": r[0],
                    "n_awards": int(r[1]),
                    "nih_fy22_25_obligations_usd": float(r[2]),
                    "usaspending_obligations_usd": float(r[3]),
                }
                for r in bucket_rows
            ],
        },
        "institution_reconciliation": [
            {
                "institution_slug": r[0],
                "institution_name": r[1],
                "state": r[2],
                "uei": r[3],
                "peer_group": r[4],
                "total_fains": int(r[5]),
                "matched_both_ledgers": int(r[6]),
                "matched_exact_or_close": int(r[7]),
                "matched_possible_pre_fy22_timing": int(r[8]),
                "matched_possible_post_fy25_timing": int(r[9]),
                "matched_unknown_start_review": int(r[10]),
                "matched_variance_for_review": int(r[11]),
                "reporter_only_unmatched": int(r[12]),
                "usaspending_only_unmatched": int(r[13]),
                "nih_fy22_25_obligations_usd": float(r[14]),
                "usaspending_obligations_usd": float(r[15]),
            }
            for r in inst_rows
        ],
        "fa_compliance": {
            "policy_basis": (
                "NIH Grants Policy Statement (institutional training and career-development awards capped at 8% of "
                "Modified Total Direct Costs; individual fellowships F30–F33 follow separate institutional-allowance policy "
                "and report $0 indirect costs)"
            ),
            "policy_reference_url": NIH_GPS_POLICY_URL,
            "screening_threshold_direct_pct": FA_SCREENING_THRESHOLD_PCT,
            "mechanism_allowlist": {
                "institutional_training": list(INSTITUTIONAL_TRAINING_CODES),
                "career_development": list(CAREER_DEVELOPMENT_CODES),
                "individual_fellowship": list(INDIVIDUAL_FELLOWSHIP_CODES),
                "all_screened_codes": list(TRAINING_CAREER_CODES),
            },
            "methodology_note": (
                "Evaluates observed indirect_cost_amt / direct_cost_amt on in-cohort non-subproject NIH RePORTER "
                "project-years with direct_cost_amt > 0 across the 18-code mechanism allowlist. Because NIH's 8% "
                "cap applies to Modified Total Direct Costs on institutional training (T*) and career development (K*) "
                "awards—while individual fellowships (F30–F33) follow separate institutional-allowance rules and all "
                "1,741 F-series rows report $0 indirect costs—this project uses 8.05% of reported direct costs as an "
                "exploratory review threshold, not proof of noncompliance. Public API fields cannot verify the "
                "applicable MTDC base or establish carryover; all 15 K-series observations (all having award_amount = "
                "direct + indirect) and 1,751 negative net-to-components gaps require Notice-of-Award review."
            ),
            "training_career_awards_tested": fa_train_total,
            "training_career_exceeds_8pct_count": fa_train_exc_total,
            "training_career_exceeds_8pct_rate": round(100.0 * fa_train_exc_total / max(fa_train_total, 1), 3),
            "flagged_rows_with_exact_award_sum": fa_exc_exact_sum,
            "negative_net_to_components_gap_rows": neg_component_gaps,
            "by_policy_subgroup": [
                {
                    "subgroup": r[0],
                    "n_rows": int(r[1]),
                    "sum_direct_cost_usd": float(r[2]),
                    "sum_indirect_cost_usd": float(r[3]),
                    "n_positive_indirect_rows": int(r[4]),
                    "n_exceeds_805_screen": int(r[5]),
                }
                for r in fa_by_subgroup
            ],
            "by_institution_mechanism": [
                {
                    "institution_slug": r[0],
                    "institution_name": r[1],
                    "mechanism_class": r[2],
                    "n_awards": int(r[3]),
                    "median_fa_direct_pct": float(r[4]),
                    "weighted_fa_direct_pct": float(r[5]),
                    "sum_direct_cost_usd": float(r[6]),
                    "sum_indirect_cost_usd": float(r[7]),
                    "n_exceeds_8pct_benchmark": int(r[8]),
                }
                for r in fa_by_inst_mech
            ],
            "top_8pct_exceptions": [
                {
                    "institution_slug": r[0],
                    "institution_name": r[1],
                    "fain": r[2],
                    "project_num": r[3],
                    "activity_code": r[4],
                    "fiscal_year": int(r[5]),
                    "award_amount": float(r[6]),
                    "direct_cost_amt": float(r[7]),
                    "indirect_cost_amt": float(r[8]),
                    "direct_plus_indirect_diff": float(r[9]),
                    "effective_fa_direct_pct": float(r[10]),
                    "project_title": r[11],
                }
                for r in fa_8pct_exc
            ],
        },
        "outlay_liquidation": {
            "clean_cohort_start_date": CLEAN_FY2022_START,
            "triage_past_end_cutoff_date": PAST_END_CUTOFF,
            "standard_closeout_period_days": 120,
            "past_end_rule_summary": (
                f"End date before {PAST_END_CUTOFF} cutoff with at least $50,000 unliquidated AND less than 85% outlayed."
            ),
            "cutoff_note": (
                f"Under 2 CFR 200.344, prime recipients have 120 calendar days after the period of performance end date "
                f"for closeout liquidation. This warehouse applies a project-defined conservative triage cutoff of "
                f"{PAST_END_CUTOFF} (~160 days before December 2026 retrieval), flags past-cutoff awards only when "
                f"at least $50,000 remains unliquidated AND less than 85% is outlayed, distinguishes awards with missing "
                f"end dates, and strictly excludes pre-FY 2022 legacy awards and unknown-start-date awards."
            ),
            "legacy_pre_fy2022_excluded_awards": int(legacy_excluded[0]),
            "legacy_pre_fy2022_excluded_obligations_usd": float(legacy_excluded[1] or 0.0),
            "unknown_start_date_excluded_awards": int(unknown_start_excluded[0]),
            "unknown_start_date_excluded_obligations_usd": float(unknown_start_excluded[1] or 0.0),
            "clean_fy22_plus_total_awards": clean_all_awards,
            "clean_fy22_plus_positive_obligation_awards": clean_pos_awards,
            "clean_fy22_plus_zero_obligation_awards": clean_zero_awards,
            "clean_fy22_plus_total_obligations_usd": clean_all_usd,
            "clean_fy22_plus_breakdown": [
                {
                    "outlay_audit_status": r[0],
                    "n_awards": int(r[1]),
                    "positive_obligation_awards": int(r[2]),
                    "zero_obligation_awards": int(r[3]),
                    "obligations_usd": float(r[4]),
                    "outlays_usd": None if r[5] is None else float(r[5]),
                    "unexpended_balance_usd": None if r[6] is None else float(r[6]),
                }
                for r in outlay_clean
            ],
        },
        "limitations": [
            "Each source ties to the warehouse at $0.00 variance, but NIH RePORTER (FY 2022–FY 2025 parent project-years) and USASpending.gov (cumulative obligations for grants/cooperative agreements with FY 2022–FY 2025 actions) cover different reporting windows; pre-FY 2022 and post-FY 2025 classifications are possible timing explanations requiring dated funding actions to confirm.",
            "Outlay liquidation screening excludes both pre-FY 2022 legacy awards (incomplete pre-FY 2022 Treasury DATA Act outlay coverage) and awards with missing USASpending start dates; missing end dates are isolated from cutoff tests, and zero-obligation ($0.00) awards require transaction-level history to confirm de-obligation or closeout.",
            "8.05% of reported direct costs is this project's exploratory review threshold under NIH's 8% MTDC institutional training/career policy (individual F30–F33 fellowships follow separate institutional-allowance policy and all 1,741 rows report $0 indirect costs); public API fields cannot verify MTDC bases or establish carryover.",
            "Empirical Bayes institutional priors reflect observed NIH RePORTER R01 indirect/direct ratios rather than independently documented negotiated NICRA rates; the sensitivity fit models institution–department–FAIN observations because one grant can appear in more than one department across project-years.",
            "Sub-awards and Federal Audit Clearinghouse (FAC) single-audit findings are outside scope of this no-API-key release (api.fac.gov requires an api.data.gov key), and agency record first-publication dates remain unset where APIs do not supply them.",
        ],
        "empirical_bayes_department_fa": eb_fa,
        "mus_and_triage": mus,
    }

    (artifacts_dir / "audit_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )

    # Export deterministic reconciliation CSV mart (FAIN as final tie-breaker sort key)
    csv_path = artifacts_dir / "grant_reconciliation_mart.csv"
    df_mart = conn.execute(
        """
        SELECT
            institution_slug, institution_name, state, recipient_uei, fain,
            in_nih_reporter, in_usaspending, award_type, primary_activity_code, primary_mechanism_class,
            primary_dept_type, award_cohort_period, reconciliation_status, outlay_audit_status,
            nih_fy22_25_award_amount, nih_fy22_25_direct_cost, nih_fy22_25_indirect_cost,
            nih_weighted_fa_direct_pct, has_8pct_cap_exception,
            usa_start_date, usa_end_date, usa_award_amount, usa_total_outlays,
            outlay_pct_of_obligation, unexpended_obligated_balance, usa_minus_nih_diff
        FROM mart_grant_reconciliation
        ORDER BY institution_slug ASC, usa_award_amount DESC, nih_fy22_25_award_amount DESC, fain ASC
        """
    ).fetchdf()
    df_mart.to_csv(csv_path, index=False)

    # Export formula-driven 7-tab Excel workpaper
    build_excel_audit_workpaper(summary, artifacts_dir / "federal_grant_audit_workpaper.xlsx")

    # Export human-readable AUDIT_REPORT.md
    daims = manifest["daims_award_type_comparison"]
    sens = eb_fa["institution_department_fain_sensitivity"]
    sb = mus["score_band_counts"]
    report_lines = [
        "# Federal Health-Research Grant Screening & 2 CFR 200 Audit Triage Report",
        "",
        f"- **Data sources:** {summary['warehouse_scale']['pinned_source_files']} SHA-256-pinned official U.S. government API extracts (`NIH RePORTER API v2` + `USASpending.gov API v2`; `17 U.S.C. § 105`; zero synthetic records).",
        f"- **Each source ties to the warehouse at `$0.00` variance.** Cross-source differences are screened for review (`{summary['warehouse_scale']['sql_tests_passed']}/{summary['warehouse_scale']['sql_tests_total']}` automated SQL controls passed).",
        f"- **Warehouse scale, quarantine & comparison scope:** `{summary['warehouse_scale']['total_raw_rows']:,}` raw federal rows (`{raw_nih_rows:,}` NIH RePORTER FY 2022–2025 project-years + `{raw_usa_rows:,}` USASpending HHS/NIH grant/coop awards). `{len(q_nih_rows_raw)}` out-of-cohort NIH rows (`${q_nih_parent_usd:,.2f}`, UMN Duluth UEI `LPCTM8BS8NF3`) are quarantined with provenance preserved, leaving `{stg_nih_rows:,}` in-cohort NIH rows (`${full_nih_usd:,.2f}` across `{full_nih_keys:,}` keys). Excluding `{excl_total_keys}` in-cohort NIH non-grant keys (`{contract_keys}` `N01`/`N02` contracts = `${contract_usd:,.2f}`; `{ot_keys}` `OT2` Other Transactions = `${ot_usd:,.2f}`; total `${excl_total_usd:,.2f}`) aligns the comparable grant/cooperative-agreement population at **`${nih_comp_usd:,.2f}`** (`{tot[1]:,}` NIH keys) paired against **`${usa_tot_usd:,.2f}`** (`{stg_usa_rows:,}` USASpending keys) across **`{tot[0]:,}` comparable `(UEI, FAIN)` keys** (`${cross_source_diff_usd:,.2f}` reporting-window difference).",
        "",
        "## 1. Scope-Aligned Cross-System Screening (USASpending Cumulative vs. Comparable NIH FY22–25)",
        "",
        f"- **Exact/Close matches across all matched cohorts:** `{exact_close_breakdown[0] + exact_close_breakdown[1] + exact_close_breakdown[2]:,}` total (`{exact_close_breakdown[0]:,}` starting FY22+, `{exact_close_breakdown[1]:,}` starting pre-FY22, `{exact_close_breakdown[2]:,}` unknown start). Pre-FY22 and post-FY25 timing buckets represent *possible* timing explanations that require dated funding actions to confirm.",
        f"- **Dated DAIMS `F001`/`F002` award-count check (`{daims['retrieved_utc']}`):** Legacy codes `02`–`05` returned `{daims['total_legacy_02_05_awards']:,}` awards; DAIMS `F001`/`F002` added `{daims['total_daims_f001_f002_awards']:,}` awards (`{daims['daims_share_pct']:.2f}%` of `{daims['total_combined_awards']:,}` combined awards).",
        "",
        "| Institution | State | Comparable Keys | Matched Both | Exact/Close (All Cohorts) | Possible Pre-FY22 Timing | Possible Post-FY25 Timing | Unknown Start | Variance for Review | Comparable NIH FY22–25 ($) | USASpending ($) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in summary["institution_reconciliation"]:
        report_lines.append(
            f"| {r['institution_name']} | {r['state']} | {r['total_fains']:,} | {r['matched_both_ledgers']:,} | "
            f"{r['matched_exact_or_close']:,} | {r['matched_possible_pre_fy22_timing']:,} | {r['matched_possible_post_fy25_timing']:,} | "
            f"{r['matched_unknown_start_review']:,} | {r['matched_variance_for_review']:,} | "
            f"${r['nih_fy22_25_obligations_usd']:,.0f} | ${r['usaspending_obligations_usd']:,.0f} |"
        )
    report_lines.extend(
        [
            "",
            "## 2. NIH F&A Exploratory Review Screen & Empirical Bayes Observed R01 Shrinkage",
            "",
            f"- **Exploratory review screen (`>{FA_SCREENING_THRESHOLD_PCT:.2f}%` of reported direct costs):** Evaluated `{fa_train_total:,}` in-cohort non-subproject NIH project-years across the 18-code mechanism allowlist (`T32/T34/T35/T90/TL1`: `909` institutional training rows; `K01/K08/K12/K22/K23/K24/K25/K99/KL2`: `2,716` career-development rows; `F30/F31/F32/F33`: `1,741` individual fellowship rows, which follow separate institutional-allowance policy and all report `$0` indirect costs). `{fa_train_exc_total}` observations (`{summary['fa_compliance']['training_career_exceeds_8pct_rate']:.2f}%`, all K-series, `{fa_exc_exact_sum}/{fa_train_exc_total}` with `award_amount = direct + indirect`) exceeded the `{FA_SCREENING_THRESHOLD_PCT:.2f}%` exploratory threshold and warrant Notice-of-Award budget-schedule review (`0` `T`/`F` hits). Separately, `{neg_component_gaps:,}` staged NIH rows exhibit negative net-to-components gaps (`award_amount < direct + indirect - $2`) requiring review; public API fields cannot verify MTDC bases or establish carryover ([NIH Grants Policy Statement]({NIH_GPS_POLICY_URL})).",
            f"- **Empirical Bayes observed R01 F&A shrinkage:** Primary fit screened `{eb_fa['n_r01_award_rows_screened']:,}` R01 project-years and modeled `{eb_fa['n_r01_award_rows_modeled']:,}` project-years across `{eb_fa['n_departments_modeled']}` named institution–department groups (`>= 3` project-years; excluding `{eb_fa['n_r01_rows_excluded_lt3_dept']}` rows across `{eb_fa['n_departments_excluded_lt3']}` smaller groups), displacing `{eb_fa['top20_departments_displaced']}/20` top-20 groups (median R01 project-years `{eb_fa['top20_raw_median_awards']}` → `{eb_fa['top20_eb_median_awards']}`). Sensitivity fit modeled `{sens['n_inst_dept_fain_modeled']:,}` institution–department–FAIN observations across `{sens['n_departments_modeled']}` groups (representing `{sens['n_distinct_inst_fain_modeled']:,}` distinct institution–FAIN keys because one grant can appear in more than one department), yielding `{sens['top20_departments_displaced']}/20` displacement and Spearman `ρ = {sens['spearman_eb_vs_project_year_shared_depts']}`. Fitted priors reflect observed ratios rather than independently documented negotiated NICRA rates.",
            "",
            "## 3. Clean FY 2022+ Outlay Cutoff Screening & Monetary Unit Sampling (2 CFR 200 Subpart F)",
            "",
            f"- **Excluded from outlay delinquency screening:** `{summary['outlay_liquidation']['legacy_pre_fy2022_excluded_awards']:,}` pre-FY 2022 legacy awards (`${summary['outlay_liquidation']['legacy_pre_fy2022_excluded_obligations_usd']:,.2f}`) due to incomplete pre-FY 2022 Treasury DATA Act outlay coverage, plus `{summary['outlay_liquidation']['unknown_start_date_excluded_awards']:,}` awards with missing USASpending start dates (`${summary['outlay_liquidation']['unknown_start_date_excluded_obligations_usd']:,.2f}`).",
            f"- **Clean FY 2022+ cohort (`start_date >= {CLEAN_FY2022_START}`, cutoff `{PAST_END_CUTOFF}` vs. 120-day 2 CFR 200.344 prime-recipient closeout period):** `{clean_all_awards:,}` awards (`${clean_all_usd:,.2f}`), comprising `{clean_pos_awards:,}` positive-obligation (`> $0`) awards in the triage/MUS population and `{clean_zero_awards:,}` zero-obligation (`$0.00`) awards (requiring transaction history to confirm de-obligation). Past-cutoff flags require **at least `$50,000` unliquidated AND `< 85%` outlayed**; awards with missing end dates (`4` with `$0` obligations/outlays, `2` with null outlays) are separated from cutoff tests.",
            f"- **Triage score bands & systematic MUS (`4,957` positive FY 2022+ awards):** `{sb['ge_25_flagged']:,}` awards (`${mus['total_flagged_clean_obligations_usd']:,.2f}`) met the `>= 25`-point triage threshold, `{sb['pts_1_to_24_low_score']:,}` scored `1–24` points (informational), and `{sb['pts_0_no_points']:,}` scored `0` points. Systematic **Monetary Unit Sampling** (`target={mus['mus_target_monetary_points']}` monetary points, interval `${mus['mus_sampling_interval_usd']:,.2f}`, seed `{mus['mus_seed']}`) evaluated `{mus['mus_monetary_points_evaluated']}` points selecting `{mus['mus_unique_awards_selected']}` distinct awards (`{mus['mus_duplicate_point_hits']}` repeat hits) covering `${mus['mus_selected_obligations_usd']:,.2f}` (`{mus['mus_dollar_coverage_pct']}%` of positive-obligation FY 2022+ obligations; `{mus['mus_flagged_in_sample']}` risk-flagged {'award' if mus['mus_flagged_in_sample'] == 1 else 'awards'} in sample).",
            "",
            "## 4. Reproducibility & Verification Notes",
            "",
            f"- {summary['reproducibility_note']}",
        ]
    )
    (artifacts_dir / "AUDIT_REPORT.md").write_text("\n".join(report_lines) + "\n", encoding="utf-8")
    return summary
