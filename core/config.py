"""Settings and campaign files."""

import logging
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

MODEL = "claude-opus-5-6"
DAILY_SPEND_CAP_USD = 3.00

LeadSourceName = Literal["prospeo", "apollo", "csv"]


class _Strict(BaseModel):
    # A typo in a YAML key should fail loudly, not be ignored.
    model_config = ConfigDict(extra="forbid")


class Business(_Strict):
    name: str
    website: str
    product: str
    facts: list[str]
    do_not_claim: list[str] = []
    tone: str
    signature: str
    opt_out_line: str
    exclude_companies: list[str] = []


class Search(_Strict):
    countries: list[str]
    industries: list[str] = []
    keywords: list[str] = []
    headcount_ranges: list[str] = []
    min_open_jobs: int | None = None
    hiring_for: list[str] = []


class Campaign(_Strict):
    name: str
    audience: str
    offer: str
    call_to_action: str
    contact_roles: list[str]
    scoring_rules: list[str]
    lead_source: LeadSourceName
    search: Search
    min_score: int = Field(ge=0, le=100)
    research_per_day: int = Field(gt=0)
    drafts_per_day: int = Field(gt=0)


def load_campaign(campaign_id: str) -> tuple[Business, Campaign]:
    """Load e.g. 'gohire/franchise'."""
    business_id, _, name = campaign_id.partition("/")
    if not business_id or not name:
        raise ValueError(f"Campaign must look like 'business/campaign', got {campaign_id!r}")
    folder = CAMPAIGNS_DIR / business_id
    return (
        Business.model_validate(yaml.safe_load((folder / "business.yaml").read_text())),
        Campaign.model_validate(yaml.safe_load((folder / f"{name}.yaml").read_text())),
    )


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # These log full request URLs, and Telegram URLs contain the bot token.
    for name in ("httpx", "httpx2", "httpcore", "httpcore2"):
        logging.getLogger(name).setLevel(logging.WARNING)
