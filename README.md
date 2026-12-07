# Federal Health-Research Grant Reconciliation & 2 CFR 200 Audit Triage Warehouse

A reproducible, 100% real-public-data DuckDB + SQL + Python analytics and compliance-screening warehouse pairing **U.S. Treasury USASpending.gov cumulative federal assistance obligations and outlays** (grants and cooperative agreements) against **NIH RePORTER FY 2022–2025 direct and indirect (F&A) project-year awards** across **six major U.S. academic medical centers**:

- **University of Michigan (Ann Arbor)** (`GNJ7BBP73WE9`, MI)
- **University of Minnesota** (`KABJZBBJ4B54`, MN)
- **UT Southwestern Medical Center** (`YZJ6DKPM4W63`, TX)
- **UT MD Anderson Cancer Center** (`S3GMKS8ELA16`, TX)
- **Johns Hopkins University** (`FTMTDMBR29C7`, MD)
- **UC San Francisco (UCSF)** (`KMH5K9V7S518`, CA)

All 12 raw extracts are official U.S. government public-domain records (`17 U.S.C. § 105`), SHA-256-pinned in [`data/source_manifest.json`](data/source_manifest.json) with retrieval UTC and observed HTTP `Date` headers recorded separately in [`data/PROVENANCE.md`](data/PROVENANCE.md) — zero synthetic records and zero API keys. Agency record first-publication dates remain unset (`null`) where the APIs do not supply them.

**Each source ties to the warehouse at `$0.00` variance. Cross-source differences are screened for review.**

## Key Data Engineering & Audit Controls Implemented

1. **Snapshot-safe hydration & fail-closed manifest verification (`hydrate.py`):**
   - Default `hydrate` validates all 12 staged extracts against the **existing installed pin** before modifying anything; if live API responses differ, hydration fails clearly and leaves the installed snapshot intact.
   - Explicit re-pinning (`hydrate --write-manifest`) verifies the complete staged generation (12 cohort sources, NIH fiscal-year partition and `appl_id` uniqueness, USASpending agency/subagency/UEI/assistance `Award Type`, and exact DAIMS metadata-to-row-distribution parity) and activates raw extracts, `source_manifest.json`, and `PROVENANCE.md` together with full rollback on interruption.
2. **Row-level UEI/organization quarantine & grant/cooperative-agreement scope alignment (`warehouse.py`):**
   - Validates every NIH row's `organization.primary_uei` and `organization.org_name` (and every USASpending row's `Recipient UEI`, `Awarding Agency`, `Awarding Sub Agency`, and `Award Type`). Three University of Minnesota Duluth rows (`LPCTM8BS8NF3`, `R15AA030673` & `R15GM128143`, `$940,246.00`) are retained in `raw_nih_projects` and quarantined in `quarantine_out_of_cohort_nih`.
   - Because USASpending is scoped to grants and cooperative agreements (`02`–`05`, `F001`/`F002`), `48` in-cohort NIH non-grant keys (`41` `N01`/`N02` R&D contracts = `$147,124,144.00`; `7` `OT2` Other Transactions = `$16,854,968.00`; total `$163,979,112.00`) are retained in `fct_nih_core_award_fy22_25` and `nih_out_of_comparison_scope_awards` and excluded from the comparable grant/cooperative-agreement mart (`$13,096,315,197.00` across `9,911` comparable NIH keys; `13,159` total comparison keys).
3. **USASpending legacy (`02`–`05`) + DAIMS (`F001`/`F002`) evidence:** Preserves `"Award Type"` on every pinned USASpending row and verifies exact per-institution parity between the observed `"Award Type"` distribution and the dated `/api/v2/search/spending_by_award_count/` ledger in `data/source_manifest.json` and `data/PROVENANCE.md`.
4. **Evidence-based cross-system screening (`warehouse.py`):** Distinguishes exact/close matches across all matched cohorts (`1,558` FY22+ and `45` pre-FY22), *possible* pre-FY 2022 timing explanations, *possible* post-FY 2025 timing explanations (both requiring dated funding actions to confirm), unknown-start-date review items, and matched variances for review.
5. **Treasury DATA Act exclusions, cutoff labels & 25-point triage (`warehouse.py`, `analytics.py`):** Separately excludes pre-FY 2022 legacy awards and unknown-start-date awards, separates missing end dates from cutoff tests, states both past-end liquidation thresholds (`>= $50,000` unliquidated AND `< 85%` outlayed before the `2026-06-30` conservative triage cutoff vs. the 120-day 2 CFR 200.344 prime-recipient closeout period), preserves `NULL` outlays as distinct from `$0`, distinguishes zero-obligation (`$0.00`) awards from confirmed de-obligations, and reports all triage score bands (`568` at `>= 25` points, `2,340` at `1–24` points, `2,049` at `0` points).
6. **NIH F&A exploratory review screen & Empirical Bayes (`analytics.py`):** Publishes the 18-code mechanism allowlist (`T32/T34/T35/T90/TL1`, `K01/K08/K12/K22/K23/K24/K25/K99/KL2`, `F30–F33`), distinguishes NIH's 8% MTDC policy for institutional training/career awards from individual fellowships (all `1,741` `F`-series rows report `$0` indirect costs), identifies `8.05%` of reported direct costs as this project's exploratory review threshold (Notice-of-Award review; public API fields cannot infer MTDC bases or carryover), and pairs the primary R01 project-year Empirical Bayes fit (`11,115` rows across `175` groups) with an institution–department–FAIN sensitivity fit (`4,211` observations representing `4,135` distinct institution–FAIN keys across `159` groups).
7. **Systematic MUS & 7-tab detail-linked Excel workpaper (`analytics.py`):** Seeded systematic Monetary Unit Sampling (`target=50` monetary points, `seed=20261206`) distinguishing monetary points from distinct awards, plus a 7-tab Excel audit workpaper (`artifacts/federal_grant_audit_workpaper.xlsx`) where all 9 executive controls link via live cross-sheet formulas to detail tabs.

## Exact Replay vs. Live Refresh from a Clean Clone

- **Tracked vs. gitignored inputs:** `data/source_manifest.json` and `data/PROVENANCE.md` (containing SHA-256 digests, byte sizes, row counts, retrieval UTC timestamps, observed HTTP `Date` headers, and unset `null` agency publication dates) are tracked in git, whereas the 12 large raw JSONL extracts under `data/raw/` (`~64 MB`) are gitignored.
- **Exact historical replay:** Reproducing the exact pinned snapshot (`audit_summary.json`, `AUDIT_REPORT.md`, and `grant_reconciliation_mart.csv` byte for byte, and all 7 sheets/values/formulas/formatting of `federal_grant_audit_workpaper.xlsx` except ZIP/workbook write timestamps) requires placing the retained, checksum-matched `data/raw/*.jsonl` snapshot matching `data/source_manifest.json` and running `hydrate verify` followed by `pipeline`.
- **Live refresh (`hydrate --write-manifest`):** Because NIH RePORTER and USASpending.gov are continuously updated live federal APIs, running `hydrate --write-manifest` from a clean clone creates a **new dated snapshot** (updating `data/raw/`, `data/source_manifest.json`, and `data/PROVENANCE.md` atomically). Running default `hydrate` without `--write-manifest` checks live extracts against the existing pinned manifest and fails without mutating the installed snapshot if live data have changed.

## Reproduce Locally

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# 1. Verify retained pinned raw files (or run `hydrate --write-manifest` to create a new dated snapshot)
PYTHONPATH=src .venv/bin/python -m federal_grant_audit.hydrate verify

# 2. Rebuild DuckDB warehouse, run 12/12 SQL controls, and export JSON/CSV/Markdown/Excel artifacts
PYTHONPATH=src .venv/bin/python -m federal_grant_audit.pipeline

# 3. Run unit, security, and integration test suite
PYTHONPATH=src .venv/bin/pytest -v
```
