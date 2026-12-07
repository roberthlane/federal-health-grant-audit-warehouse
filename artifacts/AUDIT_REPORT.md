# Federal Health-Research Grant Screening & 2 CFR 200 Audit Triage Report

- **Data sources:** 12 SHA-256-pinned official U.S. government API extracts (`NIH RePORTER API v2` + `USASpending.gov API v2`; `17 U.S.C. § 105`; zero synthetic records).
- **Each source ties to the warehouse at `$0.00` variance.** Cross-source differences are screened for review (`12/12` automated SQL controls passed).
- **Warehouse scale, quarantine & comparison scope:** `41,625` raw federal rows (`28,989` NIH RePORTER FY 2022–2025 project-years + `12,636` USASpending HHS/NIH grant/coop awards). `3` out-of-cohort NIH rows (`$940,246.00`, UMN Duluth UEI `LPCTM8BS8NF3`) are quarantined with provenance preserved, leaving `28,986` in-cohort NIH rows (`$13,260,294,309.00` across `9,959` keys). Excluding `48` in-cohort NIH non-grant keys (`41` `N01`/`N02` contracts = `$147,124,144.00`; `7` `OT2` Other Transactions = `$16,854,968.00`; total `$163,979,112.00`) aligns the comparable grant/cooperative-agreement population at **`$13,096,315,197.00`** (`9,911` NIH keys) paired against **`$31,644,284,062.02`** (`12,636` USASpending keys) across **`13,159` comparable `(UEI, FAIN)` keys** (`$18,547,968,865.02` reporting-window difference).

## 1. Scope-Aligned Cross-System Screening (USASpending Cumulative vs. Comparable NIH FY22–25)

- **Exact/Close matches across all matched cohorts:** `1,603` total (`1,558` starting FY22+, `45` starting pre-FY22, `0` unknown start). Pre-FY22 and post-FY25 timing buckets represent *possible* timing explanations that require dated funding actions to confirm.
- **Dated DAIMS `F001`/`F002` award-count check (`2026-12-07T22:19:47Z`):** Legacy codes `02`–`05` returned `6,051` awards; DAIMS `F001`/`F002` added `6,585` awards (`52.11%` of `12,636` combined awards).

| Institution | State | Comparable Keys | Matched Both | Exact/Close (All Cohorts) | Possible Pre-FY22 Timing | Possible Post-FY25 Timing | Unknown Start | Variance for Review | Comparable NIH FY22–25 ($) | USASpending ($) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Johns Hopkins University | MD | 3,305 | 2,315 | 410 | 1,063 | 701 | 0 | 141 | $3,394,593,568 | $8,450,373,847 |
| UC San Francisco (UCSF) | CA | 3,100 | 2,257 | 364 | 1,060 | 735 | 1 | 97 | $3,272,829,903 | $7,839,606,756 |
| University of Michigan (Ann Arbor) | MI | 2,970 | 2,118 | 387 | 968 | 667 | 2 | 94 | $2,874,772,481 | $6,892,922,355 |
| University of Minnesota | MN | 1,684 | 1,185 | 215 | 549 | 364 | 2 | 55 | $1,590,633,707 | $3,623,571,767 |
| UT Southwestern Medical Center | TX | 1,290 | 937 | 150 | 439 | 316 | 0 | 32 | $1,181,861,669 | $2,817,209,892 |
| UT MD Anderson Cancer Center | TX | 810 | 576 | 77 | 285 | 188 | 0 | 26 | $781,623,869 | $2,020,599,444 |

## 2. NIH F&A Exploratory Review Screen & Empirical Bayes Observed R01 Shrinkage

- **Exploratory review screen (`>8.05%` of reported direct costs):** Evaluated `5,366` in-cohort non-subproject NIH project-years across the 18-code mechanism allowlist (`T32/T34/T35/T90/TL1`: `909` institutional training rows; `K01/K08/K12/K22/K23/K24/K25/K99/KL2`: `2,716` career-development rows; `F30/F31/F32/F33`: `1,741` individual fellowship rows, which follow separate institutional-allowance policy and all report `$0` indirect costs). `15` observations (`0.28%`, all K-series, `15/15` with `award_amount = direct + indirect`) exceeded the `8.05%` exploratory threshold and warrant Notice-of-Award budget-schedule review (`0` `T`/`F` hits). Separately, `1,751` staged NIH rows exhibit negative net-to-components gaps (`award_amount < direct + indirect - $2`) requiring review; public API fields cannot verify MTDC bases or establish carryover ([NIH Grants Policy Statement](https://grants.nih.gov/grants/policy/nihgps/nihgps_2024.pdf#page=169)).
- **Empirical Bayes observed R01 F&A shrinkage:** Primary fit screened `11,126` R01 project-years and modeled `11,115` project-years across `175` named institution–department groups (`>= 3` project-years; excluding `11` rows across `7` smaller groups), displacing `2/20` top-20 groups (median R01 project-years `36.5` → `46.5`). Sensitivity fit modeled `4,211` institution–department–FAIN observations across `159` groups (representing `4,135` distinct institution–FAIN keys because one grant can appear in more than one department), yielding `3/20` displacement and Spearman `ρ = 0.9623`. Fitted priors reflect observed ratios rather than independently documented negotiated NICRA rates.

## 3. Clean FY 2022+ Outlay Cutoff Screening & Monetary Unit Sampling (2 CFR 200 Subpart F)

- **Excluded from outlay delinquency screening:** `7,643` pre-FY 2022 legacy awards (`$24,051,735,762.53`) due to incomplete pre-FY 2022 Treasury DATA Act outlay coverage, plus `18` awards with missing USASpending start dates (`$21,988,168.86`).
- **Clean FY 2022+ cohort (`start_date >= 2021-10-01`, cutoff `2026-06-30` vs. 120-day 2 CFR 200.344 prime-recipient closeout period):** `4,975` awards (`$7,570,560,130.63`), comprising `4,957` positive-obligation (`> $0`) awards in the triage/MUS population and `18` zero-obligation (`$0.00`) awards (requiring transaction history to confirm de-obligation). Past-cutoff flags require **at least `$50,000` unliquidated AND `< 85%` outlayed**; awards with missing end dates (`4` with `$0` obligations/outlays, `2` with null outlays) are separated from cutoff tests.
- **Triage score bands & systematic MUS (`4,957` positive FY 2022+ awards):** `568` awards (`$415,396,460.06`) met the `>= 25`-point triage threshold, `2,340` scored `1–24` points (informational), and `2,049` scored `0` points. Systematic **Monetary Unit Sampling** (`target=50` monetary points, interval `$151,411,202.61`, seed `20261206`) evaluated `50` points selecting `50` distinct awards (`0` repeat hits) covering `$263,801,052.00` (`3.48%` of positive-obligation FY 2022+ obligations; `1` risk-flagged award in sample).

## 4. Reproducibility & Verification Notes

- From pinned raw extracts, audit_summary.json, AUDIT_REPORT.md, and grant_reconciliation_mart.csv reproduce byte for byte (with FAIN as final tie-breaker sort key). federal_grant_audit_workpaper.xlsx reproduces identically across all 7 sheets, cells, formulas, and formatting while ZIP/workbook timestamp metadata differs per write.
