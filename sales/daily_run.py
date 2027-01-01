"""The morning run: find, research and look into companies, then start conversations.

    python -m core.run gohire-franchise            # a real run
    python -m sales.daily_run                      # try it: prints messages, separate database, no Telegram
    python -m sales.daily_run --source csv         # the same, with data/leads.csv

Nothing is sent without approval. Trying it still uses Claude and lead credits.
"""

import argparse
import json
import logging
import sqlite3
from datetime import date, timedelta

from core import config
from core.config import Business, Campaign
from core.db import connect, spent_today
from core.llm import LLM, ClaudeUnavailable, SpendCapReached
from sales import cards
from sales import sequence as rules
from sales.contacts import find_contact
from sales.find import find_companies, waiting
from sales.intel import ruled_out
from sales.investigate import FINDINGS_LAST_DAYS, investigate
from sales.make import make_due
from sales.planner import plan_due
from sales.research import research_companies
from sales.write import write_due
from tools.leads import LeadSource, LeadSourceError, get_source
from tools.people import ProspeoPeople

log = logging.getLogger("sales.daily_run")


def run(db: sqlite3.Connection, llm: LLM, source: LeadSource, campaign_id: str,
        people: ProspeoPeople | None = None) -> str:
    """Find, research and start conversations. Returns a summary, including anything that stopped it early."""
    business, campaign = config.load_campaign(campaign_id)
    notes = []
    researched = started = 0
    before = _company_count(db)
    try:
        find_companies(db, source, campaign_id, business, campaign)
    except LeadSourceError as error:
        notes.append(str(error))  # companies already waiting can still be researched
    found = _company_count(db) - before  # counted here so a failed search doesn't hide earlier ones
    try:
        researched = research_companies(db, llm, campaign_id, business, campaign,
                                        campaign.research_per_day)
    except (SpendCapReached, ClaudeUnavailable) as error:
        notes.append(str(error))
    try:
        # Still worth trying after a research stop: some may fit in what's left of the budget.
        started = start_conversations(db, llm, campaign_id, business, campaign, people)
    except (SpendCapReached, ClaudeUnavailable, LeadSourceError) as error:
        if str(error) not in notes:
            notes.append(str(error))
    if campaign.mode == "live" and not started and (unreachable := db.execute(
        "SELECT COUNT(*) FROM companies WHERE campaign = ? AND status = 'researched' AND score >= ? AND NOT EXISTS"
        " (SELECT 1 FROM contacts p WHERE p.company_id = companies.id AND p.email IS NOT NULL)",
        (campaign_id, campaign.min_score)).fetchone()[0]):
        notes.append(f"{unreachable} good companies have nobody we could find with a verified email.")
    summary = (f"{campaign.name}: {found} found, {researched} researched, {started} started. "
               f"{waiting(db, campaign_id)} waiting. ${spent_today(db):.2f} spent today.")
    return "\n".join([summary, *(f"⚠️ {note}" for note in notes)])


def start_conversations(db: sqlite3.Connection, llm: LLM, campaign_id: str, business: Business,
                        campaign: Campaign, people: ProspeoPeople | None = None) -> int:
    """Look into the best companies and start on those worth contacting, up to the daily limit."""
    today = db.execute(
        "SELECT COUNT(*) FROM sequences s JOIN companies c ON c.id = s.company_id WHERE s.campaign = ?"
        " AND c.source != 'pretend' AND date(s.created_at, 'localtime') = date('now', 'localtime')", (campaign_id,)
    ).fetchone()[0]
    room = max(0, campaign.drafts_per_day - today)
    started = 0
    for company in db.execute(
        "SELECT * FROM companies WHERE campaign = ? AND status = 'researched' AND score >= ?"
        " AND domain NOT IN (SELECT value FROM opt_outs)"
        " AND (? = 'test' OR COALESCE(json_extract(research, '$.no_contact_on'), '') < date('now', '-90 days'))"
        " ORDER BY score DESC, id LIMIT ?", (campaign_id, campaign.min_score, campaign.mode, room * 2)
    ).fetchall():
        if started >= room:
            break
        if reason := ruled_out(campaign, json.loads(company["research"]).get("intel") or {}):
            log.info("%s: skipped. %s", company["domain"], reason)
            db.execute("UPDATE companies SET status = 'failed' WHERE id = ?", (company["id"],))
            continue
        # The contact comes first: it costs less than looking into a company we can't reach.
        if campaign.mode == "live" and not (people and find_contact(db, llm, people, company, campaign)):
            continue
        findings = json.loads(company["research"]).get("findings") or []
        fresh = (date.today() - timedelta(days=FINDINGS_LAST_DAYS)).isoformat()
        if not (findings and findings[0]["checked"] >= fresh) and not investigate(db, llm, company, business, campaign):
            continue
        started += rules.start(db, company, campaign.mode) is not None
    return started


def _company_count(db: sqlite3.Connection) -> int:
    return db.execute("SELECT COUNT(*) FROM companies").fetchone()[0]


def main() -> None:
    parser = argparse.ArgumentParser(description="Try the morning run. Prints the messages and uses a separate database.")
    parser.add_argument("--campaign", default="gohire/franchise", choices=config.campaign_ids())
    parser.add_argument("--source", choices=["prospeo", "apollo", "csv"])
    args = parser.parse_args()
    config.setup_logging()
    db = connect(config.DRY_RUN_DB_PATH)
    llm = LLM(db)
    business, campaign = config.load_campaign(args.campaign)
    log.info(run(db, llm, get_source(args.source or campaign.lead_source), args.campaign))
    make_due(db, llm, args.campaign, business, campaign, print)
    plan_due(db, llm, args.campaign, business, campaign, print)
    write_due(db, llm, args.campaign, business, campaign)
    for row in db.execute("SELECT id FROM messages ORDER BY id").fetchall():
        print(f"\n{'=' * 60}\n{cards.card(cards.load(db, row['id']), campaign)}")


if __name__ == "__main__":
    main()
