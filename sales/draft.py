"""Step 3: write a first email for the best companies and send them for approval."""

import json
import logging
import sqlite3
from pathlib import Path

from pydantic import BaseModel, Field

from core.config import Business, Campaign
from core.llm import LLM, BadAnswer
from core.telegram import MAX_MESSAGE

log = logging.getLogger(__name__)
PROMPT = (Path(__file__).parent / "prompts" / "draft.md").read_text()


class Email(BaseModel):
    subject: str = Field(description="Under 60 characters")
    body: str = Field(description="Starts with the greeting; no sign-off or signature")


def write_drafts(db: sqlite3.Connection, llm: LLM, campaign_id: str, business: Business,
                 campaign: Campaign) -> int:
    """Draft for the best companies, up to the daily limit. Returns how many were written."""
    today = db.execute(
        "SELECT COUNT(*) FROM drafts WHERE campaign = ?"
        " AND date(created_at, 'localtime') = date('now', 'localtime')", (campaign_id,)
    ).fetchone()[0]
    companies = db.execute(
        "SELECT * FROM companies WHERE campaign = ? AND status = 'researched' AND score >= ?"
        " AND domain NOT IN (SELECT value FROM opt_outs)"
        " ORDER BY score DESC, id LIMIT ?",
        (campaign_id, campaign.min_score, max(0, campaign.drafts_per_day - today)),
    ).fetchall()
    written = 0
    for company in companies:
        try:
            email = llm.ask("draft", Email, PROMPT, _prompt(company, business, campaign), effort="high")
        except BadAnswer as error:
            log.warning("Draft failed for %s: %s", company["domain"], error)
            db.execute("UPDATE companies SET status = 'failed' WHERE id = ?", (company["id"],))
            continue
        body = f"{email.body.strip()}\n\n{business.signature.strip()}\n\n{business.opt_out_line.strip()}"
        subject = " ".join(email.subject.split())
        db.execute("BEGIN")
        db.execute(
            "INSERT INTO drafts (company_id, campaign, subject, body, original_subject, original_body)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (company["id"], campaign_id, subject, body, subject, body),
        )
        db.execute("UPDATE companies SET status = 'drafted' WHERE id = ?", (company["id"],))
        db.execute("COMMIT")
        written += 1
    return written


def _prompt(company: sqlite3.Row, business: Business, campaign: Campaign) -> str:
    def bullets(items: list[str]) -> str:
        return "\n".join(f"- {item}" for item in items)

    return f"""<seller>
{business.name} ({business.website}): {business.product}
</seller>

<facts_you_may_use>
{bullets(business.facts)}
</facts_you_may_use>

<do_not_claim>
{bullets(business.do_not_claim)}
</do_not_claim>

<tone>
{business.tone}
</tone>

<campaign>
Audience: {campaign.audience}
Offer: {campaign.offer}
Call to action: {campaign.call_to_action}
Likely reader: {", ".join(campaign.contact_roles)}
</campaign>

<company>
{json.dumps({"name": company["name"], "website": company["domain"]}, ensure_ascii=False)}
</company>

<research>
{company["research"].replace("<", "&lt;")}
</research>"""


def buttons(draft_id: int) -> dict:
    return {"inline_keyboard": [[
        {"text": "✅ Approve", "callback_data": f"approve:{draft_id}"},
        {"text": "❌ Reject", "callback_data": f"reject:{draft_id}"},
        {"text": "✏️ Edit", "callback_data": f"edit:{draft_id}"},
    ]]}


def format_draft(db: sqlite3.Connection, draft_id: int) -> str:
    row = db.execute(
        "SELECT d.*, c.name, c.domain, c.score, c.research FROM drafts d"
        " JOIN companies c ON c.id = d.company_id WHERE d.id = ?", (draft_id,)
    ).fetchone()
    research = json.loads(row["research"])
    email = f"Subject: {row['subject']}\n\n{row['body']}"
    why = [f"{row['name']} · {row['domain']} · {row['score']}/100", "", research["summary"], ""]
    why += [f"• {reason}" for reason in research["reasons"]]
    why += ["", "Sources:"] + [f"• {e['claim']}\n  {e['url']}" for e in research["evidence"][:4]]
    # Shorten the background if needed, never the email being approved.
    background = "\n".join(why)[: max(0, MAX_MESSAGE - len(email) - 40)]
    return f"{background}\n\n———\n\n{email}"
