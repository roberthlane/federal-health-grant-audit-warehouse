# Federal Health-Research Grant Screening & 2 CFR 200 Audit Triage Report

- **Data sources:** 12 SHA-256-pinned official U.S. government API extracts (`NIH RePORTER API v2` + `USASpending.gov API v2`; `17 U.S.C. § 105`; zero synthetic records).
- **Warehouse scale & quarantine:** `41,625` raw federal rows (`28,989` NIH RePORTER FY 2022–2025 project-years + `12,636` USASpending HHS/NIH award rows). `3` out-of-cohort NIH rows (`$940,246.00`, distinct campus UEI outside the 6-AMC cohort) are quarantined with provenance preserved, leaving `28,986` in-cohort NIH rows and `12,636` USASpending awards screened across `13,207` unique in-cohort `(UEI, FAIN)` awards.
- **Source-to-mart tie-out:** Both source totals tie to the warehouse at `$0.00` variance (`11/11` automated SQL checks passed). The `$18,383,989,753.02` cross-source difference compares windowed FY 2022–2025 NIH parent obligations (`$13,260,294,309.00`) against cumulative USASpending obligations (`$31,644,284,062.02`) and is screened for review.

## 1. Cross-System Ledger Screening (USASpending Cumulative vs. NIH RePORTER FY22–25)

- **Exact/Close matches across all matched cohorts:** `1,603` total (`1,558` starting FY22+, `45` starting pre-FY22, `0` unknown start).
- **Dated DAIMS `F001`/`F002` award-count check (`2026-12-07T22:19:47Z`):** Legacy codes `02`–`05` returned `6,051` awards; DAIMS `F001`/`F002` added `6,585` awards (`52.11%` of `12,636` combined awards).

| Institution | State | Unique FAINs | Matched Both | Exact/Close (All Cohorts) | Possible Pre-FY22 Timing | Possible Post-FY25 Timing | Unknown Start | Variance for Review | NIH FY22–25 ($) | USASpending ($) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Johns Hopkins University | MD | 3,321 | 2,315 | 410 | 1,063 | 701 | 0 | 141 | $3,472,896,615 | $8,450,373,847 |
| UC San Francisco (UCSF) | CA | 3,106 | 2,257 | 364 | 1,060 | 735 | 1 | 97 | $3,306,666,910 | $7,839,606,756 |
| University of Michigan (Ann Arbor) | MI | 2,975 | 2,118 | 387 | 968 | 667 | 2 | 94 | $2,898,277,534 | $6,892,922,355 |
| University of Minnesota | MN | 1,699 | 1,185 | 215 | 549 | 364 | 2 | 55 | $1,608,331,133 | $3,623,571,767 |
| UT Southwestern Medical Center | TX | 1,293 | 937 | 150 | 439 | 316 | 0 | 32 | $1,184,921,331 | $2,817,209,892 |
| UT MD Anderson Cancer Center | TX | 813 | 576 | 77 | 285 | 188 | 0 | 26 | $789,200,786 | $2,020,599,444 |

## 2. 2 CFR 200.414 / NIH 8% MTDC F&A Screen & Empirical Bayes Shrinkage

- **Training/career screen:** Evaluated `5,366` in-cohort non-subproject NIH training/career award-years (`T32`/`F30–F33`/`K01–K99`) against this project's conservative `8.05%` of reported direct costs threshold (under the NIH Grants Policy Statement / 2 CFR 200.414 `8%` of MTDC policy): `15` rows (`0.28%`, all K-series, `15/15` with `award_amount = direct + indirect`) flagged for Notice-of-Award budget-schedule review (`0` `T32`/`F`-series hits). Separately, `1,751` staged NIH rows exhibit negative net-to-components gaps (`award_amount < direct + indirect - $2`) requiring review; public API fields cannot establish carryover or verify the applicable MTDC base.
- **Empirical Bayes observed R01 F&A shrinkage:** Screened `11,126` R01 rows and modeled `11,115` rows across `175` named institution–department groups (`>= 3` R01 project-years; excluding `11` rows across `7` smaller departments and `'NONE'`/`'UNSPECIFIED'`). Shrinkage displaced `2/20` top-20 groups (median R01 project-years `36.5` → `46.5`). Collapsing repeated project-years into distinct R01 grants (`4,211` modeled FAINs across `159` groups) yielded `3/20` top-20 displacement and Spearman `ρ = 0.9623` across shared departments. Fitted priors reflect observed ratios rather than independently documented negotiated NICRA rates.

## 3. Clean FY 2022+ Outlay Liquidation Screening & Monetary Unit Sampling (2 CFR 200 Subpart F)

- **Excluded from outlay delinquency screening:** `7,643` pre-FY 2022 legacy awards (`$24,051,735,762.53`) due to incomplete pre-FY 2022 Treasury DATA Act outlay reporting, plus `18` awards with missing USASpending start dates (`$21,988,168.86`).
- **Clean FY 2022+ cohort (`start_date >= 2021-10-01`, triage cutoff `2026-06-30` vs. 120-day 2 CFR 200.344 prime-recipient closeout period):** `4,975` awards (`$7,570,560,130.63`), comprising `4,957` positive-obligation (`> $0`) awards in the MUS/triage population and `18` zero-obligation (`$0.00`) awards (requiring transaction history to confirm de-obligation).
- **Triage & systematic MUS:** `568` positive-obligation FY 2022+ awards (`$415,396,460.06`) triggered one or more review flags. Systematic **Monetary Unit Sampling** (`target=50` monetary points, interval `$151,411,202.61`, seed `20261206`) evaluated `50` points selecting `50` distinct awards (`0` repeat hits) covering `$263,801,052.00` (`3.48%` of positive-obligation FY 2022+ obligations; `1` risk-flagged award in sample).

## 4. Reproducibility & Verification Notes

- From pinned raw extracts, audit_summary.json, AUDIT_REPORT.md, and grant_reconciliation_mart.csv reproduce byte for byte (with FAIN as final tie-breaker sort key). federal_grant_audit_workpaper.xlsx reproduces identically across all 7 sheets, cells, and formulas while ZIP/workbook timestamp metadata differs per write.
