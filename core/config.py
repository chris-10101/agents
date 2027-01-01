"""Settings and campaign files."""

import logging
import os
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "agents.sqlite"
DRY_RUN_DB_PATH = DATA_DIR / "dry-run.sqlite"
LEADS_CSV = DATA_DIR / "leads.csv"
CAMPAIGNS_DIR = ROOT / "campaigns"
SKILLS_DIR = ROOT / "skills"
NOT_CAMPAIGNS = ("business", "offers")  # the other files in a business's folder

MODEL = "claude-opus-5-6"
DAILY_SPEND_CAP_USD = 6.00

LeadSourceName = Literal["prospeo", "apollo", "csv"]
IntelName = Literal["hiring_system"]  # the checks are in sales/intel.py
Channel = Literal["email", "linkedin_invite", "linkedin_message", "phone"]
Mode = Literal["test", "live"]


class _Strict(BaseModel):
    # A typo in a YAML key should fail loudly, not be ignored.
    model_config = ConfigDict(extra="forbid")


class Business(_Strict):
    name: str
    website: str
    product: str
    facts: list[str]
    do_not_claim: list[str] = []
    sender_name: str
    signature: str
    opt_out_line: str
    exclude_companies: list[str] = []
    # Which mailbox sends: "gohire" reads GOHIRE_EMAIL_ADDRESS and GOHIRE_EMAIL_PASSWORD.
    mailbox: str
    daily_email_limit: int = Field(default=10, gt=0)  # live emails only


class Offer(_Strict):
    """Something the agent can offer a lead, from the business's offers.yaml."""

    what: str
    link: str = Field(default="", pattern=r"^(https://\S+)?$")  # messages may contain no other links
    audience: str
    when: str
    campaigns: list[str] | Literal["all"]  # no other campaign ever sees it
    make: str = ""  # how to make it, if it is made afresh for each lead. See sales/make.py


class Search(_Strict):
    """One search of a lead source."""

    countries: list[str]
    industries: list[str] = []
    keywords: list[str] = []
    headcount_ranges: list[str] = []
    min_open_jobs: int | None = None
    hiring_for: list[str] = []


class Sector(_Strict):
    industries: list[str] = []
    keywords: list[str] = []


class SearchPlan(_Strict):
    """Shared filters plus sectors, which are searched separately and share the daily limit."""

    countries: list[str]
    headcount_ranges: list[str] = []
    min_open_jobs: int | None = None
    hiring_for: list[str] = []
    sectors: dict[str, Sector] = Field(min_length=1)

    def by_sector(self) -> dict[str, Search]:
        shared = self.model_dump(exclude={"sectors"})
        return {name: Search(**shared, **sector.model_dump()) for name, sector in self.sectors.items()}


class Limits(_Strict):
    """What the agent's plan for a lead can never go beyond."""

    channels: list[Channel] = Field(min_length=1)
    max_messages: int = Field(gt=0)     # to someone who has never answered
    max_after_reply: int = Field(gt=0)  # in a row, once they have answered
    min_days_between: int = Field(gt=0)
    max_wait_days: int = Field(gt=0)
    phone_min_score: int = Field(default=80, ge=0, le=100)


class Campaign(_Strict):
    name: str
    # test: every message goes to the owner, never the lead. live: emails go to the lead.
    mode: Mode = "test"
    audience: str
    offer: str
    call_to_action: str
    win: str  # what counts as success, such as a demo booked
    voice: str
    angles: dict[str, str] = Field(min_length=1)  # name: idea. The agent picks one per company.
    offers: dict[str, Offer] = {}  # filled in from offers.yaml. The agent offers one per message, or none.
    contact_roles: list[str]
    scoring_rules: list[str]
    intel: list[IntelName] = []
    skip_if_hiring_system: bool = False  # for campaigns aimed at companies without one
    research_questions: list[str] = []  # what the agent looks into before contacting a company
    plan_advice: str  # guidance for planning, not a fixed order
    limits: Limits
    lead_source: LeadSourceName
    search: SearchPlan
    min_score: int = Field(ge=0, le=100)
    research_per_day: int = Field(gt=0)
    drafts_per_day: int = Field(gt=0)  # new companies contacted per day


def skill(name: str) -> str:
    """Instructions for Claude, such as 'sales/message'."""
    return (SKILLS_DIR / f"{name}.md").read_text()


def campaign_ids() -> list[str]:
    return sorted(f"{path.parent.name}/{path.stem}" for path in CAMPAIGNS_DIR.glob("*/*.yaml")
                  if path.stem not in NOT_CAMPAIGNS)


def load_campaign(campaign_id: str) -> tuple[Business, Campaign]:
    """Load e.g. 'gohire/franchise'."""
    business_id, _, name = campaign_id.partition("/")
    if not business_id or not name:
        raise ValueError(f"Campaign must look like 'business/campaign', got {campaign_id!r}")
    folder = CAMPAIGNS_DIR / business_id
    settings = yaml.safe_load((folder / f"{name}.yaml").read_text())
    if "offers" in settings:
        raise ValueError(f"{campaign_id}: offers belong in {business_id}/offers.yaml")
    return (
        Business.model_validate(yaml.safe_load((folder / "business.yaml").read_text())),
        Campaign.model_validate({**settings, "offers": _offers(folder, name)}),
    )


def _offers(folder: Path, campaign: str) -> dict[str, Offer]:
    """The offers this campaign may use. A mistake anywhere in the file stops every campaign, so it's noticed."""
    path = folder / "offers.yaml"
    entries = (yaml.safe_load(path.read_text()) or {}) if path.exists() else {}
    offers = {name: Offer.model_validate(entry) for name, entry in entries.items()}
    known = {file.stem for file in folder.glob("*.yaml")} - set(NOT_CAMPAIGNS)
    for name, offer in offers.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or name in ("none", "first_name"):
            raise ValueError(f"{path}: {name!r} can't be used as an offer name. Use lower case and underscores")
        if offer.campaigns != "all" and (unknown := set(offer.campaigns) - known):
            raise ValueError(f"{path}: {name} names a campaign that doesn't exist: {', '.join(sorted(unknown))}")
    return {name: offer for name, offer in offers.items() if offer.campaigns == "all" or campaign in offer.campaigns}


def setup_logging() -> None:
    os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")  # keeps an advert out of the logs
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # These log full request URLs, and Telegram URLs contain the bot token.
    for name in ("httpx", "httpx2", "httpcore", "httpcore2"):
        logging.getLogger(name).setLevel(logging.WARNING)
