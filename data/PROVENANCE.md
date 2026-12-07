# Source Provenance Ledger

All 12 raw data extracts are official U.S. federal public-domain datasets (`17 U.S.C. § 105`) retrieved directly from NIH RePORTER API v2 and USASpending.gov API v2 without API keys or synthetic records.

Timestamps below distinguish **UTC retrieval timestamp** and **observed HTTP `Date` header**; agency first-publication dates for individual grant records are not inferred where the API does not provide them.

| Source ID | System | Institution | UEI | Rows | Bytes | SHA-256 (first 16) | Retrieved UTC |
|---|---|---|---|---:|---:|---|---|
| `nih_reporter_umich` | NIH RePORTER API v2 | umich | `GNJ7BBP73WE9` | 6,438 | 9,193,827 | `aaa1a4a5afb24d50` | `2026-12-06T23:53:52Z` |
| `usaspending_umich` | USASpending.gov API v2 | umich | `GNJ7BBP73WE9` | 2,822 | 5,877,106 | `9d6087d6c7f152ad` | `2026-12-06T23:55:12Z` |
| `nih_reporter_umn` | NIH RePORTER API v2 | umn | `KABJZBBJ4B54` | 3,641 | 5,154,292 | `c7eb5f771a97700e` | `2026-12-06T23:55:17Z` |
| `usaspending_umn` | USASpending.gov API v2 | umn | `KABJZBBJ4B54` | 1,610 | 3,260,994 | `fb58cbdce9ad20e1` | `2026-12-06T23:56:02Z` |
| `nih_reporter_utsw` | NIH RePORTER API v2 | utsw | `YZJ6DKPM4W63` | 2,787 | 3,927,351 | `b5c164d0a02129b5` | `2026-12-06T23:56:06Z` |
| `usaspending_utsw` | USASpending.gov API v2 | utsw | `YZJ6DKPM4W63` | 1,240 | 2,523,731 | `d6c5c7700188137a` | `2026-12-06T23:56:39Z` |
| `nih_reporter_mdanderson` | NIH RePORTER API v2 | mdanderson | `S3GMKS8ELA16` | 1,988 | 2,768,163 | `151254b4841c7e98` | `2026-12-06T23:56:41Z` |
| `usaspending_mdanderson` | USASpending.gov API v2 | mdanderson | `S3GMKS8ELA16` | 780 | 1,599,717 | `b7bb629f86c11628` | `2026-12-06T23:56:59Z` |
| `nih_reporter_jhu` | NIH RePORTER API v2 | jhu | `FTMTDMBR29C7` | 7,105 | 10,099,000 | `d21fc6aa0532c48e` | `2026-12-06T23:57:16Z` |
| `usaspending_jhu` | USASpending.gov API v2 | jhu | `FTMTDMBR29C7` | 3,178 | 6,489,219 | `c671ec2e588f8614` | `2026-12-06T23:58:32Z` |
| `nih_reporter_ucsf` | NIH RePORTER API v2 | ucsf | `KMH5K9V7S518` | 7,030 | 10,106,997 | `21a543e5008117b0` | `2026-12-06T23:58:45Z` |
| `usaspending_ucsf` | USASpending.gov API v2 | ucsf | `KMH5K9V7S518` | 3,006 | 6,247,650 | `0409a0b1afa5a2da` | `2026-12-07T00:00:06Z` |
