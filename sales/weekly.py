"""The weekly message: how each campaign is doing, and changes for the owner to approve.

The code counts results and decides which differences are clear. Claude suggests changes. An approved
one is added to every plan and message for that campaign until it's turned off in /changes.
"""

import logging
import sqlite3
from datetime import datetime

from pydantic import BaseModel, Field

from core import config
from core.config import Campaign, skill
from core.db import get_state, set_state
from core.llm import LLM, BadAnswer, ClaudeUnavailable, SpendCapReached
from core.telegram import Telegram
from sales import results
from sales.write import data

log = logging.getLogger(__name__)
PROMPT = skill("sales/weekly")
MIN_DECISIONS = 3  # edits and skips in a week before looking for a pattern in them
NOW = "now"
SHOWN = 12         # of the newest, so the prompt stays small


class Suggestion(BaseModel):
    instruction: str = Field(description="One instruction for the agent to follow from now on")
    why: str = Field(description="What it is based on, in one sentence")


class Review(BaseModel):
    summary: str = Field(description="What is working and what isn't, in one to three short sentences")
    suggestions: list[Suggestion] = Field(description="At most two. Often empty")


def send_if_due(db: sqlite3.Connection, llm: LLM, telegram: Telegram, campaign_id: str, campaign: Campaign) -> None:
    """Once a week: Monday from 8am, or the next weekday if the Mac was off."""
    now, key = datetime.now(), f"weekly:{campaign_id}"
    week, last = f"{now:%G-%V}", get_state(db, key, "")
    if last == NOW:
        send(db, llm, telegram, campaign_id, campaign)
        set_state(db, key, week)
        return
    if now.weekday() > 4 or now.hour < 8 or last == week:
        return
    if results.week(db, campaign_id, campaign.mode)["sent"] or _decisions(db, campaign_id):
        send(db, llm, telegram, campaign_id, campaign)
    set_state(db, key, week)


def ask_now(db: sqlite3.Connection, campaign_id: str) -> None:
    """Send it at the next check, which follows straight after a command."""
    set_state(db, f"weekly:{campaign_id}", NOW)


def send(db: sqlite3.Connection, llm: LLM, telegram: Telegram, campaign_id: str, campaign: Campaign) -> None:
    week = results.week(db, campaign_id, campaign.mode)
    clear, warnings = results.differences(db, campaign_id, campaign.mode), results.warnings(db, campaign_id, campaign.mode)
    decisions = _decisions(db, campaign_id)
    lines = [f"📅 {campaign.name}: last 7 days{' (test)' if campaign.mode == 'test' else ''}",
             f"{week['sent']} sent, {week['replied']} replied, {week['interested']} interested, {week['won']} won,"
             f" {week['opted_out']} asked us to stop.", *(f"⚠️ {warning}" for warning in warnings),
             *(f"• {line}" for line in clear)]
    suggestions = []
    # Test replies are the owner's own, so only their edits mean anything there.
    if (campaign.mode == "live" and (clear or warnings)) or len(decisions) >= MIN_DECISIONS:
        try:
            review = llm.ask("weekly", Review, PROMPT, _prompt(db, campaign_id, campaign, week, clear, warnings, decisions))
            lines += ["", review.summary]
            suggestions = review.suggestions[:2]
        except (BadAnswer, SpendCapReached, ClaudeUnavailable) as error:
            log.warning("No weekly suggestions for %s: %s", campaign_id, error)
            lines += ["", "I couldn't work out any suggestions this time."]
    else:
        lines += ["", "Too early to suggest changes."]
    active = db.execute("SELECT COUNT(*) FROM changes WHERE campaign = ? AND status = 'active'", (campaign_id,)).fetchone()[0]
    if active:
        lines.append(f"{active} agreed change{'s' if active != 1 else ''} in use. See /changes.")
    telegram.send("\n".join(lines))
    for suggestion in suggestions:
        _suggest(db, telegram, campaign_id, campaign, suggestion)


def _suggest(db: sqlite3.Connection, telegram: Telegram, campaign_id: str, campaign: Campaign, suggestion: Suggestion) -> None:
    number = db.execute("INSERT INTO changes (campaign, instruction, why) VALUES (?, ?, ?)",
                        (campaign_id, suggestion.instruction.strip(), suggestion.why.strip())).lastrowid
    sent = telegram.send(f"💡 Suggested change for {campaign.name}:\n\n{suggestion.instruction.strip()}\n\n"
                         f"Why: {suggestion.why.strip()}\n\nTo word it differently, reply with your version.",
                         _buttons(("✅ Use this", f"use:{number}"), ("❌ No", f"refuse:{number}")))
    db.execute("UPDATE changes SET telegram_message_id = ? WHERE id = ?", (sent, number))


def show_agreed(db: sqlite3.Connection, telegram: Telegram) -> None:
    """Each agreed change with a button to turn it off."""
    rows = db.execute("SELECT * FROM changes WHERE status = 'active' ORDER BY campaign, id").fetchall()
    if not rows:
        telegram.send("No agreed changes yet. I suggest some in the weekly message once there's enough to go on.")
    for row in rows:
        sent = telegram.send(f"In use for {config.load_campaign(row['campaign'])[1].name}:\n\n{row['instruction']}",
                             _buttons(("Turn off", f"off:{row['id']}")))
        db.execute("UPDATE changes SET telegram_message_id = ? WHERE id = ?", (sent, row["id"]))


def decide(db: sqlite3.Connection, telegram: Telegram, action: str, number: str, pressed: int) -> str:
    """A button on a suggestion or an agreed change."""
    before, after, note = {"use": ("suggested", "active", "✅ In use from the next plan or message"),
                           "refuse": ("suggested", "declined", "❌ Not used"),
                           "off": ("active", "off", "Turned off")}[action]
    row = db.execute("UPDATE changes SET status = ? WHERE id = ? AND status = ? AND telegram_message_id = ?"
                     " RETURNING instruction", (after, number, before, pressed)).fetchone()
    if row is None:
        return "Already decided, or an older version"
    telegram.edit(pressed, f"{note}:\n\n{row['instruction']}")
    return note


def reword(db: sqlite3.Connection, telegram: Telegram, change: sqlite3.Row, text: str) -> None:
    """The owner replied to a suggestion or an agreed change with their own version."""
    if change["status"] not in ("suggested", "active"):
        telegram.send("That one is no longer in use, so I haven't changed it.")
        return
    db.execute("UPDATE changes SET instruction = ?, status = 'active' WHERE id = ?", (text, change["id"]))
    telegram.edit(change["telegram_message_id"], f"✅ In use, in your words:\n\n{text}")
    telegram.send("✅ I'll use your version from the next plan or message. See /changes to turn it off.")


def _buttons(*buttons: tuple[str, str]) -> dict:
    return {"inline_keyboard": [[{"text": text, "callback_data": value} for text, value in buttons]]}


def _decisions(db: sqlite3.Connection, campaign_id: str) -> list[dict]:
    """Messages the owner edited or skipped in the last week, newest first."""
    rows = db.execute(
        "SELECT m.*, MAX(d.action = 'edit') AS edited FROM decisions d JOIN messages m ON m.id = d.message_id"
        " JOIN sequences s ON s.id = m.sequence_id WHERE s.campaign = ? AND d.action IN ('edit', 'skip')"
        " AND d.created_at > datetime('now', '-7 days') GROUP BY m.id ORDER BY m.id DESC", (campaign_id,)).fetchall()
    return [{"channel": row["channel"], "written": f"{row['original_subject']}\n{row['original_body']}".strip(),
             **({"changed_to": f"{row['subject']}\n{row['body']}".strip()} if row["edited"] else {}),
             "skipped": row["status"] == "skipped"} for row in rows]


def _prompt(db: sqlite3.Connection, campaign_id: str, campaign: Campaign, week: dict, clear: list[str],
            warnings: list[str], decisions: list[dict]) -> str:
    earlier = [dict(row) for row in db.execute(
        "SELECT instruction, status FROM changes WHERE campaign = ? ORDER BY id DESC LIMIT 20", (campaign_id,))]
    live = campaign.mode == "live"
    return f"""<campaign>
{data({"name": campaign.name, "audience": campaign.audience, "voice": campaign.voice, "advice": campaign.plan_advice,
       "angles": campaign.angles, "offers": {name: offer.what for name, offer in campaign.offers.items()}})}
</campaign>

<results>
{data({"last_7_days": week, "clear_differences": clear, "warnings": warnings}) if live
 else "This campaign is only being tested, so there are no real results. Use their edits and skips only."}
</results>

<edited_or_skipped_by_the_owner>
{data(decisions[:SHOWN])}
</edited_or_skipped_by_the_owner>

<earlier_suggestions>
{data(earlier)}
</earlier_suggestions>"""
