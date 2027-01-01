"""How messages, replies and their buttons look in Telegram."""

import json
import sqlite3
from datetime import date
from urllib.parse import quote_plus

from core.config import Campaign
from core.telegram import MAX_MESSAGE

CHANNELS = {"email": "Email", "linkedin_invite": "LinkedIn invite", "linkedin_message": "LinkedIn message",
            "phone": "Phone call"}
INVITE_LIMIT = 200  # LinkedIn's limit on free accounts
INTENTS = {"interested": "looks interested", "question": "has a question", "not_now": "not right now",
           "not_interested": "not interested", "wrong_person": "wrong person", "out_of_office": "out of office",
           "opt_out": "asked us to stop", "other": "needs you to read it"}


def _row(*buttons: tuple[str, str]) -> list[dict]:
    return [{"text": text, "callback_data": data} for text, data in buttons]


def buttons(message: sqlite3.Row) -> dict:
    number = message["id"]
    if message["direction"] == "in":
        rows = [_row(("👍 Interested", f"interested:{number}"), ("👎 Not interested", f"not_interested:{number}"),
                     ("🏆 Won", f"won:{number}")),
                _row(("🗺 Change plan", f"plan:{number}"))]
    elif message["status"] == "failed":
        rows = [_row(("It was sent", f"was_sent:{number}"), ("Send again", f"retry:{number}"),
                     ("🛑 Stop", f"stop:{number}"))]
    else:
        done = "✅ Approve" if message["channel"] == "email" else "✅ I've done it"
        rows = [_row((done, f"approve:{number}"), ("✏️ Edit", f"edit:{number}")),
                _row(("⏭ Skip this one", f"skip:{number}"), ("🛑 Stop with them", f"stop:{number}"))]
        if message["step"] is not None:
            rows.append(_row(("🗺 Change plan", f"plan:{number}")))
    return {"inline_keyboard": rows}


def load(db: sqlite3.Connection, message_id: int | str) -> sqlite3.Row | None:
    return db.execute(
        "SELECT m.*, s.campaign, s.mode, s.angle, s.plan, s.status AS sequence_status, s.needs_plan, c.name AS company, c.domain,"
        " c.score, c.research, c.made, p.name AS person, p.role, p.email, p.linkedin_url FROM messages m"
        " JOIN sequences s ON s.id = m.sequence_id JOIN companies c ON c.id = s.company_id"
        " JOIN contacts p ON p.id = s.contact_id WHERE m.id = ?", (message_id,)).fetchone()


def card(message: sqlite3.Row, campaign: Campaign, note: str = "") -> str:
    if message["status"] == "failed":
        note = ("⚠️ I was interrupted while sending this, so it may or may not have gone."
                " Please look in the mailbox's Sent folder.")
    head = [note, ""] if note else []
    if message["mode"] == "test":
        head.append("🧪 TEST: nothing goes to this company")
    head.append(f"{message['company']} · {message['domain']} · {message['score']}/100")
    if message["direction"] == "in":
        meaning = INTENTS.get(message["intent"], "not read by Claude yet")
        head.append(f"💬 Replied by {CHANNELS[message['channel']].lower()}: {meaning}")
        if message["sequence_status"] == "active" and not message["needs_plan"]:
            head += ["", *plan_lines(message, "Next, if they don't answer:")]
        return _fit("\n".join(head), message["body"])

    if message["step"] is None:
        head.append(f"Suggested answer · {CHANNELS[message['channel']]}")
        if message["agrees_time"]:
            head.append("📅 This mentions a time to talk. Make sure it doesn't promise one, as the demo calendar isn't checked.")
    else:
        head.append(f"Message {message['step'] + 1} · {CHANNELS[message['channel']]}")
    who = " · ".join(filter(None, (message["person"], message["role"], message["email"])))
    if who:
        head.append(f"To: {who}")
    if message["channel"].startswith("linkedin"):
        head.append(message["linkedin_url"] or "Find them: https://www.linkedin.com/search/results/people/?keywords="
                    + quote_plus(message["person"] or message["company"]))
    if message["channel"] == "linkedin_invite" and len(message["body"]) > INVITE_LIMIT:
        head.append(f"⚠️ {len(message['body'])} characters. LinkedIn may only allow {INVITE_LIMIT}.")
    text = f"Subject: {message['subject']}\n\n{message['body']}" if message["subject"] else message["body"]
    return _fit("\n".join(head + _background(message)), text)


def _background(message: sqlite3.Row) -> list[str]:
    if message["step"] is None:
        return []
    research = json.loads(message["research"])
    lines = [""]
    if message["step"] == 0:
        lines += [research["summary"], ""]
    if message["angle"]:
        lines.append(f"Angle: {message['angle'].replace('_', ' ')}")
    if message["offer"]:
        lines.append(f"Offer: {message['offer'].replace('_', ' ')}")
    for name, finding in research.get("intel", {}).items():
        lines.append(f"{name.replace('_', ' ').capitalize()}: {finding}")
    lines += ["", *plan_lines(message, "Plan:")]
    if message["step"] and (again := research.get("looked_again")):
        lines += ["", f"Looked again on {date.fromisoformat(again['on']):%d %b}: {again['changed'] or 'nothing important has changed.'}"]
    if title := made_title(message):
        made = json.loads(message["made"])
        lines += ["", f"🎁 Made for them: {title}", "", made["content"], "", "Other ideas it had:",
                  *(f"• {idea}" for idea in made["considered"][:5])]
    sources = research.get("findings") or research.get("evidence", [])
    lines += (["", "What we found:"] if sources else []) + [f"• {item['claim']}\n  {item['url']}" for item in sources[:5]]
    return lines


def made_title(message: sqlite3.Row) -> str:
    """What was made for them, if this message offers it."""
    made = json.loads(message["made"] or "{}")
    return made["title"] if made.get("content") and made["offer"] == message["offer"] else ""


def plan_lines(message: sqlite3.Row, title: str) -> list[str]:
    plan = json.loads(message["plan"])
    if not plan.get("steps"):
        return []
    lines = [f"{title} {plan['why']}" + (" Trying something new." if plan.get("trying_something_new") else "")]
    for step in plan["steps"]:
        days = step["wait_days"]
        when = "now" if not days else f"{days} day{'s' if days != 1 else ''} later"
        lines.append(f"• {CHANNELS[step['channel']]}, {when}: {step['purpose']}")
    return lines


def _fit(background: str, text: str) -> str:
    # Shorten the background if needed, never the message being approved.
    room = max(0, MAX_MESSAGE - len(text) - 10)
    return f"{background[:room]}\n\n———\n\n{text}"
