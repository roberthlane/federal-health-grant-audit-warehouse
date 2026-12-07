# Federal Health-Research Grant Reconciliation & 2 CFR 200 Audit Triage Warehouse

A reproducible, 100% real-public-data DuckDB + SQL + Python analytics and compliance-audit warehouse reconciling **U.S. Treasury USASpending.gov federal assistance obligations and outlays** against **NIH RePORTER direct and indirect (F&A) project-level awards** across **six major U.S. academic medical centers** (`FY 2022–FY 2025`):

- **University of Michigan (Ann Arbor)** (`GNJ7BBP73WE9`, MI)
- **University of Minnesota** (`KABJZBBJ4B54`, MN)
- **UT Southwestern Medical Center** (`YZJ6DKPM4W63`, TX)
- **UT MD Anderson Cancer Center** (`S3GMKS8ELA16`, TX)
- **Johns Hopkins University** (`FTMTDMBR29C7`, MD)
- **UC San Francisco (UCSF)** (`KMH5K9V7S518`, CA)

All 12 raw extracts (`41,625` raw rows totaling `$13.26B` in FY 2022–2025 NIH RePORTER parent awards and `$31.64B` in cumulative USASpending HHS/NIH obligations across `13,209` unique `(UEI, FAIN)` grants) are official U.S. government public-domain data (`17 U.S.C. § 105`), SHA-256-pinned in [`data/source_manifest.json`](data/source_manifest.json) with full provenance in [`data/PROVENANCE.md`](data/PROVENANCE.md) — zero synthetic fixtures and zero API keys.

## Real Federal Data Engineering & Audit Controls Implemented

1. **2026 USASpending DAIMS `F001`/`F002` award-type capture:** Querying only legacy FABS grant codes (`02–05`) silently drops >50% of active NIH grants migrated to `F001`/`F002` (such as U-M's `$463.4M` Health & Retirement Study `U01AG009740` and `$130.5M` Rogel Cancer Center Core Grant `P30CA046592`). Combining `02–05` with `F001`/`F002` achieves 100% grant capture (`94.2%` of NIH RePORTER core FAINs matched across both ledgers).
2. **NIH Notice-of-Award carryover-offset awareness:** Automated SQL verification proves `0` of `28,989` NIH rows have unexplained positive excess (`award_amount > direct + indirect + $2`), while surfacing `1,751` Notice-of-Award carryover-offset rows (`award_amount < direct + indirect`). Subprojects are excluded from parent obligation totals to prevent double-counting `P01`/`P30`/`U54` centers.
3. **Structural timing separation vs. true audit exceptions:** Separates exact/close matches, pre-FY 2022 multi-year carryover (`start_date < 2021-10-01`), and post-window FY 2026+ continuations (`end_date > 2025-09-30` with `usa > nih`) from **true cross-ledger variance exceptions** (e.g., closed-award de-obligations or unmatched variances).
4. **Treasury DATA Act pre-FY 2022 outlay cutoff & 2 CFR 200.344 liquidation audit:** Strictly excludes pre-FY 2022 legacy awards from outlay delinquency scoring to avoid false positives from incomplete pre-FY 2022 outlay reporting; audits clean FY 2022+ awards for past-end unliquidated balances (`>=$50K`, `<85%` outlayed past end date + 90-day grace), aged zero-outlay awards (`>=$250K`), and negative unexpended balances (`outlays > obligation`).
5. **2 CFR 200.414 8% statutory F&A cap screen & Empirical Bayes shrinkage:** Screens `5,366` NIH training/career awards (`T32`/`F30–F33`/`K01–K99`) against a conservative `8.05%` indirect/direct upper bound (noting statutory 8% applies to `MTDC <= direct costs` and surfacing `15` K-series carryover-offset exceptions with `0` `T32`/`F` exceptions) and applies hierarchical normal-normal Empirical Bayes shrinkage across named AMC departments (`>= 3` R01 project-years, excluding `'NONE'`/`'UNSPECIFIED'`).
6. **2 CFR 200 Subpart F Monetary Unit Sampling (MUS) & `$0.00`-tie-out Excel Audit Workpaper:** Deterministic seeded systematic MUS sample (`n=50`) plus a live-formula multi-tab audit workpaper (`artifacts/federal_grant_audit_workpaper.xlsx`) tying detail schedules to DuckDB control totals with `$0.00` variance.

## Reproduce Locally

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# 1. Verify pinned raw files (or run `hydrate --write-manifest` to refresh from NIH/USASpending APIs)
PYTHONPATH=src .venv/bin/python -m federal_grant_audit.hydrate verify

# 2. Rebuild DuckDB warehouse, run 9/9 SQL tie-out checks, and export JSON/CSV/Markdown/Excel artifacts
PYTHONPATH=src .venv/bin/python -m federal_grant_audit.pipeline

# 3. Run unit & integration test suite
PYTHONPATH=src .venv/bin/pytest -v
```
