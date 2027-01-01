"""Step 2: pick the most promising companies, read their websites and score the fit."""

import json
import logging
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from pydantic import BaseModel, Field

from core.config import Business, Campaign, skill
from core.llm import LLM, BadAnswer
from sales.intel import gather
from tools.website import Page, read_company_site

log = logging.getLogger(__name__)
PROMPT = skill("sales/research")
SHORTLIST_PROMPT = skill("sales/shortlist")
MOST_TO_CHOOSE_FROM = 150
MAX_ATTEMPTS = 2
SITES_AT_ONCE = 5


class Evidence(BaseModel):
    claim: str = Field(description="One specific fact stated on the page")
    url: str = Field(description="The exact URL of the page it came from")


class Shortlist(BaseModel):
    best: list[int] = Field(description="Numbers of the most promising companies, best first")
    never: list[int] = Field(description="Numbers of those that clearly can't fit")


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
    # Take one from each sector in turn, so no sector uses up the day.
    rows = db.execute(
        "SELECT * FROM companies WHERE campaign = ? AND status = 'new' ORDER BY"
        " ROW_NUMBER() OVER (PARTITION BY sector ORDER BY attempts, id), id LIMIT ?",
        (campaign_id, MOST_TO_CHOOSE_FROM),
    ).fetchall()
    rows = _shortlist(db, llm, rows, campaign, limit)
    # Different companies' sites are read side by side; each site still gets one request at a time.
    with ThreadPoolExecutor(SITES_AT_ONCE) as pool:
        sites = list(pool.map(read_site, [company["domain"] for company in rows]))
    for company, pages in zip(rows, sites):
        if not pages:
            log.info("Could not read %s", company["domain"])
            _failed(db, company)
            continue
        intel = gather(campaign.intel, pages)
        try:
            research = llm.ask("research", Research, PROMPT,
                               _prompt(company, pages, intel, business, campaign))
        except BadAnswer as error:
            log.warning("Research failed for %s: %s", company["domain"], error)
            _failed(db, company)
            continue
        # Only keep evidence that points at a page we really read.
        read = {page.url for page in pages}
        research.evidence = [e for e in research.evidence if e.url in read]
        db.execute(
            "UPDATE companies SET status = 'researched', score = ?, research = ? WHERE id = ?",
            (research.score, json.dumps({**research.model_dump(), "intel": intel}, ensure_ascii=False),
             company["id"]),
        )
        log.info("%s scored %d", company["domain"], research.score)
        done += 1
    return done


def _shortlist(db: sqlite3.Connection, llm: LLM, rows: list[sqlite3.Row], campaign: Campaign, limit: int) -> list[sqlite3.Row]:
    """The best few to read, judged on what the lead source told us. Ones that clearly can't fit are dropped for good."""
    if len(rows) <= limit:
        return rows
    known = [{"number": row["id"], "name": row["name"], "website": row["domain"], "sector": row["sector"],
              **json.loads(row["details"])} for row in rows]
    rules = "\n".join(f"- {rule}" for rule in campaign.scoring_rules)
    try:
        choice = llm.ask("shortlist", Shortlist, SHORTLIST_PROMPT, f"""<audience>
{campaign.audience}
</audience>

<scoring_rules>
{rules}
</scoring_rules>

<companies_to_choose_from>
{json.dumps(known, ensure_ascii=False).replace("<", "&lt;")}
</companies_to_choose_from>

Choose {limit}.""", effort="low")
    except BadAnswer as error:
        log.warning("Could not shortlist, so taking them in order: %s", error)
        return rows[:limit]
    waiting = {row["id"]: row for row in rows}
    best = [waiting.pop(number) for number in dict.fromkeys(choice.best) if number in waiting][:limit]
    never = [number for number in choice.never if number in waiting]
    db.executemany("UPDATE companies SET status = 'failed', details = json_set(details, '$.ruled_out', 1) WHERE id = ?",
                   [(number,) for number in never])
    log.info("Shortlisted %s. Ruled out %d", ", ".join(row["name"] for row in best) or "none", len(never))
    rest = [row for number, row in waiting.items() if number not in never]
    return best or rest[:limit]


def _failed(db: sqlite3.Connection, company: sqlite3.Row) -> None:
    attempts = company["attempts"] + 1
    db.execute("UPDATE companies SET attempts = ?, status = ? WHERE id = ?",
               (attempts, "failed" if attempts >= MAX_ATTEMPTS else "new", company["id"]))


def _prompt(company: sqlite3.Row, pages: list[Page], intel: dict[str, str], business: Business,
            campaign: Campaign) -> str:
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

<intel>
{json.dumps(intel, ensure_ascii=False).replace("<", "&lt;")}
</intel>

<website_pages>
{site.replace("<", "&lt;")}
</website_pages>"""
