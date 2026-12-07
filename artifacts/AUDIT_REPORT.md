# Federal Health-Research Grant Reconciliation & 2 CFR 200 Audit Triage Report

- **Data sources:** 12 SHA-256-pinned official U.S. government API extracts (`NIH RePORTER API v2` + `USASpending.gov API v2`; `17 U.S.C. § 105`; zero synthetic records).
- **Warehouse scale:** `41,625` raw federal rows (`28,989` NIH RePORTER FY 2022–2025 project-years + `12,636` USASpending HHS/NIH award rows) reconciled into `13,209` unique `(UEI, FAIN)` awards across 6 major U.S. academic medical centers.
- **Automated SQL & dollar tie-out tests:** `9/9` passed (`$0.00` variance across all detail-to-mart schedules).

## 1. Cross-System Ledger Reconciliation (USASpending Obligations vs. NIH RePORTER FY22–25)

| Institution | State | Unique FAINs | Matched Both | Exact/Close (FY22+) | Pre-FY22 Carryover | FY26+ Continuation | True Variance | NIH FY22–25 ($) | USASpending ($) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Johns Hopkins University | MD | 3,321 | 2,315 | 410 | 1,063 | 701 | 141 | $3,472,896,615 | $8,450,373,847 |
| UC San Francisco (UCSF) | CA | 3,106 | 2,257 | 364 | 1,061 | 735 | 97 | $3,306,666,910 | $7,839,606,756 |
| University of Michigan (Ann Arbor) | MI | 2,975 | 2,118 | 387 | 970 | 667 | 94 | $2,898,277,534 | $6,892,922,355 |
| University of Minnesota | MN | 1,701 | 1,185 | 215 | 551 | 364 | 55 | $1,609,271,379 | $3,623,571,767 |
| UT Southwestern Medical Center | TX | 1,293 | 937 | 150 | 439 | 316 | 32 | $1,184,921,331 | $2,817,209,892 |
| UT MD Anderson Cancer Center | TX | 813 | 576 | 77 | 285 | 188 | 26 | $789,200,786 | $2,020,599,444 |

## 2. 2 CFR 200.414 Indirect Cost (F&A) Cap Screen & Empirical Bayes Department Shrinkage

- Tested `5,366` non-subproject NIH training/career award-years (`T32`/`F30–F33`/`K01–K99`) against the conservative `8.05%` indirect/direct upper-bound benchmark: `15` exceptions (`0.28%`, all K-series career awards reflecting Notice-of-Award direct-cost carryover offsets while indirect stayed at 8% of the unreduced base) flagged for budget-schedule workpaper review, with `0` `T32`/`F`-series exceptions.
- Across `175` named AMC departments (`>= 3` R01 project-years; excluding `'NONE'`/`'UNSPECIFIED'`), hierarchical normal-normal Empirical Bayes shrinkage displaced `2/20` top-20 F&A departments (median R01 count shifting from `36.5` to `46.5`).

## 3. Clean FY 2022+ Outlay Liquidation Audit & Monetary Unit Sampling (2 CFR 200 Subpart F)

- Strictly excluded `7,661` pre-FY 2022 legacy awards (`$24,073,723,931`) from outlay delinquency scoring due to Treasury DATA Act pre-FY 2022 outlay reporting cutoffs.
- On the clean FY 2022+ cohort (`4,957` awards, `$7,570,560,131` obligated): `568` awards (`$415,396,460`) triggered one or more reconciliation, outlay-liquidation, or F&A triage flags.
- Systematic **Monetary Unit Sample (MUS)** (`n=50`, interval `$151,411,203`, seed `20261206`) selected `50` unique awards covering `$263,801,052` (`3.48%` of clean FY 2022+ obligations; `1` flagged awards inside the MUS sample).
