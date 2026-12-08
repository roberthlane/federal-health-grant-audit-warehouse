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

# NIH instrument classification rules aligned to USASpending grants & cooperative agreements (02-05, F001/F002):
# - Documented grant & cooperative-agreement assistance series prefixes (C, D, F, G, K, P, R, S, T, U)
#   with standard 3-character NIH activity-code shape (e.g., R01, U01, K23, T32, F31, DP2, P30, C06, G08, S10).
# - N-series activity codes (N01, N02, N43, N44, etc.) are NIH R&D contracts.
# - OT-series activity codes (OT1, OT2, OT3, etc.) are NIH Other Transaction agreements.
# - Blank, missing, intramural (Z*), loan-repayment (L*), or unrecognized codes are excluded from comparable grants.
NIH_NON_GRANT_COMPARISON_ACTIVITY_CODES: tuple[str, ...] = ("N01", "N02", "OT2")
NIH_GRANT_COOP_SERIES_PREFIXES: frozenset[str] = frozenset(
    {"C", "D", "F", "G", "K", "P", "R", "S", "T", "U"}
)
NIH_CONTRACT_SERIES_PREFIXES: tuple[str, ...] = ("N",)
NIH_OT_SERIES_PREFIXES: tuple[str, ...] = ("OT",)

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
