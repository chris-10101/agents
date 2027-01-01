"""Made-up companies, so the whole sequence can be tried without touching a real lead."""

import json
import sqlite3
from typing import NamedTuple

from sales import sequence as rules


class Company(NamedTuple):
    name: str
    role: str  # of the contact, Sam Example
    research: dict


RESTAURANTS = {
    "summary": "Runs four smokehouse restaurants in Leeds, York, Harrogate and Sheffield.",
    "score": 90,
    "reasons": ["Four sites", "Hiring in two of them", "People apply by email"],
    "evidence": [],
    "hook": "",
    "intel": {"hiring_system": "No hiring system we recognise. Email addresses on it: jobs@harbourandsmoke.example."},
    "findings": [
        {"claim": "Six jobs are open: four in Sheffield and two in York",
         "quote": "Sheffield: head chef, two line cooks, supervisor. York: host, kitchen porter",
         "url": "https://harbourandsmoke.example/careers", "why_it_matters": "Sheffield needs most of a kitchen."},
        {"claim": "People apply by emailing a CV to jobs@, saying which restaurant and role they want",
         "quote": "Email your CV to jobs@harbourandsmoke.example and tell us which restaurant and role",
         "url": "https://harbourandsmoke.example/careers",
         "why_it_matters": "Every application for every site lands in one inbox."},
        {"claim": "The Sheffield restaurant opens on 14 February",
         "quote": "Sheffield, we open our doors on 14 February",
         "url": "https://harbourandsmoke.example/news", "why_it_matters": "There is a deadline on hiring that team."},
    ],
}
STARTUP = {
    "summary": "Makes route planning software for delivery companies. About 25 people, in Bristol.",
    "score": 85,
    "reasons": ["About 25 people", "Four jobs open", "People apply by email"],
    "evidence": [],
    "hook": "",
    "intel": {"hiring_system": "No hiring system we recognise. Email addresses on it: hello@parcelpath.example."},
    "findings": [
        {"claim": "Four jobs are open: two engineers, a product designer and their first salesperson",
         "quote": "We're hiring: Backend Engineer (x2), Product Designer, First Sales Hire",
         "url": "https://parcelpath.example/jobs", "why_it_matters": "That would grow the team by about a sixth."},
        {"claim": "People apply by emailing hello@, the same address as every other enquiry",
         "quote": "To apply, email hello@parcelpath.example with a few lines about you",
         "url": "https://parcelpath.example/jobs", "why_it_matters": "Applications sit among customer emails."},
        {"claim": "They raised £2m in November",
         "quote": "Parcelpath has raised £2m in seed funding, announced in November",
         "url": "https://parcelpath.example/news", "why_it_matters": "They say it is for growing the team."},
    ],
}
COMPANIES = {"gohire/startups": Company("Parcelpath (made up)", "Chief Operating Officer", STARTUP)}


def company(campaign_id: str) -> Company:
    """The one that suits this campaign best."""
    return COMPANIES.get(campaign_id, Company("Harbour & Smoke (made up)", "Operations Director", RESTAURANTS))


def start(db: sqlite3.Connection, campaign_id: str) -> int:
    """End any earlier pretend conversation and begin a new one. Returns the sequence."""
    for row in db.execute("SELECT s.id FROM sequences s JOIN companies c ON c.id = s.company_id"
                          " WHERE c.source = 'pretend' AND s.status IN ('active', 'replied')").fetchall():
        rules.stop(db, row["id"], "test over")
    made_up = company(campaign_id)
    number = db.execute("SELECT COUNT(*) FROM companies WHERE source = 'pretend'").fetchone()[0] + 1
    company_id = db.execute(
        "INSERT INTO companies (domain, name, campaign, source, status, score, research)"
        " VALUES (?, ?, ?, 'pretend', 'drafted', ?, ?)",
        (f"pretend-{number}.example", made_up.name, campaign_id, made_up.research["score"], json.dumps(made_up.research))).lastrowid
    db.execute("INSERT INTO contacts (company_id, name, role) VALUES (?, 'Sam Example', ?)",
               (company_id, made_up.role))
    row = db.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
    return rules.start(db, row, "test")  # always a test, even if the campaign is live


def skip_wait(db: sqlite3.Connection) -> str:
    """Make the newest test conversation's next message due now. Returns what happened."""
    row = db.execute(
        "SELECT s.id, c.name, MAX(0, CAST(julianday(s.next_due) - julianday('now') + 0.99 AS INTEGER)) AS days FROM sequences s JOIN companies c ON c.id = s.company_id WHERE s.mode = 'test'"
        " AND s.status = 'active' AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.sequence_id = s.id"
        " AND m.direction = 'out' AND m.status IN ('pending', 'approved', 'sending', 'failed'))"
        " ORDER BY s.id DESC LIMIT 1").fetchone()
    if row is None:
        return "Nothing to move on. Send /test to start, or deal with the message above first."
    # Earlier messages move back by the same time, so Claude sees that the days have passed.
    db.execute("UPDATE messages SET handled_at = datetime(handled_at, ?) WHERE sequence_id = ?",
               (f"-{row['days']} days", row["id"]))
    db.execute("UPDATE sequences SET next_due = CURRENT_TIMESTAMP, skipped_days = skipped_days + ? WHERE id = ?",
               (row["days"], row["id"]))
    return f"Jumping ahead {row['days']} days for {row['name']}. Deciding what's next now."
