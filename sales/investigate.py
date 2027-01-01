"""Step 3: before contacting a company, let Claude look into it and bring back findings.

Claude picks what to look at. The code decides what counts: a finding is only kept if its
quote really appears on a page we read, and that page is saved with it.
"""

import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import date

from pydantic import BaseModel, Field

from core.config import Business, Campaign, skill
from core.llm import LLM, BadAnswer
from sales.intel import ruled_out
from tools.for_claude import Notebook
from tools.hiring_systems import seen_in
from tools.website import Page, read_page

log = logging.getLogger(__name__)
PROMPT = skill("sales/investigate")
FINDINGS_LAST_DAYS = 14  # after this, they are checked again before we use them


class Finding(BaseModel):
    claim: str = Field(description="One specific, checkable fact about the company, in plain words")
    quote: str = Field(description="The exact words from the source that show it, copied character for character")
    url: str = Field(description="The exact URL given with the source")
    why_it_matters: str = Field(description="What it suggests about how they hire or work, in one sentence")


class Investigation(BaseModel):
    findings: list[Finding] = Field(description="Up to five, strongest first")
    worth_contacting: bool = Field(description="False if nothing found would make a specific, useful message")
    reason: str = Field(description="One sentence on why or why not")


def investigate(db: sqlite3.Connection, llm: LLM, company: sqlite3.Row, business: Business, campaign: Campaign,
                read: Callable[[str], Page | None] = read_page) -> bool:
    """Look into one company and save what's found. Returns whether it is worth contacting."""
    research = json.loads(company["research"])
    notebook = Notebook(read)
    try:
        result = llm.investigate("investigate", Investigation, PROMPT, company_prompt(company, research, business, campaign),
                                 notebook.tools())
    except BadAnswer as error:
        log.warning("Investigation failed for %s: %s", company["domain"], error)
        research["skipped"] = "We couldn't finish looking into them"
        kept = []
    else:
        kept = [finding for finding in result.findings if notebook.supports(finding.url, finding.quote)][:5]
        if dropped := len(result.findings) - len(kept):
            log.info("%s: dropped %d findings with no matching source", company["domain"], dropped)
        if not result.worth_contacting or not kept:
            research["skipped"] = result.reason if not result.worth_contacting else "No finding could be checked"
    research["findings"] = [{**finding.model_dump(), "checked": date.today().isoformat()} for finding in kept]
    intel = research.get("intel") or {}
    if "hiring_system" in intel and not intel["hiring_system"].startswith("Uses"):
        # The first look can miss it. What they already use changes what we should say.
        intel["hiring_system"] = seen_in(notebook.pages, company["domain"]) or intel["hiring_system"]
    if reason := ruled_out(campaign, intel):
        research["skipped"] = reason
    worth_it = "skipped" not in research
    db.execute("UPDATE companies SET research = ?, status = ? WHERE id = ?",
               (json.dumps(research, ensure_ascii=False), "researched" if worth_it else "failed", company["id"]))
    log.info("%s: %d findings, %s", company["domain"], len(kept), "contact" if worth_it else "skip")
    return worth_it


def company_prompt(company: sqlite3.Row, research: dict, business: Business, campaign: Campaign) -> str:
    questions = "\n".join(f"- {question}" for question in campaign.research_questions)
    known = {key: research.get(key) for key in ("summary", "evidence", "intel")}
    return f"""<seller>
{business.name}: {business.product}
</seller>

<audience>
{campaign.audience}
</audience>

<questions>
{questions or "- What is specific, recent or unusual about how this company works?"}
</questions>

<company>
{json.dumps({"name": company["name"], "website": f"https://{company['domain']}/"}, ensure_ascii=False)}
</company>

<already_known>
{json.dumps(known, ensure_ascii=False).replace("<", "&lt;")}
</already_known>

Today is {date.today().isoformat()}."""
