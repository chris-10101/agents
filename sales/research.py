"""Step 2: read each company's website and score the fit."""

import json
import logging
import sqlite3
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, Field

from core.config import Business, Campaign
from core.llm import LLM, BadAnswer
from integrations.website import Page, read_company_site

log = logging.getLogger(__name__)
PROMPT = (Path(__file__).parent / "prompts" / "research.md").read_text()
MAX_ATTEMPTS = 2


class Evidence(BaseModel):
    claim: str = Field(description="One specific fact stated on the page")
    url: str = Field(description="The exact URL of the page it came from")


class Research(BaseModel):
    summary: str = Field(description="What the company does, in one or two sentences")
    score: int = Field(ge=0, le=100, description="Fit against the scoring rules")
    reasons: list[str] = Field(description="Two to four short reasons for the score")
    evidence: list[Evidence]
    hook: str = Field(description="The best specific detail to open an email with, or empty if none")


def research_companies(db: sqlite3.Connection, llm: LLM, campaign_id: str, business: Business,
                       campaign: Campaign, limit: int,
                       read_site: Callable[[str], list[Page]] = read_company_site) -> int:
    """Research up to `limit` waiting companies. Returns how many succeeded."""
    done = 0
    rows = db.execute(
        "SELECT * FROM companies WHERE campaign = ? AND status = 'new' ORDER BY attempts, id LIMIT ?",
        (campaign_id, limit),
    ).fetchall()
    for company in rows:
        pages = read_site(company["domain"])
        if not pages:
            log.info("Could not read %s", company["domain"])
            _failed(db, company)
            continue
        try:
            research = llm.ask("research", Research, PROMPT, _prompt(company, pages, business, campaign))
        except BadAnswer as error:
            log.warning("Research failed for %s: %s", company["domain"], error)
            _failed(db, company)
            continue
        # Only keep evidence that points at a page we really read.
        read = {page.url for page in pages}
        research.evidence = [e for e in research.evidence if e.url in read]
        db.execute(
            "UPDATE companies SET status = 'researched', score = ?, research = ? WHERE id = ?",
            (research.score, research.model_dump_json(), company["id"]),
        )
        log.info("%s scored %d", company["domain"], research.score)
        done += 1
    return done


def _failed(db: sqlite3.Connection, company: sqlite3.Row) -> None:
    attempts = company["attempts"] + 1
    db.execute("UPDATE companies SET attempts = ?, status = ? WHERE id = ?",
               (attempts, "failed" if attempts >= MAX_ATTEMPTS else "new", company["id"]))


def _prompt(company: sqlite3.Row, pages: list[Page], business: Business, campaign: Campaign) -> str:
    rules = "\n".join(f"- {rule}" for rule in campaign.scoring_rules)
    # JSON-encoded so page text can't close the tag and pose as instructions.
    site = json.dumps([{"url": p.url, "text": p.text} for p in pages], ensure_ascii=False)
    return f"""<seller>
{business.name}: {business.product}
</seller>

<audience>
{campaign.audience}
</audience>

<scoring_rules>
{rules}
</scoring_rules>

<company_data>
{json.dumps({"name": company["name"], "domain": company["domain"], **json.loads(company["details"])}, ensure_ascii=False)}
</company_data>

<website_pages>
{site.replace("<", "&lt;")}
</website_pages>"""
