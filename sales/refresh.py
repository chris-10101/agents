"""Before a follow-up, check that what we know about the company is still true and look for anything new.

Only for conversations where the last look is more than two weeks old. The code re-reads each
finding's page and drops it if the quote has gone. Claude then says what's new.
"""

import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import date

from pydantic import BaseModel, Field

from core.config import Business, Campaign, skill
from core.llm import LLM, BadAnswer, SpendCapReached
from sales import sequence as rules
from sales.investigate import FINDINGS_LAST_DAYS, Finding, company_prompt
from sales.make import out_of_date
from sales.write import data
from tools.for_claude import Notebook
from tools.website import Page, read_company_site, read_page

log = logging.getLogger(__name__)
PROMPT = skill("sales/refresh")
MAX_LOOKS = 3
MAX_FINDINGS = 6


class Refresh(BaseModel):
    new_findings: list[Finding] = Field(description="Up to three, strongest first. Often empty")
    outdated: list[int] = Field(description="Numbers of earlier findings that are no longer true or useful")
    changed: str = Field(description="What is different, in one or two sentences, or empty if nothing important is")


def refresh_due(db: sqlite3.Connection, llm: LLM, campaign_id: str, business: Business, campaign: Campaign,
                notify: Callable[[str], object], read_site: Callable[[str], list[Page]] = read_company_site,
                read: Callable[[str], Page | None] = read_page) -> None:
    """Check every company whose follow-up is due and whose research is old. Changes mean a new plan."""
    waiting = rules.needing_fresh_research(db, campaign_id, FINDINGS_LAST_DAYS)
    for number, sequence in enumerate(waiting):
        company = db.execute("SELECT * FROM companies WHERE id = ?", (sequence["company_id"],)).fetchone()
        try:
            changed = _refresh(db, llm, company, business, campaign, read_site, read)
        except SpendCapReached as error:
            # Better a day late than saying something that may no longer be true.
            for late in waiting[number:]:
                rules.postpone(db, late["id"])
            notify(f"⏳ {len(waiting) - number} follow-ups will wait until tomorrow, as they need fresh research: {error}")
            return
        if changed:
            rules.plan_again(db, sequence["id"])


def _refresh(db: sqlite3.Connection, llm: LLM, company: sqlite3.Row, business: Business, campaign: Campaign,
             read_site: Callable[[str], list[Page]], read: Callable[[str], Page | None]) -> bool:
    """Update one company's findings. Returns whether anything changed."""
    research, today = json.loads(company["research"]), date.today().isoformat()
    old = research.get("findings") or []
    notebook = Notebook(read, MAX_LOOKS)
    pages = {page.url: notebook.add(page) for page in read_site(company["domain"])}
    for url in {finding["url"] for finding in old} - set(pages):
        if "company-information.service.gov.uk" not in url and (page := read(url)):
            pages[page.url] = notebook.add(page)

    out_of_date(db, company, notebook)
    kept = {}
    for number, finding in enumerate(old, 1):
        if finding["url"] not in pages:
            kept[number] = finding, "couldn't be checked"
        elif notebook.supports(finding["url"], finding["quote"]):
            kept[number] = {**finding, "checked": today}, "still on the page"
    gone = len(old) - len(kept)

    earlier = [{"number": number, "claim": finding["claim"], "last_checked": finding.get("checked"),
                "now": kept[number][1] if number in kept else "gone from the page"}
               for number, finding in enumerate(old, 1)]
    prompt = f"""{company_prompt(company, research, business, campaign)}

<findings_from_last_time>
{data(earlier)}
</findings_from_last_time>

<their_website_today>
{data([{"url": url, "text": text} for url, text in pages.items()])}
</their_website_today>"""
    new, note = [], ""
    try:
        result = llm.investigate("refresh", Refresh, PROMPT, prompt, notebook.tools(), quick=True)
    except BadAnswer as error:
        log.warning("Could not look at %s again: %s", company["domain"], error)
    else:
        for number in result.outdated:
            gone += kept.pop(number, None) is not None
        known = {finding["quote"] for finding, _ in kept.values()}
        new = [{**finding.model_dump(), "checked": today} for finding in result.new_findings
               if notebook.supports(finding.url, finding.quote) and finding.quote not in known][:3]
        note = result.changed.strip()
    research["findings"] = [*new, *(finding for finding, _ in kept.values())][:MAX_FINDINGS]
    if pages:
        research["evidence"] = []  # from the first look, and never checked since
    research["looked_again"] = {"on": today, "changed": note}
    db.execute("UPDATE companies SET research = ? WHERE id = ?",
               (json.dumps(research, ensure_ascii=False), company["id"]))
    log.info("%s: looked again, %d new, %d dropped", company["domain"], len(new), gone)
    return bool(new or gone or note)
