# Federal Health-Research Grant Reconciliation & 2 CFR 200 Audit Triage Warehouse

A reproducible, 100% real-public-data DuckDB + SQL + Python analytics and compliance-screening warehouse pairing **U.S. Treasury USASpending.gov cumulative federal assistance obligations and outlays** against **NIH RePORTER FY 2022–2025 direct and indirect (F&A) project-year awards** across **six major U.S. academic medical centers**:

- **University of Michigan (Ann Arbor)** (`GNJ7BBP73WE9`, MI)
- **University of Minnesota** (`KABJZBBJ4B54`, MN)
- **UT Southwestern Medical Center** (`YZJ6DKPM4W63`, TX)
- **UT MD Anderson Cancer Center** (`S3GMKS8ELA16`, TX)
- **Johns Hopkins University** (`FTMTDMBR29C7`, MD)
- **UC San Francisco (UCSF)** (`KMH5K9V7S518`, CA)

All 12 raw extracts are official U.S. government public-domain records (`17 U.S.C. § 105`), SHA-256-pinned in [`data/source_manifest.json`](data/source_manifest.json) with retrieval UTC and observed HTTP `Date` headers recorded separately in [`data/PROVENANCE.md`](data/PROVENANCE.md) — zero synthetic records and zero API keys. Agency record first-publication dates remain unset (`null`) where the APIs do not supply them.

**Both source totals tie to the warehouse at `$0.00` variance. The cross-source differences are screened for review.**

## Key Data Engineering & Audit Controls Implemented

1. **Fail-closed source hydration & manifest verification (`hydrate.py`):** Enforces exactly 1 NIH RePORTER and 1 USASpending.gov source per configured institution (12 sources total), validates source identity, UEI, expected filename, endpoint, fiscal window, exact paginated request specification and payload SHA-256, RFC 2822 HTTP `Date` vs. explicit `missing` status, and strict API pagination completeness before atomically promoting staged extracts.
2. **Row-level UEI/organization attribution & quarantine (`warehouse.py`):** Validates each NIH row's `organization.primary_uei` and `organization.org_name` (and each USASpending row's `Recipient UEI`) before assigning reconciliation keys. Out-of-cohort rows (e.g., 3 University of Minnesota Duluth rows under UEI `LPCTM8BS8NF3` totaling `$940,246` returned by NIH RePORTER's `org_names` match on `"UNIVERSITY OF MINNESOTA"`) are preserved in `raw_nih_projects` and quarantined into `quarantine_out_of_cohort_nih`, verified by an automated SQL raw-to-staged-plus-quarantine conservation test.
3. **USASpending legacy (`02`–`05`) + DAIMS (`F001`/`F002`) evidence:** Preserves `"Award Type"` on every pinned USASpending row alongside a dated `/api/v2/search/spending_by_award_count/` legacy-vs-DAIMS comparison across all 6 institutions in `data/source_manifest.json` and `data/PROVENANCE.md`.
4. **Evidence-based cross-system screening (`warehouse.py`):** Distinguishes exact/close matches across all matched cohorts (explicitly reporting pre-FY 2022 vs. FY 2022+ start dates), *possible* pre-FY 2022 timing screens, *possible* post-FY 2025 timing screens, unknown-start-date review items, and matched variances for review—without overclaiming timing proof absent dated funding actions.
5. **Treasury DATA Act pre-FY 2022 & unknown-start exclusions (`warehouse.py`, `analytics.py`):** Separately excludes pre-FY 2022 legacy awards and awards with missing USASpending start dates from outlay delinquency screening, preserves `NULL` outlays as distinct from `$0`, tracks zero-obligation (`$0.00`) awards separately from the positive-obligation Monetary Unit Sampling population, and applies a documented `2026-06-30` conservative triage cutoff (distinct from the standard 120-day 2 CFR 200.344 prime-recipient closeout period).
6. **2 CFR 200.414 / NIH 8% MTDC F&A screening & Empirical Bayes (`analytics.py`):** Screens training/career award-years (`T32`/`F30–F33`/`K01–K99`) using `8.05%` of reported direct costs as this project's conservative screening threshold (under NIH's 8% of MTDC policy), framing flagged rows and negative net-to-components gaps (`award_amount < direct + indirect - $2`) strictly as observations for Notice-of-Award review. Fits hierarchical normal-normal Empirical Bayes shrinkage on observed R01 F&A ratios across named institution–department groups (`>= 3` R01 rows), paired with a distinct-FAIN sensitivity check.
7. **Systematic MUS & detail-formula Excel workpaper (`analytics.py`):** Seeded systematic Monetary Unit Sampling (`target=50` monetary points, `seed=20261206`) distinguishing sampled monetary points from distinct awards, plus a 7-tab Excel audit workpaper (`artifacts/federal_grant_audit_workpaper.xlsx`) where every reported `$0.00`/`0` control check in `Executive_TieOut_Summary` links via live cross-sheet formula to detail tabs.

## Reproducibility

From verified pinned raw extracts:
- **Byte-for-byte reproducible:** `artifacts/audit_summary.json`, `artifacts/AUDIT_REPORT.md`, and `artifacts/grant_reconciliation_mart.csv` (sorted deterministically with `fain` as the final tie-breaker).
- **Content- and formula-identical:** `artifacts/federal_grant_audit_workpaper.xlsx` reproduces identically across all 7 sheets, cells, and formulas; ZIP/workbook write timestamps differ in file metadata.

## Reproduce Locally

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# 1. Verify pinned raw files (or run `hydrate --write-manifest` to refresh from NIH/USASpending APIs)
PYTHONPATH=src .venv/bin/python -m federal_grant_audit.hydrate verify

# 2. Rebuild DuckDB warehouse, run 11/11 SQL checks, and export JSON/CSV/Markdown/Excel artifacts
PYTHONPATH=src .venv/bin/python -m federal_grant_audit.pipeline

# 3. Run unit & integration test suite
PYTHONPATH=src .venv/bin/pytest -v
```
