"""Makes one useful thing for each new lead, such as a rewrite of their advert, to give them a reason to answer.

Claude thinks of several ideas, picks one and makes it. The code decides what counts: it must rest on
words really found on a page, and hold no links. The first message shares one detail and offers the rest.
The thing itself is only ever sent inside a message the owner approves in full.
"""

import json
import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import date, timedelta

from pydantic import BaseModel, Field

from core.config import Business, Campaign, skill
from core.llm import LLM, BadAnswer, SpendCapReached
from sales import results
from sales import sequence as rules
from sales.write import agreed, bullets, data, seller
from tools.for_claude import Notebook
from tools.website import Page, read_page

log = logging.getLogger(__name__)
PROMPT = skill("sales/make")
MAX_LOOKS = 5
SHORTEST, LONGEST = 200, 2400  # characters, so the whole message fits on one Telegram card
LASTS_DAYS = 14
NOTHING = "{}"


class Source(BaseModel):
    quote: str = Field(description="Exact words from the page, copied character for character")
    url: str = Field(description="The exact URL given with the page")


class Made(BaseModel):
    considered: list[str] = Field(description="At least three ideas, one short line each")
    offer: str = Field(description="The exact name of what you made, or none")
    title: str = Field(description="What it is, in under ten words")
    taste: str = Field(description="The single most useful detail in it, in one sentence")
    content: str = Field(description="The finished thing, in plain text")
    based_on: list[Source]


def make_due(db: sqlite3.Connection, llm: LLM, campaign_id: str, business: Business, campaign: Campaign,
             notify: Callable[[str], object], read: Callable[[str], Page | None] = read_page) -> None:
    """Make something for every new lead that has nothing yet. Without enough budget, real leads wait a day."""
    if not any(offer.make for offer in campaign.offers.values()):
        return
    late = 0
    for sequence in rules.needing_plan(db, campaign_id):
        company = db.execute("SELECT * FROM companies WHERE id = ?", (sequence["company_id"],)).fetchone()
        if _current(company["made"]) or db.execute("SELECT 1 FROM messages WHERE sequence_id = ?", (sequence["id"],)).fetchone():
            continue
        try:
            made = make(db, llm, company, business, campaign, rules.exploring(sequence), read)
        except SpendCapReached as error:
            if company["source"] != "pretend":  # a test goes ahead without one
                rules.postpone(db, sequence["id"])
                late, reason = late + 1, error
            continue
        db.execute("UPDATE companies SET made = ? WHERE id = ?", (json.dumps(made, ensure_ascii=False), company["id"]))
    if late:
        notify(f"⏳ {late} new lead{'s' if late != 1 else ''} will wait until tomorrow, as there isn't enough budget to"
               f" make something for them: {reason}")


def make(db: sqlite3.Connection, llm: LLM, company: sqlite3.Row, business: Business, campaign: Campaign,
         exploring: bool, read: Callable[[str], Page | None] = read_page) -> dict:
    """One finished thing, or an empty dict if nothing good enough could be made."""
    if not any(offer.make for offer in campaign.offers.values()):
        return {}
    research, notebook = json.loads(company["research"]), Notebook(read, MAX_LOOKS)
    for finding in research.get("findings") or []:  # already checked, so they can be quoted
        notebook.sources[finding["url"]] = f"{notebook.sources.get(finding['url'], '')}\n{finding['quote']}"
    try:
        made = llm.investigate("make", Made, PROMPT, _prompt(db, company, research, business, campaign, exploring),
                               notebook.tools(), quick=True)
    except BadAnswer as error:
        log.warning("Could not make anything for %s: %s", company["domain"], error)
        return {"on": date.today().isoformat()}
    problem = _problem(made, notebook, campaign)
    log.info("%s: %s", company["domain"], f"nothing made, {problem}" if problem else f"made {made.offer}: {made.title}")
    if problem:
        return {"on": date.today().isoformat(), "considered": made.considered}
    return {**made.model_dump(), "content": made.content.strip(), "on": date.today().isoformat()}


def _problem(made: Made, notebook: Notebook, campaign: Campaign) -> str:
    if made.offer not in campaign.offers or not campaign.offers[made.offer].make:
        return "as nothing was worth making"
    text = f"{made.title}\n{made.taste}\n{made.content}"
    if re.search(r"https?:|www\.|[{}]", text, re.IGNORECASE):
        return "as it had a link or placeholder in it"
    if not SHORTEST <= len(made.content.strip()) <= LONGEST or not made.title.strip() or not made.taste.strip():
        return "as it was too short or too long"
    if not any(notebook.supports(source.url, source.quote) for source in made.based_on):
        return "as its sources couldn't be checked"
    return ""


def _current(made: str | None) -> bool:
    return made is not None and json.loads(made).get("on", "") >= (date.today() - timedelta(days=LASTS_DAYS)).isoformat()


def out_of_date(db: sqlite3.Connection, company: sqlite3.Row, notebook: Notebook) -> None:
    """Drop it if what it was based on has gone from their site. Not once it's been offered, as they may say yes."""
    made = json.loads(company["made"] or NOTHING)
    gone = any(source["url"] in notebook.sources and not notebook.supports(source["url"], source["quote"])
               for source in made.get("based_on", []))
    if gone and not db.execute("SELECT 1 FROM messages m JOIN sequences s ON s.id = m.sequence_id WHERE s.company_id = ?"
                               " AND m.offer = ? AND m.direction = 'out' AND m.status = 'sent'",
                               (company["id"], made["offer"])).fetchone():
        db.execute("UPDATE companies SET made = ? WHERE id = ?", (json.dumps({"on": made["on"]}), company["id"]))


def _prompt(db: sqlite3.Connection, company: sqlite3.Row, research: dict, business: Business, campaign: Campaign,
            exploring: bool) -> str:
    choice = ("This lead is for learning. Make something that has been tried least so far, or an idea of your own." if exploring
              else "Prefer what has worked best, once there are enough results to tell. Until then, choose the best fit.")
    return f"""{seller(business, campaign)}

<things_you_can_make>
{bullets([f"{name}: {offer.what} For: {offer.audience} How: {offer.make}" for name, offer in campaign.offers.items() if offer.make])}
</things_you_can_make>

<results_so_far>
{results.learned(db, company["campaign"])}
{choice}
</results_so_far>

<changes_agreed_with_the_owner note="these beat the usual advice on style and length, but never honesty or links">
{agreed(db, company["campaign"])}
</changes_agreed_with_the_owner>

<company>
{data({"name": company["name"], "website": f"https://{company['domain']}/", "summary": research["summary"]})}
</company>

<findings>
{data(research.get("findings") or research.get("evidence", []))}
</findings>

Today is {date.today():%A %d %B %Y}."""
