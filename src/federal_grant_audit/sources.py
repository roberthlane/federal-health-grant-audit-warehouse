"""Canonical institutional cohort and official U.S. federal API source specifications."""
from __future__ import annotations

from dataclasses import dataclass

NIH_REPORTER_ENDPOINT = "https://api.reporter.nih.gov/v2/projects/search"
USASPENDING_ENDPOINT = "https://api.usaspending.gov/api/v2/search/spending_by_award/"
USER_AGENT = "FederalHealthGrantAuditWarehouse/0.1 (robertlane@fastmail.com)"

FISCAL_YEARS: tuple[int, ...] = (2022, 2023, 2024, 2025)
USASPENDING_WINDOW_START = "2021-10-01"
USASPENDING_WINDOW_END = "2025-09-30"
# Include both legacy FABS grant codes (02-05) and 2026 DAIMS grant/cooperative-agreement codes (F001, F002);
# querying 02-05 alone silently drops >50% of active FY 2022-2025 NIH grants on USASpending.gov.
ASSISTANCE_AWARD_TYPE_CODES: tuple[str, ...] = ("02", "03", "04", "05", "F001", "F002")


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
