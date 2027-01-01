"""The follow-up check: read replies, send what's approved, plan and write what's next, show it in Telegram.

Runs every 15 minutes inside core/service.py, and at the end of each morning run.
Safe to repeat and safe to run late. Hold `run_lock` while calling `tick`.
"""

import logging
import sqlite3
from collections.abc import Callable
from datetime import date, datetime

from core import agents, config
from core.config import Business, Campaign
from core.db import get_state, set_state
from core.llm import LLM, ClaudeUnavailable, SpendCapReached
from core.secrets import MissingSecret, get_secret
from core.telegram import Telegram
from sales import cards, review, trust, weekly
from sales import sequence as rules
from sales.make import make_due
from sales.planner import plan_due
from sales.refresh import refresh_due
from sales.strays import handle_stray
from sales.write import read_replies, write_due
from tools.mailbox import AddressRefused, Mailbox, MailboxError, SendUnclear

log = logging.getLogger(__name__)
WEEKDAYS, SEND_FROM, SEND_UNTIL = range(5), 8, 17  # the Mac's local time
MINUTES_BETWEEN_EMAILS = 10
MAX_BOUNCE_RATE = 0.02
MIN_BOUNCES = 2  # one bounce in the first few emails isn't a pattern


def test_address() -> str | None:
    try:
        return get_secret("test_email_address")
    except MissingSecret:
        return None


def tick(db: sqlite3.Connection, llm: LLM, telegram: Telegram,
         open_mailbox: Callable[[str, str], Mailbox | None] = Mailbox.from_secrets, morning: str = "") -> None:
    """One pass over every campaign. Replies are always read before anything is sent.

    A campaign whose agent is paused still has its replies read and opt-outs obeyed, but nothing goes out.
    `morning` is the campaign whose morning run this follows, so its new messages are shown even if today's
    groups have been."""
    # Nothing else can be sending while we hold the lock, so these were cut off part way.
    db.execute("UPDATE messages SET status = 'failed', telegram_message_id = NULL WHERE status = 'sending'")
    mailboxes: dict[str, Mailbox | None] = {}
    readable: set[str] = set()
    campaigns = {name: config.load_campaign(name) for name in config.campaign_ids()}
    for business, _ in campaigns.values():
        if business.mailbox not in mailboxes:
            mailbox = mailboxes[business.mailbox] = open_mailbox(business.mailbox, business.sender_name)
            if mailbox and read_inbox(db, llm, telegram, business.mailbox, mailbox):
                readable.add(business.mailbox)
    everyone = llm
    for campaign_id, (business, campaign) in campaigns.items():
        agent = agents.for_campaign(campaign_id)
        llm = everyone.for_agent(agent)
        if campaign.mode == "live" and (ended := rules.end_tests(db, campaign_id)):
            telegram.send(f"{campaign.name} is live. I ended {ended} test conversations.")
        try:
            read_replies(db, llm, campaign_id, business, campaign)
        except (SpendCapReached, ClaudeUnavailable) as error:
            notify_once(db, telegram, f"⚠️ Replies are waiting to be read: {error}")
        if not agents.active(db, agent):
            deliver(db, telegram, campaign_id, campaign)
            continue
        send_approved(db, telegram, campaign_id, business, campaign, mailboxes[business.mailbox],
                      business.mailbox in readable)
        try:
            refresh_due(db, llm, campaign_id, business, campaign, telegram.send)
            make_due(db, llm, campaign_id, business, campaign, telegram.send)
            plan_due(db, llm, campaign_id, business, campaign, telegram.send)
            write_due(db, llm, campaign_id, business, campaign, telegram.send)
        except (SpendCapReached, ClaudeUnavailable) as error:
            notify_once(db, telegram, f"⚠️ Messages are waiting to be planned or written: {error}")
        for message_id, level in trust.apply(db, telegram, agent, campaign):
            if level == "tell":
                show(db, telegram, message_id, campaign)
        if trust.needs_practice(db, agent):
            notify_once(db, telegram, f"🎭 {agent.name}: the instructions have changed, so I'm asking you about every email"
                                      f" until it passes practice again. Send /practice {agent.id}")
        deliver(db, telegram, campaign_id, campaign)
        _daily_groups(db, telegram, campaign_id, business, campaign, morning == campaign_id)
        weekly.send_if_due(db, llm, telegram, campaign_id, campaign)


def deliver(db: sqlite3.Connection, telegram: Telegram, campaign_id: str, campaign: Campaign) -> None:
    """Show what shouldn't wait for a group: replies, answers to them, problems, tests and anything just changed."""
    for row in db.execute(
        "SELECT m.id FROM messages m JOIN sequences s ON s.id = m.sequence_id JOIN companies c ON c.id = s.company_id"
        " WHERE s.campaign = ? AND m.telegram_message_id IS NULL AND (m.status IN ('received', 'failed') OR"
        " (m.status = 'pending' AND m.review_id IS NULL AND (m.step IS NULL OR s.show_next = 1 OR c.source = 'pretend')))"
        " ORDER BY m.id", (campaign_id,)).fetchall():
        show(db, telegram, row["id"], campaign)


def show(db: sqlite3.Connection, telegram: Telegram, message_id: int, campaign: Campaign) -> None:
    """Send one message as its own card. If it was in a group, it is no longer approved with the rest."""
    message = cards.load(db, message_id)
    if message["status"] == "approved" and trust.held(db, message_id):
        sent = telegram.send(cards.card(message, campaign, f"🤝 Going by itself, in {trust.MINUTES_TO_STOP} minutes or at the next"
                                                           " sending time. Press Stop to end this conversation instead."),
                             {"inline_keyboard": [[{"text": "🛑 Stop", "callback_data": f"stop:{message_id}"}]]})
    elif message["direction"] == "out" and message["status"] not in ("pending", "failed"):
        sent = telegram.send(cards.card(message, campaign, f"This one is {message['status']}."
                                        + (" Reply to it with what they said." if message["status"] == "sent" else "")))
    else:
        sent = telegram.send(cards.card(message, campaign), cards.buttons(message))
    db.execute("UPDATE messages SET telegram_message_id = ? WHERE id = ?", (sent, message_id))
    db.execute("UPDATE sequences SET show_next = 0 WHERE id = ? AND ? IS NOT NULL", (message["sequence_id"], message["step"]))


def _daily_groups(db: sqlite3.Connection, telegram: Telegram, campaign_id: str, business: Business,
                  campaign: Campaign, morning: bool) -> None:
    """Once each weekday, so approving is one short job rather than all day."""
    now, key = datetime.now(), f"groups:{campaign_id}"
    ready = now.weekday() in WEEKDAYS and now.hour >= SEND_FROM and get_state(db, key, "") != now.date().isoformat()
    if (morning or ready) and review.send_groups(db, telegram, campaign_id, business, campaign):
        set_state(db, key, now.date().isoformat())


def read_inbox(db: sqlite3.Connection, llm: LLM, telegram: Telegram, name: str, mailbox: Mailbox) -> bool:
    """Match new emails to conversations. Anything else is only checked for a request to stop, and not stored."""
    key = f"inbox:{mailbox.address}"
    try:
        emails, cursor = mailbox.fetch(get_state(db, key, ""))
    except MailboxError as error:
        notify_once(db, telegram, f"⚠️ {name} mailbox: {error}. I won't send live emails until I can read replies.")
        return False
    for email in emails:
        if sent := _original(db, email):
            if email.bounce:
                rules.bounced(db, sent)
                telegram.send(f"📪 The email to {cards.load(db, sent['id'])['company']} bounced, so I've stopped.")
            else:
                rules.receive(db, sent, email.text, email.email_id, email.subject, email.automatic)
        elif note := handle_stray(db, llm, email):
            telegram.send(note)
        set_state(db, key, email.cursor)
    set_state(db, key, cursor)
    return True


def _original(db: sqlite3.Connection, email) -> sqlite3.Row | None:
    """The message this email answers: by thread, or for live conversations by who sent it or their company."""
    for email_id in email.refers_to:
        if row := db.execute("SELECT * FROM messages WHERE direction = 'out' AND email_id = ?",
                             (email_id,)).fetchone():
            return row
    if email.bounce:
        return None
    return db.execute(
        "SELECT m.* FROM messages m JOIN sequences s ON s.id = m.sequence_id JOIN contacts p ON p.id = s.contact_id"
        " JOIN companies c ON c.id = s.company_id WHERE s.mode = 'live' AND (lower(p.email) = ? OR c.domain = ?)"
        " AND m.direction = 'out' AND m.channel = 'email' AND m.status = 'sent'"
        " ORDER BY lower(p.email) = ? DESC, m.id DESC LIMIT 1",
        (email.sender, email.sender.partition("@")[2], email.sender)).fetchone()


def send_approved(db: sqlite3.Connection, telegram: Telegram, campaign_id: str, business: Business,
                  campaign: Campaign, mailbox: Mailbox | None, inbox_read: bool) -> None:
    for row in db.execute(
        "SELECT m.id FROM messages m JOIN sequences s ON s.id = m.sequence_id WHERE s.campaign = ?"
        " AND m.status = 'approved' AND m.channel = 'email' ORDER BY m.step IS NOT NULL, m.id", (campaign_id,)
    ).fetchall():
        message = cards.load(db, row["id"])
        if message["mode"] == "live":
            if not (reason := _blocked(db, message, business, campaign, mailbox, inbox_read)):
                _send(db, telegram, message, campaign, mailbox, message["email"])
            elif reason != "wait":
                notify_once(db, telegram, f"⏸ Live emails for {campaign.name} are on hold: {reason}")
        else:
            address = test_address()
            if mailbox and address:
                _send(db, telegram, message, campaign, mailbox, address)
            else:
                rules.handled(db, message, "sent")
                _update_card(db, telegram, message["id"], campaign,
                             "🧪 Sent (shown here only). Reply to this message to answer as the lead.")


def _blocked(db: sqlite3.Connection, message: sqlite3.Row, business: Business, campaign: Campaign,
             mailbox: Mailbox | None, inbox_read: bool) -> str:
    """Why a live email can't go right now. Empty if it can; 'wait' if it only needs time."""
    if message["step"] is not None and message["sequence_status"] != "active":
        db.execute("UPDATE messages SET status = 'cancelled' WHERE id = ?", (message["id"],))
        return "wait"
    if trust.held(db, message["id"]):
        return "wait"
    if campaign.mode != "live":
        return "the campaign is set to test."
    if not mailbox:
        return f"no mailbox is set up for {business.name}."
    if not inbox_read:
        return "I can't read replies."
    if not message["email"]:
        return f"{message['company']} has no email address."
    if db.execute("SELECT 1 FROM opt_outs WHERE value IN (?, ?)",
                  (message["email"].lower(), message["domain"])).fetchone():
        rules.stop(db, message["sequence_id"], "opted out")
        return "wait"
    sent, bounces = db.execute(
        "SELECT COUNT(*), COUNT(DISTINCT CASE WHEN s.stop_reason = 'bounced' THEN s.id END) FROM messages m"
        " JOIN sequences s ON s.id = m.sequence_id WHERE s.mode = 'live' AND m.channel = 'email'"
        " AND m.direction = 'out' AND m.status = 'sent' AND m.handled_at > datetime('now', '-30 days')").fetchone()
    if bounces >= MIN_BOUNCES and bounces / sent > MAX_BOUNCE_RATE:
        return f"{bounces} of the last {sent} emails bounced."
    now = datetime.now()
    if message["step"] is not None and (now.weekday() not in WEEKDAYS or not SEND_FROM <= now.hour < SEND_UNTIL):
        return "wait"
    names = [name for name in config.campaign_ids() if config.load_campaign(name)[0].mailbox == business.mailbox]
    today, recent = db.execute(
        "SELECT COALESCE(SUM(date(m.handled_at, 'localtime') = date('now', 'localtime')), 0),"
        " COALESCE(SUM(m.handled_at > datetime('now', ?)), 0) FROM messages m JOIN sequences s ON s.id = m.sequence_id"
        f" WHERE s.mode = 'live' AND m.channel = 'email' AND m.status = 'sent' AND s.campaign IN ({','.join('?' * len(names))})",
        (f"-{MINUTES_BETWEEN_EMAILS} minutes", *names)).fetchone()
    return "wait" if recent or today >= business.daily_email_limit else ""


def _send(db: sqlite3.Connection, telegram: Telegram, message: sqlite3.Row, campaign: Campaign, mailbox: Mailbox,
          to: str) -> None:
    thread = [row["email_id"] for row in db.execute(
        "SELECT email_id FROM messages WHERE sequence_id = ? AND email_id IS NOT NULL AND channel = 'email'"
        " AND status IN ('sent', 'received') ORDER BY id", (message["sequence_id"],))]
    email_id = mailbox.new_id()
    # Marked before sending, so a crash can never lead to the same email going twice.
    if not db.execute("UPDATE messages SET status = 'sending', email_id = ? WHERE id = ? AND status = 'approved'",
                      (email_id, message["id"])).rowcount:
        return
    try:
        mailbox.send(to, message["subject"], message["body"], email_id, thread)
    except MailboxError as error:
        db.execute("UPDATE messages SET status = 'approved', email_id = NULL WHERE id = ?", (message["id"],))
        notify_once(db, telegram, f"⚠️ An email to {message['company']} wasn't sent, so I'll keep trying: {error}")
        return
    except AddressRefused:
        rules.bounced(db, message)
        db.execute("UPDATE messages SET status = 'cancelled' WHERE id = ?", (message["id"],))
        _update_card(db, telegram, message["id"], campaign, "📪 That address doesn't exist, so I've stopped.")
        return
    except SendUnclear:
        # `deliver` shows it, now or once Telegram can be reached.
        db.execute("UPDATE messages SET status = 'failed', telegram_message_id = NULL WHERE id = ?", (message["id"],))
        return
    rules.handled(db, message, "sent")
    where = "🧪 Emailed to you" if message["mode"] == "test" else f"📤 Sent to {to}"
    _update_card(db, telegram, message["id"], campaign, f"{where}, {datetime.now():%d %b %H:%M}")


def _update_card(db: sqlite3.Connection, telegram: Telegram, message_id: int, campaign: Campaign, note: str) -> None:
    message = cards.load(db, message_id)
    if message["telegram_message_id"]:
        telegram.edit(message["telegram_message_id"], cards.card(message, campaign, note))
    elif message["review_id"]:
        review.refresh(db, telegram, message["review_id"], config.load_campaign(message["campaign"])[0], campaign)


def notify_once(db: sqlite3.Connection, telegram: Telegram, text: str) -> None:
    """At most once a day for the same text, so a lasting problem doesn't flood Telegram."""
    key = f"notice:{text[:80]}"
    if get_state(db, key, "") != date.today().isoformat():
        telegram.send(text)
        set_state(db, key, date.today().isoformat())
