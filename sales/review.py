"""Grouped approvals: the day's messages in one Telegram card, approved with one tap.

The full text of every message is on the card, so nothing is approved unseen. Opening a message
takes it out of the group, and it then has its own buttons. Replies from leads never wait for a group.
"""

import logging
import re
import sqlite3
from urllib.parse import quote_plus

from core.config import Business, Campaign
from core.db import transaction
from core.telegram import MAX_MESSAGE, Telegram, TelegramError
from sales import cards
from sales import sequence as rules

log = logging.getLogger(__name__)
GROUP_SIZE = 5
ROOM = MAX_MESSAGE - 500  # leaves space for the heading and what happens to each message later
MARKS = {"approved": "✅ approved", "sending": "📤 sending", "sent": "📤 sent", "skipped": "⏭ skipped",
         "cancelled": "🛑 stopped", "failed": "⚠️ see below"}
HINT = "To leave some out, reply to this with: skip 2 4, or stop 3 to end that conversation."


def send_groups(db: sqlite3.Connection, telegram: Telegram, campaign_id: str, business: Business,
                campaign: Campaign, everything: bool = False) -> int:
    """Send waiting messages in groups, emails apart from those done by hand. Returns how many were sent."""
    if everything:  # asked for, so include any already shown; their old cards stop working
        db.execute("UPDATE messages SET telegram_message_id = NULL, review_id = NULL WHERE status = 'pending'"
                   " AND step IS NOT NULL AND sequence_id IN (SELECT id FROM sequences WHERE campaign = ?)", (campaign_id,))
    rows = db.execute(
        "SELECT m.id, m.channel = 'email' AS email FROM messages m JOIN sequences s ON s.id = m.sequence_id"
        " JOIN companies c ON c.id = s.company_id WHERE s.campaign = ? AND m.status = 'pending' AND m.step IS NOT NULL"
        " AND m.telegram_message_id IS NULL AND m.review_id IS NULL AND (? OR c.source != 'pretend')"
        " ORDER BY m.channel = 'email' DESC, c.score DESC, m.id", (campaign_id, everything)).fetchall()
    groups: list[list[int]] = []
    kind, size = None, 0
    for row in rows:
        length = len(_item(1, cards.load(db, row["id"]), business))
        if length > ROOM:  # it would be cut off, so the next check shows it on its own
            db.execute("UPDATE sequences SET show_next = 1 WHERE id = (SELECT sequence_id FROM messages WHERE id = ?)",
                       (row["id"],))
            continue
        if row["email"] != kind or len(groups[-1]) == GROUP_SIZE or size + length > ROOM:
            groups.append([])
            kind, size = row["email"], 0
        groups[-1].append(row["id"])
        size += length
    for group in groups:
        review_id = db.execute("INSERT INTO reviews DEFAULT VALUES").lastrowid
        messages = [cards.load(db, message_id) for message_id in group]
        sent = telegram.send(_text(messages, business, campaign), _buttons(review_id, messages))
        with transaction(db):
            db.execute("UPDATE reviews SET telegram_message_id = ? WHERE id = ?", (sent, review_id))
            db.executemany("UPDATE messages SET review_id = ? WHERE id = ?", [(review_id, item) for item in group])
    return len(rows)


def members(db: sqlite3.Connection, review_id: int) -> list[sqlite3.Row]:
    ids = db.execute("SELECT m.id FROM messages m JOIN sequences s ON s.id = m.sequence_id JOIN companies c"
                     " ON c.id = s.company_id WHERE m.review_id = ? ORDER BY c.score DESC, m.id", (review_id,)).fetchall()
    return [cards.load(db, row["id"]) for row in ids]


def approve_all(db: sqlite3.Connection, telegram: Telegram, review_id: int, business: Business, campaign: Campaign) -> str:
    waiting = [message for message in members(db, review_id) if _waiting(message)]
    for message in waiting:
        rules.approve(db, message)
        db.execute("INSERT INTO decisions (message_id, action) VALUES (?, 'approve')", (message["id"],))
    refresh(db, telegram, review_id, business, campaign)
    return f"✅ {len(waiting)} approved" if waiting else "Nothing left to approve here"


def leave_out(db: sqlite3.Connection, telegram: Telegram, review_id: int, text: str, business: Business,
              campaign: Campaign) -> str:
    """Handle a reply such as "skip 2 4" or "stop 3"."""
    match = re.fullmatch(r"(skip|stop)((?:[\s,]|and|\d+)+|\s+all)", text.strip().lower())
    messages = members(db, review_id)
    if not match:
        return f"{HINT}\n\nTo change one, or to record what someone said, press its number first."
    numbers = range(1, len(messages) + 1) if "all" in match[2] else sorted({int(n) for n in re.findall(r"\d+", match[2])})
    if not numbers or any(not 1 <= number <= len(messages) for number in numbers):
        return f"Choose from 1 to {len(messages)}. I haven't changed anything."
    done = []
    for number in numbers:
        message = messages[number - 1]
        if not _waiting(message):
            continue
        if match[1] == "skip":
            rules.handled(db, message, "skipped")
        else:
            rules.stop(db, message["sequence_id"], "stopped by you")
        db.execute("INSERT INTO decisions (message_id, action) VALUES (?, ?)", (message["id"], match[1]))
        done.append(message["company"])
    refresh(db, telegram, review_id, business, campaign)
    if not done:
        return "Those have already been dealt with."
    return f"{'⏭ Skipped' if match[1] == 'skip' else '🛑 Stopped'}: {', '.join(done)}. The rest still need approving."


def refresh(db: sqlite3.Connection, telegram: Telegram, review_id: int, business: Business, campaign: Campaign) -> None:
    """Show what has happened to each message. Only for show, so a failure is just logged."""
    card = db.execute("SELECT telegram_message_id FROM reviews WHERE id = ?", (review_id,)).fetchone()
    messages = members(db, review_id)
    try:
        telegram.edit(card["telegram_message_id"], _text(messages, business, campaign), _buttons(review_id, messages))
    except TelegramError as error:
        log.info("%s", error)


def _waiting(message: sqlite3.Row) -> bool:
    return message["status"] == "pending" and message["telegram_message_id"] is None


def _text(messages: list[sqlite3.Row], business: Business, campaign: Campaign) -> str:
    email = messages[0]["channel"] == "email"
    count = f"{len(messages)} {'email' if email else 'LinkedIn or phone step'}{'s' if len(messages) != 1 else ''}"
    head = f"{'📬' if email else '👋'} {campaign.name}: {count}"
    if any(message["mode"] == "test" for message in messages):
        head += "\n🧪 TEST: nothing goes to these companies"
    if email:
        head += "\nEach one also ends with your signature and opt-out line."
    items = [_item(number, message, business) for number, message in enumerate(messages, 1)]
    return "\n\n———\n\n".join([head, *items, *([HINT] if any(map(_waiting, messages)) else [])])


def _item(number: int, message: sqlite3.Row, business: Business) -> str:
    mark = MARKS.get(message["status"], "👇 opened below" if message["telegram_message_id"] else "")
    who = ", ".join(filter(None, (message["person"], message["role"])))
    lines = [f"{number}. {message['company']} · {cards.CHANNELS[message['channel']]}{f' · {mark}' if mark else ''}"]
    if who:
        lines.append(who)
    if message["channel"].startswith("linkedin"):
        lines.append(message["linkedin_url"] or "https://www.linkedin.com/search/results/people/?keywords="
                     + quote_plus(message["person"] or message["company"]))
        if message["channel"] == "linkedin_invite" and len(message["body"]) > cards.INVITE_LIMIT:
            lines.append(f"⚠️ {len(message['body'])} characters. LinkedIn may only allow {cards.INVITE_LIMIT}.")
    body = message["body"]
    if title := cards.made_title(message):
        lines.append(f"🎁 Made for them: {title} (press {number} to read it)")
    if message["channel"] == "email":
        lines.append(f"Subject: {message['subject']}")
        body = body.removesuffix(f"\n\n{business.signature.strip()}\n\n{business.opt_out_line.strip()}")
    return "\n".join(lines) + f"\n\n{body}"


def _buttons(review_id: int, messages: list[sqlite3.Row]) -> dict:
    waiting = sum(map(_waiting, messages))
    rows = [[{"text": str(number), "callback_data": f"open:{message['id']}"} for number, message in enumerate(messages, 1)]]
    if waiting:
        label = "✅ Approve" if messages[0]["channel"] == "email" else "✅ I've done"
        rows.insert(0, [{"text": f"{label} {'all ' if waiting > 1 else ''}{waiting}", "callback_data": f"all:{review_id}"}])
    return {"inline_keyboard": rows}
