"""Writes each planned message, and suggests answers to replies. Everything waits for approval."""

import json
import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from core.config import Business, Campaign, Offer, skill
from core.db import transaction
from core.llm import LLM, BadAnswer
from sales import sequence as rules

log = logging.getLogger(__name__)
MESSAGE_PROMPT = skill("sales/message")
REPLY_PROMPT = skill("sales/reply")


class Message(BaseModel):
    subject: str = Field(description="For emails only; otherwise empty")
    body: str = Field(description="The message, without a sign-off or signature")


class ReplyReading(BaseModel):
    intent: Literal["interested", "question", "not_now", "not_interested", "wrong_person",
                    "out_of_office", "opt_out", "other"]
    suggested_answer: str = Field(description="Empty if a person should decide")
    offer: str = Field(default="", description="The exact name of an offer the answer makes, or none")
    agrees_time: bool = Field(default=False, description="Whether the answer says a day or time to talk works")
    colleague_name: str = Field(default="", description="Only if they say to contact someone else instead")
    colleague_email: str = Field(default="", description="That person's email, exactly as they wrote it, or empty")


CLOCK_TIME = re.compile(r"\b(\d{1,2}([:.]\d\d)? ?[ap]\.?m\b|\d{1,2}:\d\d\b|noon\b|midday\b)", re.IGNORECASE)


class UnsafeText(ValueError):
    """The text has a link or placeholder it shouldn't."""


def write_due(db: sqlite3.Connection, llm: LLM, campaign_id: str, business: Business, campaign: Campaign,
              notify: Callable[[str], object] = log.warning) -> int:
    """Write the next message for every conversation that is due one."""
    written = 0
    for sequence in rules.due(db, campaign_id):
        company = db.execute("SELECT * FROM companies WHERE id = ?", (sequence["company_id"],)).fetchone()
        contact = db.execute("SELECT * FROM contacts WHERE id = ?", (sequence["contact_id"],)).fetchone()
        step = json.loads(sequence["plan"])["steps"][0]
        try:
            message = llm.ask("message", Message, MESSAGE_PROMPT,
                              _message_prompt(db, sequence, company, contact, step, business, campaign),
                              effort="high")
            body = _fill(message.body, contact, _chosen(campaign, step), _offered(made_for(company), step))
        except (BadAnswer, UnsafeText) as error:
            log.warning("Message failed for %s: %s", company["domain"], error)
            notify(f"🙋 {company['name']} needs you: I couldn't write a message I was happy with.")
            rules.hand_over(db, sequence["id"])
            continue
        subject = ""
        if step["channel"] == "email":
            first = _first_subject(db, sequence["id"])
            subject = f"Re: {first}" if first else " ".join(message.subject.split())
            body = _signed(body, business, opt_out=True)
        with transaction(db):
            db.execute(
                "INSERT INTO messages (sequence_id, direction, channel, step, offer, subject, body,"
                " original_subject, original_body, status) VALUES (?, 'out', ?, ?, ?, ?, ?, ?, ?, 'pending')",
                (sequence["id"], step["channel"], sequence["next_step"], step["offer"], subject, body, subject, body))
        written += 1
    return written


def read_replies(db: sqlite3.Connection, llm: LLM, campaign_id: str, business: Business, campaign: Campaign) -> None:
    """Work out what new replies mean and suggest answers. Everything else has already stopped by now."""
    for reply in db.execute(
        "SELECT m.*, s.contact_id FROM messages m JOIN sequences s ON s.id = m.sequence_id"
        " WHERE m.direction = 'in' AND m.intent IS NULL AND s.campaign = ? ORDER BY m.id", (campaign_id,)
    ).fetchall():
        try:
            reading = llm.ask("reply", ReplyReading, REPLY_PROMPT, _reply_prompt(db, reply, business, campaign))
        except BadAnswer as error:
            log.warning("Could not read reply %d: %s", reply["id"], error)
            reading = ReplyReading(intent="other", suggested_answer="")
        rules.apply_intent(db, reply["id"], reading.intent)
        _suggest_answer(db, reply, reading, business, campaign)
        if reading.intent == "wrong_person":
            rules.refer(db, reply, reading.colleague_name, reading.colleague_email)


def _suggest_answer(db: sqlite3.Connection, reply: sqlite3.Row, reading: ReplyReading, business: Business,
                    campaign: Campaign) -> None:
    if not reading.suggested_answer.strip() or reading.intent in ("opt_out", "not_interested", "out_of_office", "other"):
        return
    if reply["channel"] == "phone":  # they've already spoken, so there's nothing to answer
        return
    contact = db.execute("SELECT * FROM contacts WHERE id = ?", (reply["contact_id"],)).fetchone()
    company = db.execute("SELECT * FROM companies WHERE id = ?", (contact["company_id"],)).fetchone()
    made = made_for(company)
    offer = reading.offer if reading.offer in usable(campaign, made) else ""
    if made and "{made}" in reading.suggested_answer:
        offer = made["offer"]  # so it is shown, counted and never sent without asking
    channel = "linkedin_message" if reply["channel"] == "linkedin_invite" else reply["channel"]
    try:
        body, subject = _fill(reading.suggested_answer, contact, campaign.offers, made), ""
    except UnsafeText as error:
        log.warning("Dropped the answer to reply %d: %s", reply["id"], error)
        return
    if channel == "email":
        first = _first_subject(db, reply["sequence_id"])
        subject, body = f"Re: {first}", _signed(body, business, opt_out=False)
    with transaction(db):
        # A newer reply replaces an answer nobody has approved yet.
        db.execute("UPDATE messages SET status = 'cancelled' WHERE sequence_id = ? AND direction = 'out'"
                   " AND status IN ('pending', 'approved')", (reply["sequence_id"],))
        db.execute(
            "INSERT INTO messages (sequence_id, direction, channel, offer, subject, body, original_subject,"
            " original_body, status, reply_to, agrees_time) VALUES (?, 'out', ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
            (reply["sequence_id"], channel, offer,
             subject, body, subject, body, reply["id"], reading.agrees_time or bool(CLOCK_TIME.search(reading.suggested_answer))))


def _fill(body: str, contact: sqlite3.Row, offers: dict[str, Offer], made: dict) -> str:
    """Put in what we made for them, the name and the links of these offers. Any other link is refused, as outside text may have suggested it."""
    if re.search(r"https?:|www\.", body, re.IGNORECASE):
        raise UnsafeText("it has a link that isn't one of ours")
    first_name = (contact["name"] or "").split(" ")[0] or "there"
    body = body.strip().replace("{first_name}", first_name)
    for name, offer in offers.items():
        if offer.link:
            body = body.replace(f"{{{name}}}", offer.link)
    if made:
        body = body.replace("{made}", made["content"])
    if left := re.search(r"\{\w*\}", body):
        raise UnsafeText(f"it has an unknown placeholder, {left.group()}")
    return body


def agreed(db: sqlite3.Connection, campaign_id: str) -> str:
    """Changes the owner approved from the weekly message."""
    return bullets([row["instruction"].replace("<", "&lt;") for row in db.execute(
        "SELECT instruction FROM changes WHERE campaign = ? AND status = 'active' ORDER BY id", (campaign_id,))]) or "None"


def _signed(body: str, business: Business, opt_out: bool) -> str:
    parts = [body, business.signature.strip()] + ([business.opt_out_line.strip()] if opt_out else [])
    return "\n\n".join(parts)


def _first_subject(db: sqlite3.Connection, sequence_id: int) -> str:
    row = db.execute("SELECT subject FROM messages WHERE sequence_id = ? AND direction = 'out' AND status = 'sent'"
                     " AND channel = 'email' ORDER BY id LIMIT 1", (sequence_id,)).fetchone()
    return row["subject"] if row else ""


def history(db: sqlite3.Connection, sequence: sqlite3.Row) -> str:
    rows = db.execute("SELECT direction, channel, subject, body, date(handled_at, ?) AS day FROM messages"
                      " WHERE sequence_id = ? AND status IN ('sent', 'received') ORDER BY id",
                      (f"+{sequence['skipped_days']} days", sequence["id"]))
    return data([{"from": "us" if row["direction"] == "out" else "them", "channel": row["channel"],
                  "day": row["day"], "text": f"{row['subject']}\n{row['body']}".strip()} for row in rows])


def data(value: object) -> str:
    # JSON-encoded so outside text can't close its tag and pose as instructions.
    return json.dumps(value, ensure_ascii=False).replace("<", "&lt;")


def bullets(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items)


def seller(business: Business, campaign: Campaign) -> str:
    return f"""<seller>
{business.name} ({business.website}): {business.product}
</seller>

<facts_you_may_use>
{bullets(business.facts)}
</facts_you_may_use>

<do_not_claim>
{bullets(business.do_not_claim)}
</do_not_claim>

<voice>
{campaign.voice}
</voice>

<campaign>
Audience: {campaign.audience}
Offer: {campaign.offer}
Call to action: {campaign.call_to_action}
Likely reader: {", ".join(campaign.contact_roles)}
</campaign>"""


def made_for(company: sqlite3.Row) -> dict:
    """What we made for this company, or an empty dict. See sales/make.py."""
    made = json.loads(company["made"] or "{}")
    return made if made.get("content") else {}


def usable(campaign: Campaign, made: dict) -> dict[str, Offer]:
    """Every offer we can really keep: the fixed ones, and the one thing made for this company."""
    return {name: offer for name, offer in campaign.offers.items() if not offer.make or name == made.get("offer")}


def _offered(made: dict, step: dict) -> dict:
    return made if made and made["offer"] == step["offer"] else {}


def offers(campaign: Campaign, made: dict) -> str:
    """Every offer this lead could get, and who and when it suits."""
    return bullets([f"{name}: {offer.what} For: {offer.audience} When: {offer.when}"
                    + (" Has a link." if offer.link else "") for name, offer in usable(campaign, made).items()])


def _chosen(campaign: Campaign, step: dict) -> dict[str, Offer]:
    """The one offer this message makes, so it can't use another's link."""
    return {name: offer for name, offer in campaign.offers.items() if name == step["offer"]}


def _links(offers: dict[str, Offer]) -> str:
    return f"""<links note="the only links allowed; write them exactly like this and they are filled in">
{bullets([f"{{{name}}}" for name, offer in offers.items() if offer.link]) or "None"}
</links>"""


def _message_prompt(db: sqlite3.Connection, sequence: sqlite3.Row, company: sqlite3.Row, contact: sqlite3.Row,
                    step: dict, business: Business, campaign: Campaign) -> str:
    research = json.loads(company["research"])
    recent = [row["body"] for row in db.execute(
        "SELECT m.body FROM messages m JOIN sequences s ON s.id = m.sequence_id WHERE s.campaign = ? AND s.id != ?"
        " AND m.direction = 'out' AND m.channel = ? ORDER BY m.id DESC LIMIT 5",
        (sequence["campaign"], sequence["id"], step["channel"]))]
    findings = research.get("findings") or research.get("evidence", [])
    today = date.today() + timedelta(days=sequence["skipped_days"])
    angle = campaign.angles.get(sequence["angle"], "Whatever fits the step best.")
    return f"""{seller(business, campaign)}

<step>
Format: {step["channel"]}
{step["purpose"]}
Angle for this company: {angle}
Offer to make: {" ".join(offer.what for offer in _chosen(campaign, step).values()) or "None. Don't offer anything."}
</step>

{_links(_chosen(campaign, step))}

<made_for_them>
{data({key: made[key] for key in ("title", "taste", "content")}) if (made := _offered(made_for(company), step)) else "Nothing"}
</made_for_them>

<changes_agreed_with_the_owner note="these beat the usual advice on style, length and order, but never honesty, links or limits">
{agreed(db, sequence["campaign"])}
</changes_agreed_with_the_owner>

<reader>
{data({"role": contact["role"], "suggested_to_us_by": contact["referred_by"] or None})}
</reader>

<company>
{data({"name": company["name"], "website": company["domain"], "summary": research["summary"]})}
</company>

<findings>
{data(findings)}
</findings>

<messages_so_far>
{history(db, sequence)}
</messages_so_far>

<recent_messages_to_other_companies note="avoid the same openings and phrases">
{data(recent)}
</recent_messages_to_other_companies>

Today is {today:%A %d %B %Y}."""


def _reply_prompt(db: sqlite3.Connection, reply: sqlite3.Row, business: Business, campaign: Campaign) -> str:
    sequence = db.execute("SELECT * FROM sequences WHERE id = ?", (reply["sequence_id"],)).fetchone()
    today = date.today() + timedelta(days=sequence["skipped_days"])
    source = db.execute("SELECT source FROM contacts WHERE id = ?", (reply["contact_id"],)).fetchone()["source"]
    company = db.execute("SELECT * FROM companies WHERE id = ?", (sequence["company_id"],)).fetchone()
    known = json.loads(company["research"] or "{}")
    return f"""{seller(business, campaign)}

<company note="what we already know about them, from their website">
{data({"name": company["name"], "website": company["domain"], "summary": known.get("summary", ""),
       "findings": [item["claim"] for item in known.get("findings") or known.get("evidence", [])]})}
</company>

<offers>
{offers(campaign, made_for(company))}
</offers>

<made_for_them>
{data({key: made[key] for key in ("offer", "title", "content")}) if (made := made_for(company)) else "Nothing"}
</made_for_them>

{_links(campaign.offers)}

<changes_agreed_with_the_owner note="these beat the usual advice on style, length and order, but never honesty, links or limits">
{agreed(db, sequence["campaign"])}
</changes_agreed_with_the_owner>

<messages_so_far>
{history(db, sequence)}
</messages_so_far>

<where_we_got_their_details note="only say if they ask">
{source or "Unknown. Say you will find out."}
</where_we_got_their_details>

<reply_to_read>
{data(reply["body"])}
</reply_to_read>

Today is {today:%A %d %B %Y}."""
