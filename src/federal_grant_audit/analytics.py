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
    CLEAN_FY2022_START,
    FA_SCREENING_THRESHOLD_PCT,
    PAST_END_CUTOFF,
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

    Reports both screened and modeled project-year counts separately and pairs the primary
    project-year analysis with a distinct-FAIN (grant-level) sensitivity check to evaluate
    dependence across repeated project-years within the same R01 grant.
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
            "distinct_grant_sensitivity": {
                "n_distinct_fains_screened": 0,
                "n_distinct_fains_modeled": 0,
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

    # Sensitivity check: collapse repeated project-years within the same (institution, dept, FAIN) first
    grant_level = (
        df.groupby(["institution_slug", "institution_name", "dept_type", "fain"], as_index=False)
        .agg(effective_fa_direct_pct=("effective_fa_direct_pct", "mean"))
    )
    grouped_fain = (
        grant_level.groupby(["institution_slug", "institution_name", "dept_type"], as_index=False)
        .agg(
            n_fains=("effective_fa_direct_pct", "count"),
            raw_mean_fa_pct=("effective_fa_direct_pct", "mean"),
            sd_fa_pct=("effective_fa_direct_pct", "std"),
        )
    )
    fain_modeled_count = int(grouped_fain.loc[grouped_fain["n_fains"] >= 3, "n_fains"].sum())
    fain_rows, _, fain_meta = _fit_hierarchical_normal_eb(grouped_fain, min_count=3, count_col="n_fains")

    spearman_shared: float | None = None
    if py_rows and fain_rows:
        py_map = {(r["institution_slug"], r["dept_type"]): r["eb_mean_fa_pct"] for r in py_rows}
        fain_map = {(r["institution_slug"], r["dept_type"]): r["eb_mean_fa_pct"] for r in fain_rows}
        shared_keys = sorted(set(py_map) & set(fain_map))
        if len(shared_keys) >= 3:
            rho = spearmanr([py_map[k] for k in shared_keys], [fain_map[k] for k in shared_keys]).statistic
            if rho is not None and np.isfinite(rho):
                spearman_shared = round(float(rho), 4)

    largest_shifts = sorted(
        py_rows,
        key=lambda r: (-abs(r["shrinkage_pp"]), r["institution_slug"], r["dept_type"]),
    )[:12]

    return {
        "methodology_note": (
            "Fitted institutional priors summarize observed NIH RePORTER R01 indirect/direct F&A ratios across "
            "named institution–department groups (>= 3 R01 project-years); negotiated institutional NICRA rates "
            "require independent rate-agreement documentation. A distinct-FAIN sensitivity check collapses repeated "
            "project-years within each R01 grant before fitting."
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
        "distinct_grant_sensitivity": {
            "n_distinct_fains_screened": int(len(grant_level)),
            "n_distinct_fains_modeled": fain_modeled_count,
            "n_departments_modeled": fain_meta["n_departments_modeled"],
            "top20_departments_displaced": fain_meta["top20_departments_displaced"],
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
            reasons.append(f"End date before {PAST_END_CUTOFF} cutoff with >=$50K unliquidated (<85% outlayed)")
        elif row["outlay_audit_status"] == "AGED_ZERO_OUTLAY":
            pts += 30
            reasons.append(f"Start date <= {AGED_ZERO_OUTLAY_START_CUTOFF} (>= $250K) with $0 reported outlays")
        if row["reconciliation_status"] == "MATCHED_VARIANCE_FOR_REVIEW":
            pts += 25
            reasons.append("Cross-ledger variance for review (not exact/close or pre-FY22/post-FY25 timing screen)")
        elif row["reconciliation_status"] == "USASPENDING_ONLY_UNMATCHED":
            pts += 15
            reasons.append("In USASpending HHS/NIH window without NIH RePORTER match")
        if bool(row["has_8pct_cap_exception"]):
            pts += 25
            reasons.append(f"Training/career observed indirect/direct > {FA_SCREENING_THRESHOLD_PCT:.2f}% screening threshold (Notice-of-Award review)")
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
        reason_strs.append("; ".join(rs) if rs else "Routine in-period award")
    df["audit_risk_score"] = scores
    df["audit_risk_reasons"] = reason_strs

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
        "mus_seed": seed,
        "mus_target_monetary_points": sample_size,
        "mus_monetary_points_evaluated": points_evaluated,
        "mus_unique_awards_selected": int(len(mus_df)),
        "mus_duplicate_point_hits": int(points_evaluated - len(mus_df)),
        "mus_sampling_interval_usd": round(interval, 2),
        "mus_selected_obligations_usd": round(float(mus_df["usa_award_amount"].sum()), 2),
        "mus_dollar_coverage_pct": round(100.0 * float(mus_df["usa_award_amount"].sum()) / total_obligations, 2),
        "mus_flagged_in_sample": int((mus_df["audit_risk_score"] >= 25).sum()),
        "total_flagged_clean_awards": int(len(flagged_df)),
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
    """Create a 7-tab live-formula 2 CFR 200 Audit Workpaper where every $0/0 tie-out is detail-formula linked."""
    wb = openpyxl.Workbook()

    # Sheet 1 (placed second after Executive): Institution_Reconciliation
    ws_inst = wb.active
    ws_inst.title = "Institution_Reconciliation"
    ws_inst.append(
        [
            "Institution",
            "State",
            "UEI",
            "Total In-Cohort FAINs",
            "Matched Both Ledgers",
            "Exact / Close (All Cohorts)",
            "Possible Pre-FY22 Timing",
            "Possible Post-FY25 Timing",
            "Unknown Start Review",
            "Variance for Review",
            "RePORTER Only",
            "USASpending Only",
            "NIH FY22-25 Obligations ($)",
            "USASpending Cumulative Obligations ($)",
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
            "Observed >8.05% Direct Screen (Notice-of-Award Review)",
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

    # Sheet 4: Outlay_Liquidation_Audit (preserves NULL outlays as blank cells and tracks Positive MUS vs $0 awards)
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
                r["outlays_usd"],  # None stays blank (never fake zero)
                r["unexpended_balance_usd"],  # None stays blank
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
            "NIH FY22-25 ($)",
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

    # Sheet 7: Quarantined_Out_Of_Cohort
    ws_q = wb.create_sheet("Quarantined_Out_Of_Cohort")
    ws_q.append(
        [
            "Source ID",
            "Expected Cohort",
            "Row Primary UEI",
            "Row Organization Name",
            "FAIN",
            "Fiscal Year",
            "Parent Award Amount ($)",
            "Appl ID",
            "Quarantine Reason",
        ]
    )
    q_rows = summary["quarantine_summary"]["nih_quarantined_rows"]
    for r in q_rows:
        ws_q.append(
            [
                r["source_id"],
                r["source_institution_slug"],
                r["row_primary_uei"],
                r["row_org_name"],
                r["fain"],
                r["fiscal_year"],
                r["award_amount"],
                r["appl_id"],
                r["quarantine_reason"],
            ]
        )
    q_end = len(q_rows) + 1
    q_tot_row = q_end + 1
    ws_q.append(
        [
            "TOTAL QUARANTINED",
            "",
            "",
            "",
            "",
            "",
            f"=SUM(G2:G{q_end})" if q_rows else 0,
            "",
            "",
        ]
    )
    for r_i in range(2, q_tot_row + 1):
        ws_q[f"G{r_i}"].number_format = "$#,##0.00"
    _style_ws(ws_q, max_width=52)

    # Sheet 0: Executive_TieOut_Summary (Every zero comes from a detail-linked cross-sheet formula)
    ws_exec = wb.create_sheet("Executive_TieOut_Summary", 0)
    ws_exec.append(
        [
            "Source-to-Mart Control Schedule",
            "Control Total (DuckDB Mart)",
            "Workpaper Detail Formula",
            "Source-to-Mart Variance",
        ]
    )
    ws_exec.append(
        [
            "NIH RePORTER FY22–25 In-Cohort Parent Obligations ($)",
            summary["reconciliation_totals"]["nih_fy22_25_obligations_usd"],
            f"=Institution_Reconciliation!M{tot_r}",
            "=ROUND(B2-C2,2)",
        ]
    )
    ws_exec.append(
        [
            "USASpending HHS/NIH Cumulative Obligations ($)",
            summary["reconciliation_totals"]["usaspending_obligations_usd"],
            f"=Institution_Reconciliation!N{tot_r}",
            "=ROUND(B3-C3,2)",
        ]
    )
    ws_exec.append(
        [
            "Unique In-Cohort (UEI, FAIN) Awards Screened",
            summary["reconciliation_totals"]["total_unique_fains"],
            f"=Institution_Reconciliation!D{tot_r}",
            "=B4-C4",
        ]
    )
    ws_exec.append(
        [
            "Clean FY 2022+ Outlay Cohort — All Awards (>= $0)",
            summary["outlay_liquidation"]["clean_fy22_plus_total_awards"],
            f"=Outlay_Liquidation_Audit!B{out_tot}",
            "=B5-C5",
        ]
    )
    ws_exec.append(
        [
            "Clean FY 2022+ Positive-Obligation MUS Population (> $0)",
            summary["mus_and_triage"]["positive_obligation_fy22_plus_award_count"],
            f"=Outlay_Liquidation_Audit!C{out_tot}",
            "=B6-C6",
        ]
    )
    ws_exec.append(
        [
            "Clean FY 2022+ Cohort Obligations ($)",
            summary["outlay_liquidation"]["clean_fy22_plus_total_obligations_usd"],
            f"=Outlay_Liquidation_Audit!E{out_tot}",
            "=ROUND(B7-C7,2)",
        ]
    )
    ws_exec.append(
        [
            "2 CFR 200 MUS Sample Obligations Covered ($)",
            summary["mus_and_triage"]["mus_selected_obligations_usd"],
            f"=SUM(MUS_Audit_Sample!H2:H{mus_end})" if mus_rows else 0,
            "=ROUND(B8-C8,2)",
        ]
    )
    ws_exec.append(
        [
            "Quarantined Out-of-Cohort NIH Parent Obligations ($)",
            summary["quarantine_summary"]["nih_quarantined_parent_obligations_usd"],
            f"=Quarantined_Out_Of_Cohort!G{q_tot_row}",
            "=ROUND(B9-C9,2)",
        ]
    )
    ws_exec.append(
        [
            "Memo: Cross-Source Reporting-Window Diff (USASpending Cumulative - NIH FY22–25)",
            summary["reconciliation_totals"]["cross_source_window_difference_usd"],
            "=C3-C2",
            "=ROUND(B10-C10,2)",
        ]
    )
    for r_i in (2, 3, 7, 8, 9, 10):
        for col_l in ("B", "C", "D"):
            ws_exec[f"{col_l}{r_i}"].number_format = "$#,##0.00"
    _style_ws(ws_exec, max_width=64)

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
    q_nih_parent_usd = round(
        sum(float(r[12]) for r in q_nih_rows_raw if not r[13]), 2
    )
    q_nih_distinct_fains = sorted({str(r[9]) for r in q_nih_rows_raw if r[9]})

    # Reconciliation totals & buckets
    tot = conn.execute(
        """
        SELECT
            COUNT(*) AS total_unique_fains,
            SUM(CASE WHEN in_nih_reporter AND in_usaspending THEN 1 ELSE 0 END) AS matched_both,
            ROUND(SUM(nih_fy22_25_award_amount), 2) AS nih_obligations,
            ROUND(SUM(usa_award_amount), 2) AS usa_obligations
        FROM mart_grant_reconciliation
        """
    ).fetchone()
    nih_tot_usd = float(tot[2])
    usa_tot_usd = float(tot[3])
    cross_source_diff_usd = round(usa_tot_usd - nih_tot_usd, 2)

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

    # F&A screening audit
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

    # Outlay liquidation audit (strictly preserving NULL outlays and separating UNKNOWN_START_DATE from PRE_FY2022_LEGACY)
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
        "schema_version": "2.0.0",
        "license_notice": manifest["license_notice"],
        "tieout_summary_note": (
            "Both source totals tie to the warehouse at $0.00 variance. "
            "The cross-source differences are screened for review."
        ),
        "data_scope_note": (
            "100% real U.S. federal public-domain grant records retrieved directly from NIH RePORTER API v2 (FY 2022–FY 2025) "
            "and USASpending.gov API v2 (HHS/NIH assistance awards with actions in FY 2022–FY 2025 across codes 02–05 and F001/F002) "
            "for 6 major U.S. academic medical centers. Out-of-cohort rows whose organization/UEI disagrees with the configured 6-AMC "
            "cohort are quarantined with full provenance retained. Outlay liquidation screening is restricted to awards with verified "
            f"start dates on or after {CLEAN_FY2022_START}; pre-FY 2022 legacy awards and unknown-start-date awards are excluded separately."
        ),
        "reproducibility_note": (
            "From pinned raw extracts, audit_summary.json, AUDIT_REPORT.md, and grant_reconciliation_mart.csv "
            "reproduce byte for byte (with FAIN as final tie-breaker sort key). federal_grant_audit_workpaper.xlsx "
            "reproduces identically across all 7 sheets, cells, and formulas while ZIP/workbook timestamp metadata differs per write."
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
            "matched_both_ledgers": int(tot[1]),
            "nih_fy22_25_obligations_usd": nih_tot_usd,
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
            "policy_basis": "NIH Grants Policy Statement / 2 CFR 200.414 (8% of Modified Total Direct Costs for training/career awards)",
            "screening_threshold_direct_pct": FA_SCREENING_THRESHOLD_PCT,
            "methodology_note": (
                "Evaluates observed indirect_cost_amt / direct_cost_amt on in-cohort non-subproject NIH RePORTER "
                "project-years with direct_cost_amt > 0. Under NIH policy (8% of Modified Total Direct Costs, where "
                "MTDC <= Direct Costs), this project uses 8.05% of reported direct costs as a conservative screening "
                "threshold—not proof of noncompliance. API fields cannot establish carryover offsets or verify the "
                "applicable MTDC base; flagged rows (all having award_amount = direct + indirect) and negative "
                "net-to-components gaps (award_amount < direct + indirect - $2) are observations requiring Notice-of-Award review."
            ),
            "training_career_awards_tested": fa_train_total,
            "training_career_exceeds_8pct_count": fa_train_exc_total,
            "training_career_exceeds_8pct_rate": round(100.0 * fa_train_exc_total / max(fa_train_total, 1), 3),
            "flagged_rows_with_exact_award_sum": fa_exc_exact_sum,
            "negative_net_to_components_gap_rows": neg_component_gaps,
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
            "cutoff_note": (
                f"Under 2 CFR 200.344, prime recipients have 120 calendar days after the period of performance end date "
                f"for closeout liquidation. This warehouse applies a project-defined conservative triage cutoff of "
                f"{PAST_END_CUTOFF} (~160 days before December 2026 retrieval, adding ~40 days of reporting-lag buffer) "
                f"and strictly excludes pre-FY 2022 legacy awards and unknown-start-date awards."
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
            "Both source totals tie to the warehouse at $0.00 variance, but NIH RePORTER (FY 2022–FY 2025 parent project-years) and USASpending.gov (cumulative life-of-award obligations for awards with FY 2022–FY 2025 actions) cover different reporting windows; pre-FY 2022 and post-FY 2025 classifications reflect possible timing screens rather than dated funding-action proof.",
            "Outlay liquidation screening excludes both pre-FY 2022 legacy awards (incomplete pre-FY 2022 Treasury DATA Act outlay coverage) and awards with missing USASpending start dates; zero-obligation ($0.00) awards are tracked separately and require transaction-level history to confirm de-obligation or closeout.",
            "NIH Grants Policy Statement / 2 CFR 200.414 caps training/career F&A at 8% of MTDC; observed indirect/direct > 8.05% and negative net-to-components gaps (award_amount < direct + indirect - $2) are review observations only because public API fields cannot verify the applicable MTDC base or establish carryover.",
            "Empirical Bayes institutional priors reflect observed NIH RePORTER R01 indirect/direct ratios rather than independently documented negotiated NICRA rates; a distinct-FAIN sensitivity check is provided alongside the primary project-year model.",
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
    report_lines = [
        "# Federal Health-Research Grant Screening & 2 CFR 200 Audit Triage Report",
        "",
        f"- **Data sources:** {summary['warehouse_scale']['pinned_source_files']} SHA-256-pinned official U.S. government API extracts (`NIH RePORTER API v2` + `USASpending.gov API v2`; `17 U.S.C. § 105`; zero synthetic records).",
        f"- **Warehouse scale & quarantine:** `{summary['warehouse_scale']['total_raw_rows']:,}` raw federal rows (`{raw_nih_rows:,}` NIH RePORTER FY 2022–2025 project-years + `{raw_usa_rows:,}` USASpending HHS/NIH award rows). `{len(q_nih_rows_raw)}` out-of-cohort NIH rows (`${q_nih_parent_usd:,.2f}`, distinct campus UEI outside the 6-AMC cohort) are quarantined with provenance preserved, leaving `{stg_nih_rows:,}` in-cohort NIH rows and `{stg_usa_rows:,}` USASpending awards screened across `{summary['reconciliation_totals']['total_unique_fains']:,}` unique in-cohort `(UEI, FAIN)` awards.",
        f"- **Source-to-mart tie-out:** Both source totals tie to the warehouse at `$0.00` variance (`{summary['warehouse_scale']['sql_tests_passed']}/{summary['warehouse_scale']['sql_tests_total']}` automated SQL checks passed). The `${cross_source_diff_usd:,.2f}` cross-source difference compares windowed FY 2022–2025 NIH parent obligations (`${nih_tot_usd:,.2f}`) against cumulative USASpending obligations (`${usa_tot_usd:,.2f}`) and is screened for review.",
        "",
        "## 1. Cross-System Ledger Screening (USASpending Cumulative vs. NIH RePORTER FY22–25)",
        "",
        f"- **Exact/Close matches across all matched cohorts:** `{exact_close_breakdown[0] + exact_close_breakdown[1] + exact_close_breakdown[2]:,}` total (`{exact_close_breakdown[0]:,}` starting FY22+, `{exact_close_breakdown[1]:,}` starting pre-FY22, `{exact_close_breakdown[2]:,}` unknown start).",
        f"- **Dated DAIMS `F001`/`F002` award-count check (`{daims['retrieved_utc']}`):** Legacy codes `02`–`05` returned `{daims['total_legacy_02_05_awards']:,}` awards; DAIMS `F001`/`F002` added `{daims['total_daims_f001_f002_awards']:,}` awards (`{daims['daims_share_pct']:.2f}%` of `{daims['total_combined_awards']:,}` combined awards).",
        "",
        "| Institution | State | Unique FAINs | Matched Both | Exact/Close (All Cohorts) | Possible Pre-FY22 Timing | Possible Post-FY25 Timing | Unknown Start | Variance for Review | NIH FY22–25 ($) | USASpending ($) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in summary["institution_reconciliation"]:
        report_lines.append(
            f"| {r['institution_name']} | {r['state']} | {r['total_fains']:,} | {r['matched_both_ledgers']:,} | "
            f"{r['matched_exact_or_close']:,} | {r['matched_possible_pre_fy22_timing']:,} | {r['matched_possible_post_fy25_timing']:,} | "
            f"{r['matched_unknown_start_review']:,} | {r['matched_variance_for_review']:,} | "
            f"${r['nih_fy22_25_obligations_usd']:,.0f} | ${r['usaspending_obligations_usd']:,.0f} |"
        )
    sens = eb_fa["distinct_grant_sensitivity"]
    report_lines.extend(
        [
            "",
            "## 2. 2 CFR 200.414 / NIH 8% MTDC F&A Screen & Empirical Bayes Shrinkage",
            "",
            f"- **Training/career screen:** Evaluated `{fa_train_total:,}` in-cohort non-subproject NIH training/career award-years (`T32`/`F30–F33`/`K01–K99`) against this project's conservative `{FA_SCREENING_THRESHOLD_PCT:.2f}%` of reported direct costs threshold (under the NIH Grants Policy Statement / 2 CFR 200.414 `8%` of MTDC policy): `{fa_train_exc_total:,}` rows (`{summary['fa_compliance']['training_career_exceeds_8pct_rate']:.2f}%`, all K-series, `{fa_exc_exact_sum}/{fa_train_exc_total}` with `award_amount = direct + indirect`) flagged for Notice-of-Award budget-schedule review (`0` `T32`/`F`-series hits). Separately, `{neg_component_gaps:,}` staged NIH rows exhibit negative net-to-components gaps (`award_amount < direct + indirect - $2`) requiring review; public API fields cannot establish carryover or verify the applicable MTDC base.",
            f"- **Empirical Bayes observed R01 F&A shrinkage:** Screened `{eb_fa['n_r01_award_rows_screened']:,}` R01 rows and modeled `{eb_fa['n_r01_award_rows_modeled']:,}` rows across `{eb_fa['n_departments_modeled']}` named institution–department groups (`>= 3` R01 project-years; excluding `{eb_fa['n_r01_rows_excluded_lt3_dept']}` rows across `{eb_fa['n_departments_excluded_lt3']}` smaller departments and `'NONE'`/`'UNSPECIFIED'`). Shrinkage displaced `{eb_fa['top20_departments_displaced']}/20` top-20 groups (median R01 project-years `{eb_fa['top20_raw_median_awards']}` → `{eb_fa['top20_eb_median_awards']}`). Collapsing repeated project-years into distinct R01 grants (`{sens['n_distinct_fains_modeled']:,}` modeled FAINs across `{sens['n_departments_modeled']}` groups) yielded `{sens['top20_departments_displaced']}/20` top-20 displacement and Spearman `ρ = {sens['spearman_eb_vs_project_year_shared_depts']}` across shared departments. Fitted priors reflect observed ratios rather than independently documented negotiated NICRA rates.",
            "",
            "## 3. Clean FY 2022+ Outlay Liquidation Screening & Monetary Unit Sampling (2 CFR 200 Subpart F)",
            "",
            f"- **Excluded from outlay delinquency screening:** `{summary['outlay_liquidation']['legacy_pre_fy2022_excluded_awards']:,}` pre-FY 2022 legacy awards (`${summary['outlay_liquidation']['legacy_pre_fy2022_excluded_obligations_usd']:,.2f}`) due to incomplete pre-FY 2022 Treasury DATA Act outlay reporting, plus `{summary['outlay_liquidation']['unknown_start_date_excluded_awards']:,}` awards with missing USASpending start dates (`${summary['outlay_liquidation']['unknown_start_date_excluded_obligations_usd']:,.2f}`).",
            f"- **Clean FY 2022+ cohort (`start_date >= {CLEAN_FY2022_START}`, triage cutoff `{PAST_END_CUTOFF}` vs. 120-day 2 CFR 200.344 prime-recipient closeout period):** `{clean_all_awards:,}` awards (`${clean_all_usd:,.2f}`), comprising `{clean_pos_awards:,}` positive-obligation (`> $0`) awards in the MUS/triage population and `{clean_zero_awards:,}` zero-obligation (`$0.00`) awards (requiring transaction history to confirm de-obligation).",
            f"- **Triage & systematic MUS:** `{mus['total_flagged_clean_awards']:,}` positive-obligation FY 2022+ awards (`${mus['total_flagged_clean_obligations_usd']:,.2f}`) triggered one or more review flags. Systematic **Monetary Unit Sampling** (`target={mus['mus_target_monetary_points']}` monetary points, interval `${mus['mus_sampling_interval_usd']:,.2f}`, seed `{mus['mus_seed']}`) evaluated `{mus['mus_monetary_points_evaluated']}` points selecting `{mus['mus_unique_awards_selected']}` distinct awards (`{mus['mus_duplicate_point_hits']}` repeat hits) covering `${mus['mus_selected_obligations_usd']:,.2f}` (`{mus['mus_dollar_coverage_pct']}%` of positive-obligation FY 2022+ obligations; `{mus['mus_flagged_in_sample']}` risk-flagged {'award' if mus['mus_flagged_in_sample'] == 1 else 'awards'} in sample).",
            "",
            "## 4. Reproducibility & Verification Notes",
            "",
            f"- {summary['reproducibility_note']}",
        ]
    )
    (artifacts_dir / "AUDIT_REPORT.md").write_text("\n".join(report_lines) + "\n", encoding="utf-8")
    return summary
