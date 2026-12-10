"""Canonical institutional cohort and official U.S. federal API source specifications."""
from __future__ import annotations

from dataclasses import dataclass

NIH_REPORTER_ENDPOINT = "https://api.reporter.nih.gov/v2/projects/search"
USASPENDING_ENDPOINT = "https://api.usaspending.gov/api/v2/search/spending_by_award/"
USASPENDING_COUNT_ENDPOINT = "https://api.usaspending.gov/api/v2/search/spending_by_award_count/"
USER_AGENT = "FederalHealthGrantAuditWarehouse/0.3 (robertlane@fastmail.com)"

FISCAL_YEARS: tuple[int, ...] = (2022, 2023, 2024, 2025)
USASPENDING_WINDOW_START = "2021-10-01"
USASPENDING_WINDOW_END = "2025-09-30"
USASPENDING_FY_WINDOWS: tuple[tuple[str, str], ...] = (
    ("2021-10-01", "2022-09-30"),
    ("2022-10-01", "2023-09-30"),
    ("2023-10-01", "2024-09-30"),
    ("2024-10-01", "2025-09-30"),
)

# USASpending comparison scope: HHS / NIH federal assistance grants and cooperative agreements only.
USASPENDING_EXPECTED_AGENCY = "Department of Health and Human Services"
USASPENDING_EXPECTED_SUB_AGENCY = "National Institutes of Health"
LEGACY_ASSISTANCE_AWARD_TYPE_CODES: tuple[str, ...] = ("02", "03", "04", "05")
DAIMS_ASSISTANCE_AWARD_TYPE_CODES: tuple[str, ...] = ("F001", "F002")
ASSISTANCE_AWARD_TYPE_CODES: tuple[str, ...] = (
    *LEGACY_ASSISTANCE_AWARD_TYPE_CODES,
    *DAIMS_ASSISTANCE_AWARD_TYPE_CODES,
)

# Returned USASpending "Award Type" strings corresponding to legacy (02-05) vs. DAIMS (F001/F002) assistance awards.
USASPENDING_LEGACY_AWARD_TYPES: frozenset[str] = frozenset(
    {
        "PROJECT GRANT (B)",
        "COOPERATIVE AGREEMENT (B)",
        "BLOCK GRANT (A)",
        "FORMULA GRANT (A)",
    }
)
USASPENDING_DAIMS_AWARD_TYPES: frozenset[str] = frozenset(
    {
        "GRANT",
        "COOPERATIVE AGREEMENT",
    }
)
USASPENDING_ALLOWED_AWARD_TYPES: frozenset[str] = (
    USASPENDING_LEGACY_AWARD_TYPES | USASPENDING_DAIMS_AWARD_TYPES
)

# Versioned, source-backed NIH activity-code catalog aligned to USASpending extramural grants & cooperative agreements (02-05, F001/F002).
# Source: https://grants.nih.gov/funding/activity-codes (258 individual activity-code detail pages verified directly
# against both each page's "Funding Instrument" field and its body text for intramural-only restrictions on HTTP Date
# Thu, 10 Dec 2026 01:00:18 GMT): 226 source entries are labeled Grant (137) or Cooperative Agreements (89); 1 entry
# (SI2) carries an explicit intramural-only restriction ("No extramural award can be issued using this activity code")
# and is excluded, leaving 225 eligible extramural assistance codes (136 Grant + 89 Cooperative Agreements).
# Across the pinned FY22-25 snapshot, raw NIH rows span 92 distinct activity codes and the comparable NIH cohort
# spans 85 distinct activity codes (all 85/85 in the 225-code eligible catalog; the other 7 raw codes are excluded
# N01/N02/OT2 instruments, Duluth-quarantined R15, and CDC-only R49/T42/U48).
NIH_ACTIVITY_CODE_CATALOG_SOURCE = "https://grants.nih.gov/funding/activity-codes"
NIH_ACTIVITY_CODE_CATALOG_VERSION = "2026-12-10"
NIH_ACTIVITY_CODE_CATALOG_HTTP_DATE = "Thu, 10 Dec 2026 01:00:18 GMT"
NIH_CATALOG_SOURCE_GRANT_COOP_COUNT = 226
NIH_INTRAMURAL_ONLY_GRANT_OVERRIDES: frozenset[str] = frozenset({"SI2"})
NIH_ACTIVITY_CODE_CATALOG_COVERAGE_NOTE = (
    "Verified directly against all 258 code detail pages at https://grants.nih.gov/funding/activity-codes "
    "(HTTP Date Thu, 10 Dec 2026 01:00:18 GMT): 226 source entries are labeled Grant (137) or Cooperative Agreements "
    "(89), from which 1 explicit intramural-only override (SI2: 'No extramural award can be issued using this activity "
    "code') is excluded, leaving 225 eligible extramural assistance codes (136 Grant codes including R16 + 89 "
    "Cooperative Agreements codes; FM1, K22, and TU2 were checked and retain extramural institutional grant eligibility). "
    "In the pinned FY22-25 snapshot, all 85 distinct activity codes in the comparable NIH cohort (out of 92 distinct "
    "activity codes across all raw NIH rows) fall within the 225-code catalog. SI2, FI2, 6 Loan Repayment Contract "
    "codes (L30-L70), OT2/X01/X02 Other codes, and supplemental R&D contract (N01/N02/N43/N44), OT (OT1/OT3), and "
    "intramural/IAA (Z*/Y*) codes are excluded; 22 unspecified/non-HHS catalog codes and genuinely unknown codes "
    "(e.g., RZZ) are routed to explicit review."
)

# All 136 extramural-eligible codes whose official NIH detail page lists Funding Instrument = "Grant"
# (137 Grant-labeled source entries minus 1 explicit intramural-only override: SI2).
NIH_GRANT_ACTIVITY_CODES: frozenset[str] = frozenset(
    {
        "C06",
        "D43",
        "D71",
        "DP1",
        "DP2",
        "DP3",
        "DP4",
        "DP5",
        "DP7",
        "E11",
        "F05",
        "F30",
        "F31",
        "F32",
        "F33",
        "F37",
        "F38",
        "F99",
        "FM1",
        "G07",
        "G08",
        "G11",
        "G12",
        "G13",
        "G20",
        "G94",
        "K00",
        "K01",
        "K02",
        "K05",
        "K06",
        "K07",
        "K08",
        "K12",
        "K14",
        "K18",
        "K21",
        "K22",
        "K23",
        "K24",
        "K25",
        "K26",
        "K30",
        "K32",
        "K38",
        "K43",
        "K76",
        "K99",
        "KD1",
        "KL1",
        "KL2",
        "KM1",
        "M01",
        "P01",
        "P20",
        "P2C",
        "P30",
        "P40",
        "P41",
        "P42",
        "P50",
        "P51",
        "P60",
        "PF5",
        "PL1",
        "PM1",
        "PN1",
        "PN2",
        "R00",
        "R01",
        "R03",
        "R13",
        "R15",
        "R16",
        "R18",
        "R21",
        "R24",
        "R25",
        "R28",
        "R2F",
        "R30",
        "R33",
        "R34",
        "R35",
        "R36",
        "R37",
        "R38",
        "R41",
        "R42",
        "R43",
        "R44",
        "R49",
        "R50",
        "R55",
        "R56",
        "R61",
        "R90",
        "RC1",
        "RC2",
        "RC3",
        "RC4",
        "RF1",
        "RF2",
        "RL1",
        "RL2",
        "RL5",
        "RL9",
        "RM1",
        "RP1",
        "RS1",
        "S06",
        "S07",
        "S10",
        "S11",
        "S15",
        "S21",
        "S22",
        "SB0",
        "SB1",
        "SC1",
        "SC2",
        "SC3",
        "T01",
        "T02",
        "T09",
        "T14",
        "T15",
        "T32",
        "T34",
        "T35",
        "T37",
        "T42",
        "T90",
        "TL1",
        "TL4",
        "TU2",
    }
)

# All 89 codes whose official NIH detail page lists Funding Instrument = "Cooperative Agreements".
NIH_COOP_AGREEMENT_ACTIVITY_CODES: frozenset[str] = frozenset(
    {
        "U01",
        "U09",
        "U10",
        "U11",
        "U13",
        "U17",
        "U18",
        "U19",
        "U1A",
        "U1Q",
        "U23",
        "U24",
        "U27",
        "U2C",
        "U2F",
        "U2G",
        "U2R",
        "U30",
        "U32",
        "U34",
        "U36",
        "U38",
        "U3R",
        "U41",
        "U42",
        "U43",
        "U44",
        "U45",
        "U47",
        "U48",
        "U49",
        "U50",
        "U51",
        "U52",
        "U53",
        "U54",
        "U55",
        "U56",
        "U57",
        "U58",
        "U59",
        "U60",
        "U61",
        "U62",
        "U65",
        "U66",
        "U75",
        "U79",
        "U81",
        "U82",
        "U83",
        "U84",
        "U86",
        "U87",
        "U90",
        "UA1",
        "UA5",
        "UB1",
        "UC1",
        "UC2",
        "UC3",
        "UC4",
        "UC6",
        "UC7",
        "UD1",
        "UE1",
        "UE2",
        "UE5",
        "UF1",
        "UF2",
        "UF5",
        "UG1",
        "UG3",
        "UG4",
        "UH1",
        "UH2",
        "UH3",
        "UH4",
        "UL1",
        "UL2",
        "UM1",
        "UM2",
        "UP1",
        "UP5",
        "UR8",
        "US3",
        "US4",
        "UT1",
        "UT2",
    }
)

# Combined 225 extramural-eligible NIH Grant (136) and Cooperative Agreement (89) assistance codes
# (226 Grant/Cooperative Agreements source entries minus SI2 intramural-only override).
NIH_ELIGIBLE_GRANT_COOP_ACTIVITY_CODES: frozenset[str] = (
    NIH_GRANT_ACTIVITY_CODES | NIH_COOP_AGREEMENT_ACTIVITY_CODES
)

# Documented NIH R&D procurement contract activity codes (outside assistance grants/coops).
NIH_CONTRACT_ACTIVITY_CODES: frozenset[str] = frozenset({"N01", "N02", "N43", "N44"})

# Documented NIH Other Transaction (OT) authority activity codes (outside assistance grants/coops).
NIH_OTHER_TRANSACTION_ACTIVITY_CODES: frozenset[str] = frozenset({"OT1", "OT2", "OT3"})

# Documented NIH non-assistance & intramural-only mechanisms (intramural-only Grant override SI2,
# Intramural FI2/Z*, Loan Repayment Contracts L30-L70, Resource Access / Preapplication X01/X02,
# and Interagency Agreements Y*).
NIH_NON_ASSISTANCE_OTHER_ACTIVITY_CODES: frozenset[str] = (
    NIH_INTRAMURAL_ONLY_GRANT_OVERRIDES
    | frozenset(
        {
            "FI2",
            "L30",
            "L32",
            "L40",
            "L50",
            "L60",
            "L70",
            "X01",
            "X02",
            "Y01",
            "Y02",
            "Y1",
            "Z01",
            "Z99",
            "ZIA",
            "ZIB",
            "ZIC",
            "ZID",
            "ZIE",
            "ZIF",
            "ZIG",
            "ZIH",
        }
    )
)

# Documented NIH Institute/Center (IC) codes in NIH RePORTER API v2 (27 NIH ICs + Office of the Director
# + NIH Clinical Center / CIT / CSR / legacy NCRR/NIGMS codes). Used alongside agency_ic_admin and
# agency_ic_fundings to align RePORTER rows with USASpending's NIH awarding-subagency filter.
NIH_IC_CODES: frozenset[str] = frozenset(
    {
        "AA",  # NIAAA
        "AG",  # NIA
        "AI",  # NIAID
        "AR",  # NIAMS
        "AT",  # NCCIH
        "CA",  # NCI
        "CL",  # NIH Clinical Center (CC)
        "CT",  # CIT
        "DA",  # NIDA
        "DC",  # NIDCD
        "DE",  # NIDCR
        "DK",  # NIDDK
        "EB",  # NIBIB
        "ES",  # NIEHS
        "EY",  # NEI
        "GM",  # NIGMS
        "HD",  # NICHD
        "HG",  # NHGRI
        "HL",  # NHLBI
        "LM",  # NLM
        "MD",  # NIMHD
        "MH",  # NIMH
        "NR",  # NINR
        "NS",  # NINDS
        "OD",  # NIH Office of the Director
        "RG",  # CSR
        "RR",  # NCRR (legacy NIH)
        "TR",  # NCATS
        "TW",  # FIC
    }
)

# Documented non-NIH HHS / federal partner operating-division & center IC codes appearing in NIH RePORTER.
# Maps each 2-letter RePORTER IC code to its parent operating agency (distinct from NIH).
NON_NIH_REPORTER_IC_TO_AGENCY: dict[str, str] = {
    "HS": "AHRQ",    # Agency for Healthcare Research and Quality
    "FD": "FDA",     # Food and Drug Administration
    "RL": "FDA",     # FDA Bureau of Radiological Health / CDRH (observed in agency_ic_fundings)
    "CE": "CDC",     # CDC National Center for Injury Prevention and Control (NCIPC)
    "CK": "CDC",     # CDC National Center for Emerging and Zoonotic Infectious Diseases (NCEZID)
    "DD": "CDC",     # CDC National Center on Birth Defects and Developmental Disabilities (NCBDDD)
    "DP": "CDC",     # CDC National Center for Chronic Disease Prevention and Health Promotion (NCCDPHP)
    "IP": "CDC",     # CDC National Center for Immunization and Respiratory Diseases (NCIRD)
    "OH": "CDC",     # CDC National Institute for Occupational Safety and Health (NIOSH)
    "PS": "CDC",     # CDC National Center for HIV, Viral Hepatitis, STD, and TB Prevention (NCHHSTP)
    "TS": "ATSDR",   # Agency for Toxic Substances and Disease Registry
    "HR": "HRSA",    # Health Resources and Services Administration
    "AC": "ACF",     # Administration for Children and Families
    "AD": "ACL",     # Administration for Community Living
    "SM": "SAMHSA",  # Substance Abuse and Mental Health Services Administration
    "SH": "OASH",    # Office of the Assistant Secretary for Health
    "BX": "VA",      # VA Biomedical Laboratory R&D
    "CX": "VA",      # VA Clinical Science R&D
    "HX": "VA",      # VA Health Services R&D
    "RX": "VA",      # VA Rehabilitation R&D
    "VA": "VA",      # Department of Veterans Affairs
}

# Material USASpending fields that must agree when the same award recurs across fiscal-year search windows.
USASPENDING_MATERIAL_FIELDS: tuple[str, ...] = (
    "Award ID",
    "generated_internal_id",
    "Recipient Name",
    "Recipient UEI",
    "Award Type",
    "Start Date",
    "End Date",
    "Award Amount",
    "Total Outlays",
    "Awarding Agency",
    "Awarding Sub Agency",
    "Assistance Listing",
)

NIH_PAGE_LIMIT = 500
USASPENDING_PAGE_LIMIT = 100


@dataclass(frozen=True)
class InstitutionSpec:
    slug: str
    display_name: str
    nih_org_name: str
    uei: str
    state: str
    peer_group: str


INSTITUTIONS: tuple[InstitutionSpec, ...] = (
    InstitutionSpec(
        slug="umich",
        display_name="University of Michigan (Ann Arbor)",
        nih_org_name="UNIVERSITY OF MICHIGAN AT ANN ARBOR",
        uei="GNJ7BBP73WE9",
        state="MI",
        peer_group="Public AMC (Midwest)",
    ),
    InstitutionSpec(
        slug="umn",
        display_name="University of Minnesota",
        nih_org_name="UNIVERSITY OF MINNESOTA",
        uei="KABJZBBJ4B54",
        state="MN",
        peer_group="Public AMC (Midwest)",
    ),
    InstitutionSpec(
        slug="utsw",
        display_name="UT Southwestern Medical Center",
        nih_org_name="UT SOUTHWESTERN MEDICAL CENTER",
        uei="YZJ6DKPM4W63",
        state="TX",
        peer_group="Public AMC (Texas)",
    ),
    InstitutionSpec(
        slug="mdanderson",
        display_name="UT MD Anderson Cancer Center",
        nih_org_name="UNIVERSITY OF TX MD ANDERSON CAN CTR",
        uei="S3GMKS8ELA16",
        state="TX",
        peer_group="Public AMC (Texas)",
    ),
    InstitutionSpec(
        slug="jhu",
        display_name="Johns Hopkins University",
        nih_org_name="JOHNS HOPKINS UNIVERSITY",
        uei="FTMTDMBR29C7",
        state="MD",
        peer_group="Private AMC Peer",
    ),
    InstitutionSpec(
        slug="ucsf",
        display_name="UC San Francisco (UCSF)",
        nih_org_name="UNIVERSITY OF CALIFORNIA, SAN FRANCISCO",
        uei="KMH5K9V7S518",
        state="CA",
        peer_group="Public AMC (West)",
    ),
)

INSTITUTIONS_BY_SLUG: dict[str, InstitutionSpec] = {inst.slug: inst for inst in INSTITUTIONS}

NIH_INCLUDE_FIELDS: tuple[str, ...] = (
    "ApplId",
    "ProjectNum",
    "CoreProjectNum",
    "ActivityCode",
    "FiscalYear",
    "AwardAmount",
    "DirectCostAmt",
    "IndirectCostAmt",
    "ProjectStartDate",
    "ProjectEndDate",
    "BudgetStart",
    "BudgetEnd",
    "AwardNoticeDate",
    "IsActive",
    "ProjectTitle",
    "Organization",
    "AgencyIcAdmin",
    "AgencyIcFundings",
    "SubprojectId",
)

USASPENDING_FIELDS: tuple[str, ...] = (
    "Award ID",
    "Recipient Name",
    "Recipient UEI",
    "Award Type",
    "Start Date",
    "End Date",
    "Award Amount",
    "Total Outlays",
    "Awarding Agency",
    "Awarding Sub Agency",
    "Assistance Listing",
    "Description",
    "generated_internal_id",
)
