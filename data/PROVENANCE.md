# Source Provenance Ledger

All 12 raw data extracts are official U.S. federal public-domain datasets (`17 U.S.C. § 105`) retrieved directly from NIH RePORTER API v2 and USASpending.gov API v2 without API keys or synthetic records.

Timestamps below explicitly distinguish **UTC retrieval timestamp** and **observed HTTP `Date` header** (`missing` if omitted by the server). Agency first-publication dates for individual grant records are left unset (`null` in `source_manifest.json`) because neither API supplies an authoritative record-level first-publication timestamp.

| Source ID | System | Institution | UEI | Rows | Bytes | SHA-256 (first 16) | Retrieved UTC | Observed HTTP Date |
|---|---|---|---|---:|---:|---|---|---|
| `nih_reporter_umich` | NIH RePORTER API v2 | umich | `GNJ7BBP73WE9` | 6,438 | 9,193,827 | `aaa1a4a5afb24d50` | `2026-12-07T22:19:58Z` | `Mon, 07 Dec 2026 22:19:58 GMT` |
| `usaspending_umich` | USASpending.gov API v2 | umich | `GNJ7BBP73WE9` | 2,822 | 5,961,088 | `aea60abe051dbf11` | `2026-12-07T22:23:38Z` | `Mon, 07 Dec 2026 22:23:38 GMT` |
| `nih_reporter_umn` | NIH RePORTER API v2 | umn | `KABJZBBJ4B54` | 3,641 | 5,154,292 | `c7eb5f771a97700e` | `2026-12-07T22:23:47Z` | `Mon, 07 Dec 2026 22:23:46 GMT` |
| `usaspending_umn` | USASpending.gov API v2 | umn | `KABJZBBJ4B54` | 1,610 | 3,308,920 | `e8aaaea312a2a50e` | `2026-12-07T22:25:45Z` | `Mon, 07 Dec 2026 22:25:45 GMT` |
| `nih_reporter_utsw` | NIH RePORTER API v2 | utsw | `YZJ6DKPM4W63` | 2,787 | 3,927,351 | `b5c164d0a02129b5` | `2026-12-07T22:25:51Z` | `Mon, 07 Dec 2026 22:25:51 GMT` |
| `usaspending_utsw` | USASpending.gov API v2 | utsw | `YZJ6DKPM4W63` | 1,240 | 2,560,087 | `68fbaa320d5de571` | `2026-12-07T22:27:36Z` | `Mon, 07 Dec 2026 22:27:36 GMT` |
| `nih_reporter_mdanderson` | NIH RePORTER API v2 | mdanderson | `S3GMKS8ELA16` | 1,988 | 2,768,163 | `151254b4841c7e98` | `2026-12-07T22:27:39Z` | `Mon, 07 Dec 2026 22:27:39 GMT` |
| `usaspending_mdanderson` | USASpending.gov API v2 | mdanderson | `S3GMKS8ELA16` | 780 | 1,622,877 | `68e2b86edaca8815` | `2026-12-07T22:28:35Z` | `Mon, 07 Dec 2026 22:28:35 GMT` |
| `nih_reporter_jhu` | NIH RePORTER API v2 | jhu | `FTMTDMBR29C7` | 7,105 | 10,099,000 | `d21fc6aa0532c48e` | `2026-12-07T22:28:48Z` | `Mon, 07 Dec 2026 22:28:48 GMT` |
| `usaspending_jhu` | USASpending.gov API v2 | jhu | `FTMTDMBR29C7` | 3,178 | 6,584,893 | `5fb928f383da891e` | `2026-12-07T22:37:07Z` | `Mon, 07 Dec 2026 22:37:07 GMT` |
| `nih_reporter_ucsf` | NIH RePORTER API v2 | ucsf | `KMH5K9V7S518` | 7,030 | 10,106,997 | `21a543e5008117b0` | `2026-12-07T22:37:25Z` | `Mon, 07 Dec 2026 22:37:25 GMT` |
| `usaspending_ucsf` | USASpending.gov API v2 | ucsf | `KMH5K9V7S518` | 3,006 | 6,337,704 | `15cc54b496428e86` | `2026-12-07T22:44:01Z` | `Mon, 07 Dec 2026 22:44:01 GMT` |

## USASpending.gov Legacy (`02`–`05`) vs. DAIMS (`F001`/`F002`) Award Count Evidence

- **Endpoint:** `https://api.usaspending.gov/api/v2/search/spending_by_award_count/`
- **Action window:** `2021-10-01` to `2025-09-30`
- **Retrieved UTC:** `2026-12-07T22:19:47Z` · **Observed HTTP Date:** `Mon, 07 Dec 2026 22:19:47 GMT` · **Agency publication date:** unset (`null`)

| Institution | UEI | Legacy `02`–`05` | DAIMS `F001`/`F002` | Combined (`02`–`05`, `F001`/`F002`) | DAIMS Share |
|---|---|---:|---:|---:|---:|
| University of Michigan (Ann Arbor) | `GNJ7BBP73WE9` | 1,339 | 1,483 | 2,822 | 52.55% |
| University of Minnesota | `KABJZBBJ4B54` | 770 | 840 | 1,610 | 52.17% |
| UT Southwestern Medical Center | `YZJ6DKPM4W63` | 583 | 657 | 1,240 | 52.98% |
| UT MD Anderson Cancer Center | `S3GMKS8ELA16` | 359 | 421 | 780 | 53.97% |
| Johns Hopkins University | `FTMTDMBR29C7` | 1,543 | 1,635 | 3,178 | 51.45% |
| UC San Francisco (UCSF) | `KMH5K9V7S518` | 1,457 | 1,549 | 3,006 | 51.53% |
| **TOTAL (6 AMCs)** | — | **6,051** | **6,585** | **12,636** | **52.11%** |
