"""Plans each conversation. Claude decides what to do next and when; the limits are checked here.

A plan is made for each new lead, then looked at again after every reply and every silence.
Claude has no tools here: it only suggests steps, and `_within_limits` decides which are allowed.
"""

import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from core.config import Business, Campaign, Channel, skill
from core.llm import LLM, BadAnswer
from sales import results
from sales import sequence as rules
from sales.cards import plan_lines
from sales.write import agreed, bullets, data, history, made_for, offers, seller, usable

log = logging.getLogger(__name__)
PROMPT = skill("sales/plan")
OWN_IDEA = "own_idea"


class PlannedStep(BaseModel):
    wait_days: int = Field(description="Days to wait after the message before it. 0 means today")
    channel: Channel
    purpose: str = Field(description="What this message should do, in one sentence")
    offer: str = Field(description="The exact name of an offer, or none")


class Plan(BaseModel):
    action: Literal["continue", "hand_over", "stop"]
    why: str = Field(description="One or two short sentences for the person approving")
    angle: str = Field(description="The exact name of an angle, or own_idea")
    steps: list[PlannedStep] = Field(description="What to send next, in order. Empty unless continuing")


def plan_due(db: sqlite3.Connection, llm: LLM, campaign_id: str, business: Business, campaign: Campaign,
             notify: Callable[[str], object]) -> None:
    """Plan every conversation that needs it."""
    for sequence in rules.needing_plan(db, campaign_id):
        company = db.execute("SELECT * FROM companies WHERE id = ?", (sequence["company_id"],)).fetchone()
        room = _room(db, sequence, campaign)
        if room <= 0:
            rules.finish(db, sequence["id"], "no reply")
            continue
        try:
            plan = llm.ask("plan", Plan, PROMPT, _prompt(db, sequence, company, business, campaign, room))
        except BadAnswer as error:
            log.warning("Could not plan %s: %s", company["domain"], error)
            plan = Plan(action="hand_over", why="I couldn't work out what to do next.", angle="", steps=[])
        steps = _within_limits(db, plan, sequence, company, campaign, room)
        if plan.action == "stop":
            rules.finish(db, sequence["id"], "no reply" if not _answered(db, sequence["id"]) else "nothing more to send")
        elif plan.action == "hand_over" or not steps:
            # Told first: if Telegram is down, this is tried again rather than lost.
            notify(f"🙋 {company['name']} needs you: {plan.why}\nI won't send them anything else unless you"
                   " press Change plan on one of their messages.")
            rules.hand_over(db, sequence["id"])
        else:
            angle = plan.angle if plan.angle in campaign.angles else OWN_IDEA
            rules.save_plan(db, sequence, {"why": plan.why, "trying_something_new": rules.exploring(sequence),
                                           "steps": steps}, angle)
            if steps[0]["wait_days"] and not _reply_to_show(db, sequence["id"]):
                saved = db.execute("SELECT plan FROM sequences WHERE id = ?", (sequence["id"],)).fetchone()
                notify("\n".join([f"🗺 {company['name']}", *plan_lines(saved, "New plan:")]))


def _within_limits(db: sqlite3.Connection, plan: Plan, sequence: sqlite3.Row, company: sqlite3.Row,
                   campaign: Campaign, room: int) -> list[dict]:
    limits = campaign.limits
    invited = db.execute("SELECT 1 FROM messages WHERE sequence_id = ? AND channel IN ('linkedin_invite',"
                         " 'linkedin_message') AND status = 'sent'", (sequence["id"],)).fetchone() is not None
    steps, skipped_wait = [], 0
    for step in plan.steps:
        allowed = step.channel in limits.channels
        if step.channel == "phone":
            allowed = allowed and (company["score"] or 0) >= limits.phone_min_score
        elif step.channel == "linkedin_invite":
            allowed = allowed and not invited
            invited = invited or allowed
        elif step.channel == "linkedin_message":
            allowed = allowed and invited
        if not allowed:
            skipped_wait += max(0, step.wait_days)  # so removing a step doesn't bunch up the others
            continue
        shortest = limits.min_days_between if steps else rules.days_until_allowed(db, sequence, limits.min_days_between)
        wait = min(max(step.wait_days + skipped_wait, shortest), limits.max_wait_days)
        steps.append({"wait_days": wait, "channel": step.channel, "purpose": step.purpose,
                      "offer": step.offer if step.offer in usable(campaign, made_for(company)) else ""})
        skipped_wait = 0
    if steps and not sequence["plan_notes"] and not db.execute(
            "SELECT 1 FROM messages WHERE sequence_id = ?", (sequence["id"],)).fetchone():
        steps[0]["wait_days"] = 0  # a new lead's first message is shown today; the owner picks when it goes
    return steps[:room]


def _room(db: sqlite3.Connection, sequence: sqlite3.Row, campaign: Campaign) -> int:
    """How many more messages they may get without answering."""
    limits = campaign.limits
    used = db.execute(
        "SELECT COUNT(*) FROM messages WHERE sequence_id = ? AND step IS NOT NULL AND status IN ('sent', 'skipped')"
        " AND id > COALESCE((SELECT MAX(id) FROM messages WHERE sequence_id = ? AND direction = 'in'"
        " AND COALESCE(intent, '') != 'out_of_office'), 0)", (sequence["id"], sequence["id"])).fetchone()[0]
    return (limits.max_after_reply if _answered(db, sequence["id"]) else limits.max_messages) - used


def _answered(db: sqlite3.Connection, sequence_id: int) -> bool:
    return db.execute("SELECT 1 FROM messages WHERE sequence_id = ? AND direction = 'in'"
                      " AND COALESCE(intent, '') != 'out_of_office'", (sequence_id,)).fetchone() is not None


def _reply_to_show(db: sqlite3.Connection, sequence_id: int) -> bool:
    """A reply not in Telegram yet will show the new plan itself."""
    return db.execute("SELECT 1 FROM messages WHERE sequence_id = ? AND direction = 'in'"
                      " AND telegram_message_id IS NULL", (sequence_id,)).fetchone() is not None


def _prompt(db: sqlite3.Connection, sequence: sqlite3.Row, company: sqlite3.Row, business: Business,
            campaign: Campaign, room: int) -> str:
    research = json.loads(company["research"])
    contact = db.execute("SELECT * FROM contacts WHERE id = ?", (sequence["contact_id"],)).fetchone()
    limits = campaign.limits
    channels = [channel for channel in limits.channels
                if channel != "phone" or (company["score"] or 0) >= limits.phone_min_score]
    today = date.today() + timedelta(days=sequence["skipped_days"])
    if rules.exploring(sequence):
        choice = "This lead is for learning. Use a sensible angle or offer that has been tried least so far."
    else:
        choice = "Prefer what has worked best, once there are enough results to tell. Until then, choose the best fit."
    current = json.loads(sequence["plan"])
    return f"""{seller(business, campaign)}

<angles>
{bullets([f"{name}: {idea}" for name, idea in campaign.angles.items()])}
</angles>

<offers>
{offers(campaign, made_for(company))}
</offers>

<made_for_them>
{data({key: made_for(company).get(key) for key in ("offer", "title", "taste")}) if made_for(company) else "Nothing"}
</made_for_them>

<results_so_far>
{results.learned(db, sequence["campaign"])}
{choice}
</results_so_far>

<advice>
{campaign.plan_advice}
</advice>

<changes_agreed_with_the_owner note="these beat the usual advice on style, length and order, but never honesty, links or limits">
{agreed(db, sequence["campaign"])}
</changes_agreed_with_the_owner>

<limits>
Channels: {", ".join(channels)}
At most {room} more messages without an answer, at least {limits.min_days_between} days apart and at most {limits.max_wait_days} days.
</limits>

<company>
{data({"name": company["name"], "website": company["domain"], "score": company["score"], "summary": research["summary"]})}
</company>

<contact>
{data({"role": contact["role"], "has_email": bool(contact["email"]) or sequence["mode"] == "test", "suggested_by_a_colleague": bool(contact["referred_by"])})}
</contact>

<findings>
{data(research.get("findings") or research.get("evidence", []))}
</findings>

<changed_since_we_first_looked>
{data((research.get("looked_again") or {}).get("changed") or "Nothing noted")}
</changed_since_we_first_looked>

<conversation>
{history(db, sequence)}
</conversation>

<current_plan>
{data(current) if current else "None yet. This is a new lead."}
</current_plan>

<instructions_from_the_owner note="always follow these">
{sequence["plan_notes"] or "None"}
</instructions_from_the_owner>

Today is {today:%A %d %B %Y}."""
