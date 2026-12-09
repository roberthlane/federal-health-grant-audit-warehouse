# Federal Health-Research Grant Reconciliation & 2 CFR 200 Audit Triage Warehouse

A reproducible, 100% real-public-data DuckDB + SQL + Python analytics and compliance-screening warehouse pairing **U.S. Treasury USASpending.gov cumulative HHS/NIH federal assistance obligations and outlays** (grants and cooperative agreements) against **NIH RePORTER FY 2022–2025 direct and indirect (F&A) project-year awards** across **six major U.S. academic medical centers**:

- **University of Michigan (Ann Arbor)** (`GNJ7BBP73WE9`, MI)
- **University of Minnesota** (`KABJZBBJ4B54`, MN)
- **UT Southwestern Medical Center** (`YZJ6DKPM4W63`, TX)
- **UT MD Anderson Cancer Center** (`S3GMKS8ELA16`, TX)
- **Johns Hopkins University** (`FTMTDMBR29C7`, MD)
- **UC San Francisco (UCSF)** (`KMH5K9V7S518`, CA)

All 12 raw extracts are official U.S. government public-domain records (`17 U.S.C. § 105`), SHA-256-pinned in [`data/source_manifest.json`](data/source_manifest.json) with retrieval UTC and observed HTTP `Date` headers recorded separately in [`data/PROVENANCE.md`](data/PROVENANCE.md) — zero synthetic records and zero API keys. Agency record first-publication dates remain unset (`null`) where the APIs do not supply them.

**Each source ties to the warehouse at `$0.00` variance. Cross-source differences are screened for review.**

## Key Data Engineering & Audit Controls Implemented

1. **Serialized single-switch atomic snapshot activation & FD-pinned reader isolation (`hydrate.py`):**
   - Complete candidate generations (`raw/`, `source_manifest.json`, `PROVENANCE.md`) are staged and verified inside `data/snapshots/` (or a pair-scoped custom store for explicit `--raw-dir` / `--manifest` pairs), then serialized across threads and processes (`threading.Lock` + `fcntl.flock`) across active-pin validation, **one atomic POSIX symlink switch** (`os.replace` on `current`), and mirror updates.
   - Committed generations and retired legacy `raw/` directories are **never pruned during refresh** (explicit offline pruning lives in `prune_inactive_snapshots`), so overlapping readers pinned to earlier generations—including during a first legacy-to-canonical migration—complete over their full lifetime and concurrent writers cannot delete each other's candidates.
   - Both `hydrate verify` and `build_warehouse` / `pipeline` resolve the active snapshot **once per invocation** and pin both the manifest bytes and raw directory file descriptor (`open_pinned_snapshot`), verifying and ingesting every extract through that exact directory inode with streaming SHA-256 verification. Explicit non-canonical `--raw-dir` / `--manifest` pairs publish through one pair-scoped atomic commit point (crash-safe on both sides of the switch) while honoring explicit caller paths and failing closed on missing alternate manifests.
   - Default `hydrate` (without `--write-manifest`) re-checks the active pin under the writer lock so a stale refresh can never undo a concurrent re-pin, returns as a safe no-op when the verified snapshot is already installed, and restores missing raw files only when they match the active pin.
   - Strict input validation rejects non-finite or overflowed monetary values (`1e999`, `NaN`, `Infinity`) in JSON and in-memory rows, fractional NIH `appl_id` or `fiscal_year` values before coercion (`123.9`, `2022.9`), off-year or duplicate NIH rows, cross-extract USASpending `generated_internal_id` or NIH `appl_id` collisions, out-of-scope USASpending rows, conflicting material fields on USASpending awards recurring across fiscal-year search windows (while preserving identical FY-window repeats), and false DAIMS metadata even when raw bytes are unchanged.
2. **Row-level UEI quarantine, raw-to-staged conservation & project-year instrument + agency scope alignment (`warehouse.py`):**
   - Validates every RePORTER row's `organization.primary_uei` and `organization.org_name` (and every USASpending row's `Recipient UEI`, `Awarding Agency`, `Awarding Sub Agency`, `Award Type`, and non-empty `Award ID`). Three University of Minnesota Duluth rows (`LPCTM8BS8NF3`, `R15AA030673` & `R15GM128143`, `$940,246.00`) are retained in `raw_nih_projects` and quarantined in `quarantine_out_of_cohort_nih`. Dedicated SQL controls conserve both RePORTER and USASpending raw rows and dollars through staging, quarantine, and explicit conflict/unkeyed tables (`nih_unkeyed_parent_rows`, `usaspending_conflicting_or_unkeyed_rows`), failing the pipeline before export on any discrepancy (`13/13` automated SQL controls).
   - Defines comparable RePORTER scope at **project-year grain**, enforcing a **versioned, source-backed NIH activity-code catalog** ([grants.nih.gov/funding/activity-codes](https://grants.nih.gov/funding/activity-codes)) covering all documented extramural grant and cooperative-agreement codes (excluding documented R&D contracts `N01`/`N02`/`N43`/`N44`, Other Transactions `OT1`–`OT3`, documented non-assistance mechanisms, blank codes, and routing unrecognized codes such as `RZZ` to explicit review while generating report/workpaper exclusion labels from the codes actually observed), and keeping `agency_ic_admin` and `agency_ic_fundings` distinct (treating any uncoded funding entry as incomplete/unknown agency evidence for review).
   - Discloses two non-overlapping out-of-comparison-scope blocks without double counting (`$0.00` conservation against `$13,260,294,309.00` full in-cohort RePORTER parent obligations across `9,959` keys):
     - **Instrument exclusions:** `48` NIH non-grant keys (`41` `N01`/`N02` R&D contracts = `$147,124,144.00`; `7` `OT2` Other Transactions = `$16,854,968.00`; total **`$163,979,112.00`**).
     - **Non-NIH agency exclusions:** `200` non-NIH RePORTER keys (`499` parent project-years totaling **`$288,286,663.00`** across `CDC` `$138.2M`, `AHRQ` `$89.4M`, `FDA` `$56.8M` including `U01FD005978` at `$13,211,715.00`, and `ATSDR` `$3.8M`; plus `0` mixed/unknown agency keys in this snapshot).
   - That aligns comparable NIH grant/cooperative-agreement parent awards at **`$12,808,028,534.00`** (`9,711` NIH keys: `9,388` matched + `323` RePORTER-only) paired against an independent USASpending tie-out of **`$31,644,284,062.02`** (`12,636` keys) across **`12,959` comparable `(UEI, FAIN)` keys** (`$18,836,255,528.02` reporting-window difference).
3. **USASpending legacy (`02`–`05`) + DAIMS (`F001`/`F002`) evidence:** Preserves `"Award Type"` on every pinned USASpending row and verifies exact per-institution parity between observed row counts and the dated `/api/v2/search/spending_by_award_count/` ledger (`6,051` legacy `02`–`05` + `6,585` DAIMS `F001`/`F002` = `12,636` combined).
4. **Evidence-based cross-system screening (`warehouse.py`):** Distinguishes exact/close matches across all matched cohorts (`1,558` FY22+ and `45` pre-FY22), *possible* pre-FY 2022 timing explanations, *possible* post-FY 2025 timing explanations (both requiring dated funding actions to confirm), unknown-start-date review items, and matched variances for review.
5. **Treasury DATA Act exclusions, cutoff labels & 25-point triage (`warehouse.py`, `analytics.py`):** Separately excludes pre-FY 2022 legacy awards (`7,643`) and unknown-start-date awards (`18`), isolates missing end dates (`4` zero-obligation/zero-outlay rows) from cutoff tests, states both past-end liquidation thresholds (`>= $50,000` unliquidated AND `< 85%` outlayed before the `2026-06-30` conservative triage cutoff), preserves `NULL` outlays distinct from `$0`, distinguishes zero-obligation (`$0.00`) awards from confirmed de-obligations, and publishes all triage score bands (`568` at `>= 25` pts, `2,340` at `1–24` pts, `2,049` at `0` pts).
6. **NIH-aligned F&A exploratory review screen & Empirical Bayes (`analytics.py`):** Aligns both analyses strictly to verified NIH-administered & NIH-funded (`NIH_ADMIN_AND_FUNDED`) parent project-years (excluding `50` AHRQ rows from the F&A screen and `98` AHRQ/FDA project-years from R01 Empirical Bayes). Publishes the 18-code mechanism allowlist (`T32/T34/T35/T90/TL1`: `903` rows; `K01/K08/K12/K22/K23/K24/K25/K99/KL2`: `2,674` rows; `F30–F33`: `1,739` rows, all `$0` indirect), distinguishes NIH's 8% MTDC policy for institutional training & career awards from individual fellowships, identifies `8.05%` of reported direct costs as this project's exploratory review threshold (`15/5,316`, all K-series, Notice-of-Award review), and pairs the primary NIH R01 project-year Empirical Bayes fit (`11,017` modeled / `11,028` screened across `174` groups) with an institution–department–FAIN sensitivity fit (`4,173` observations representing `4,097` distinct institution–FAIN keys across `159` groups, Spearman `ρ = 0.9608`).
7. **Systematic MUS & 7-tab detail-linked Excel workpaper (`analytics.py`):** Seeded systematic Monetary Unit Sampling (`target=50` monetary points, `seed=20261206` → `50` distinct awards covering `$263,801,052.00`), plus a 7-tab Excel audit workpaper (`artifacts/federal_grant_audit_workpaper.xlsx`) where all **11 executive controls + 1 reporting-window memo** link via live cross-sheet formulas to detail tabs at exact `$0.00` / `0` variance.

## Exact Replay vs. Live Refresh from a Clean Clone

- **Tracked vs. gitignored inputs:** `data/source_manifest.json` and `data/PROVENANCE.md` (containing SHA-256 digests, byte sizes, row counts, retrieval UTC timestamps, observed HTTP `Date` headers, and unset `null` agency publication dates) are tracked in git, whereas raw extracts (`data/raw`) and snapshot generations (`data/snapshots/`) are gitignored.
- **Exact historical replay:** Reproducing the exact pinned snapshot (`audit_summary.json`, `AUDIT_REPORT.md`, and `grant_reconciliation_mart.csv` byte for byte, and all 7 sheets/values/formulas/formatting of `federal_grant_audit_workpaper.xlsx` except ZIP/workbook write timestamps) requires placing the retained, checksum-matched `data/raw/*.jsonl` snapshot matching `data/source_manifest.json` and running `hydrate verify` followed by `pipeline`.
- **Live refresh (`hydrate --write-manifest`):** Running `hydrate --write-manifest` creates a **new dated snapshot generation** under `data/snapshots/` and activates it atomically via `data/snapshots/current` (retaining the previous verified generation and refreshing the git-tracked `data/source_manifest.json` and `data/PROVENANCE.md` mirrors post-activation). Default `hydrate` without `--write-manifest` checks live extracts against the active pin and fails without touching the active snapshot if live APIs have changed.

## Reproduce Locally

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# 1. Verify retained pinned raw files (or run `hydrate --write-manifest` to create a new dated snapshot)
PYTHONPATH=src .venv/bin/python -m federal_grant_audit.hydrate verify

# 2. Rebuild DuckDB warehouse, run 13/13 SQL controls, and export JSON/CSV/Markdown/Excel artifacts
PYTHONPATH=src .venv/bin/python -m federal_grant_audit.pipeline

# 3. Run unit, concurrency/crash-safety, scope, and integration test suite
PYTHONPATH=src .venv/bin/pytest -v
```
