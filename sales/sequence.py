"""The rules of a conversation: what's next, when, and what stops it. No AI and no network here."""

import json
import re
import sqlite3

from core.config import Mode
from core.db import transaction

EXPLORE_EVERY = 5  # one lead in five tries something less used, so we keep learning
OPT_OUT = re.compile(
    r"\b(unsubscribe|opt[ -]?out|(stop|don'?t|do not|never) (e-?mail|contact|messag|writ)\w*"
    r"|(remove|take) (me|us) (from|off)|no more (e-?mails|messages))\b"
    r"|\A\W*(please )?(stop|remove( me| us)?)( please)?\W*(\n|\Z)", re.IGNORECASE)  # just "STOP"


def start(db: sqlite3.Connection, company: sqlite3.Row, mode: Mode, contact_id: int | None = None) -> int | None:
    """Begin a conversation with a company. None if there is nobody we may contact yet."""
    contact = db.execute(
        "SELECT * FROM contacts WHERE company_id = ? AND id NOT IN (SELECT contact_id FROM sequences WHERE mode = 'live')"
        " AND lower(COALESCE(email, '')) NOT IN (SELECT value FROM opt_outs) AND id = COALESCE(?, id)"
        " AND (? = 'test' OR email IS NOT NULL) ORDER BY email IS NULL, id LIMIT 1",
        (company["id"], contact_id, mode)).fetchone()
    if contact is None and mode == "live":
        return None
    with transaction(db):
        # In test mode nobody at the company is contacted, so a placeholder will do.
        contact_id = contact["id"] if contact else db.execute(
            "INSERT INTO contacts (company_id) VALUES (?)", (company["id"],)).lastrowid
        sequence_id = db.execute(
            "INSERT INTO sequences (company_id, contact_id, campaign, mode) VALUES (?, ?, ?, ?)",
            (company["id"], contact_id, company["campaign"], mode)).lastrowid
        db.execute("UPDATE companies SET status = 'drafted' WHERE id = ?", (company["id"],))
    return sequence_id


# A planned message that hasn't been dealt with. Answers to replies have no step number.
WAITING = ("SELECT 1 FROM messages m WHERE m.sequence_id = s.id AND m.direction = 'out'"
           " AND m.status IN ('pending', 'approved', 'sending', 'failed')")

# Whole days, so everything due today is ready for the morning's approvals.
TODAY = "date(s.next_due, 'localtime') <= date('now', 'localtime')"


def needing_plan(db: sqlite3.Connection, campaign_id: str) -> list[sqlite3.Row]:
    """New leads, leads who have just answered, and leads whose next message is due."""
    return db.execute(
        f"SELECT s.* FROM sequences s WHERE s.campaign = ? AND s.needs_plan = 1 AND s.outcome != 'won'"
        f" AND ((s.status = 'active' AND {TODAY}) OR s.status = 'replied')"
        f" AND NOT EXISTS ({WAITING} AND m.step IS NOT NULL)"
        " AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.sequence_id = s.id AND m.direction = 'in'"
        "                 AND m.intent IS NULL)"
        " ORDER BY s.status = 'active', s.next_due, s.id", (campaign_id,)).fetchall()


def due(db: sqlite3.Connection, campaign_id: str) -> list[sqlite3.Row]:
    """Conversations whose next message should be written now."""
    return db.execute(
        "SELECT s.* FROM sequences s WHERE s.campaign = ? AND s.status = 'active' AND s.needs_plan = 0"
        f" AND {TODAY} AND NOT EXISTS ({WAITING})"
        " ORDER BY s.next_due, s.id", (campaign_id,)).fetchall()


def needing_fresh_research(db: sqlite3.Connection, campaign_id: str, days: int) -> list[sqlite3.Row]:
    """Follow-ups due now at companies nobody has looked at for more than `days` days. Not made-up ones."""
    return db.execute(
        "SELECT s.* FROM sequences s JOIN companies c ON c.id = s.company_id WHERE s.campaign = ?"
        f" AND s.status = 'active' AND s.outcome != 'won' AND {TODAY} AND NOT EXISTS ({WAITING})"
        " AND EXISTS (SELECT 1 FROM messages m WHERE m.sequence_id = s.id AND m.direction = 'out' AND m.status = 'sent')"
        " AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.sequence_id = s.id AND m.direction = 'in' AND m.intent IS NULL)"
        " AND c.source != 'pretend' AND COALESCE(NULLIF(MAX(COALESCE(json_extract(c.research, '$.looked_again.on'), ''),"
        " COALESCE(json_extract(c.research, '$.findings[0].checked'), '')), ''), date(s.created_at)) < date('now', ?)"
        " ORDER BY s.next_due, s.id", (campaign_id, f"-{days} days")).fetchall()


def exploring(sequence: sqlite3.Row) -> bool:
    return sequence["id"] % EXPLORE_EVERY == 0


def postpone(db: sqlite3.Connection, sequence_id: int) -> None:
    db.execute("UPDATE sequences SET next_due = datetime('now', '+1 day') WHERE id = ?", (sequence_id,))


def plan_again(db: sqlite3.Connection, sequence_id: int) -> None:
    db.execute("UPDATE sequences SET needs_plan = 1 WHERE id = ? AND status = 'active'", (sequence_id,))


def save_plan(db: sqlite3.Connection, sequence: sqlite3.Row, plan: dict, angle: str) -> None:
    db.execute("UPDATE sequences SET plan = ?, needs_plan = 0, status = 'active', stop_reason = '',"
               " angle = CASE angle WHEN '' THEN ? ELSE angle END, next_due = datetime('now', ?) WHERE id = ?",
               (json.dumps(plan), angle, f"+{plan['steps'][0]['wait_days']} days", sequence["id"]))


def change_plan(db: sqlite3.Connection, sequence_id: int, note: str) -> bool:
    """Plan again with the owner's instruction. False if the conversation is over."""
    with transaction(db):
        if not db.execute(
            "UPDATE sequences SET needs_plan = 1, show_next = 1, plan_prompt_id = NULL, next_due = CURRENT_TIMESTAMP,"
            " plan_notes = trim(plan_notes || char(10) || ?) WHERE id = ? AND status IN ('active', 'replied')",
            (f"- {note}", sequence_id)).rowcount:
            return False
        db.execute("UPDATE messages SET status = 'cancelled' WHERE sequence_id = ? AND step IS NOT NULL"
                   " AND status IN ('pending', 'approved')", (sequence_id,))
    return True


def days_until_allowed(db: sqlite3.Connection, sequence: sqlite3.Row, gap: int) -> int:
    """How long to wait so messages are never closer together than `gap` days."""
    last = db.execute("SELECT direction, CAST(julianday(date('now', 'localtime'))"
                      " - julianday(date(handled_at, 'localtime')) + 0.1 AS INTEGER) AS days"
                      " FROM messages WHERE sequence_id = ? AND status IN ('sent', 'received')"
                      " ORDER BY id DESC LIMIT 1", (sequence["id"],)).fetchone()
    answering = db.execute("SELECT 1 FROM messages WHERE sequence_id = ? AND step IS NULL AND direction = 'out'"
                           " AND status IN ('pending', 'approved', 'sending', 'failed')", (sequence["id"],)).fetchone()
    if answering:  # our answer is about to go, so count from now
        return gap
    return max(0, gap - last["days"]) if last else 0


def approve(db: sqlite3.Connection, message: sqlite3.Row) -> None:
    """Emails wait for the next sending time. LinkedIn and phone steps have been done by hand."""
    if message["channel"] == "email":
        db.execute("UPDATE messages SET status = 'approved' WHERE id = ? AND status = 'pending'", (message["id"],))
    else:
        handled(db, message, "sent")


def handled(db: sqlite3.Connection, message: sqlite3.Row, status: str) -> None:
    """Record a message as sent or skipped, and set when the next one is due."""
    with transaction(db):
        db.execute("UPDATE messages SET status = ?, handled_at = CURRENT_TIMESTAMP WHERE id = ?",
                   (status, message["id"]))
        sequence = db.execute("SELECT * FROM sequences WHERE id = ?", (message["sequence_id"],)).fetchone()
        plan = json.loads(sequence["plan"])
        planned = message["step"] is not None
        if planned and plan:
            plan["steps"] = plan["steps"][1:]
        if planned and plan and not plan["steps"] and sequence["status"] == "active":
            _close(db, sequence["id"], "finished", "no reply")
        # Conversations from before plans have none, so the first is made after a short gap.
        wait = plan["steps"][0]["wait_days"] if plan.get("steps") else 3
        # Looked at again when it's due, since they haven't answered. Counted from now, so a late
        # run never bunches messages together.
        db.execute("UPDATE sequences SET plan = ?, next_step = next_step + ?,"
                   " needs_plan = CASE status WHEN 'active' THEN 1 ELSE needs_plan END,"
                   " next_due = datetime('now', ?) WHERE id = ?",
                   (json.dumps(plan), planned, f"+{wait} days", sequence["id"]))


def finish(db: sqlite3.Connection, sequence_id: int, reason: str) -> None:
    db.execute("UPDATE sequences SET status = 'finished', stop_reason = ?, needs_plan = 0 WHERE id = ?",
               (reason, sequence_id))


def hand_over(db: sqlite3.Connection, sequence_id: int) -> None:
    """The owner takes it from here. It stays open, so nobody else there is contacted."""
    db.execute("UPDATE sequences SET status = 'replied', stop_reason = 'with you', plan = '{}', needs_plan = 0"
               " WHERE id = ?", (sequence_id,))


def refer(db: sqlite3.Connection, reply: sqlite3.Row, name: str, email: str) -> int | None:
    """They named someone better to ask, so close this conversation and begin one with their colleague."""
    old = db.execute("SELECT s.*, p.name AS person, c.domain FROM sequences s JOIN contacts p ON p.id = s.contact_id"
                     " JOIN companies c ON c.id = s.company_id WHERE s.id = ?", (reply["sequence_id"],)).fetchone()
    email, live = email.strip().lower(), old["mode"] == "live"
    if live:
        # Only an address they really wrote, at their own company. Anything else needs a person.
        ours = (old["domain"], *(row[0] for row in db.execute(
            "SELECT substr(email, instr(email, '@') + 1) FROM contacts WHERE id = ?", (old["contact_id"],))))
        if email not in reply["body"].lower() or email.partition("@")[2] not in ours or "@" not in email:
            return None
        if db.execute("SELECT 1 FROM contacts WHERE lower(email) = ? UNION SELECT 1 FROM opt_outs WHERE value = ?",
                      (email, email)).fetchone():
            return None
    elif not name.strip():
        return None
    finish(db, old["id"], "passed on")
    contact_id = db.execute(
        "INSERT INTO contacts (company_id, name, email, source, referred_by) VALUES (?, ?, ?, ?, ?)",
        (old["company_id"], name.strip() or None, email if live else None,
         f"{old['person'] or 'A colleague'} suggested them", old["person"] or "A colleague")).lastrowid
    company = db.execute("SELECT * FROM companies WHERE id = ?", (old["company_id"],)).fetchone()
    return start(db, company, old["mode"], contact_id)


def stop(db: sqlite3.Connection, sequence_id: int, reason: str) -> None:
    with transaction(db):
        _close(db, sequence_id, "stopped", reason)


def _close(db: sqlite3.Connection, sequence_id: int, status: str, reason: str) -> None:
    # 'failed' too: they answered or we stopped, so it must not be sent again.
    db.execute("UPDATE messages SET status = 'cancelled' WHERE sequence_id = ?"
               " AND status IN ('pending', 'approved', 'failed')",
               (sequence_id,))
    db.execute("UPDATE sequences SET status = ?, stop_reason = ? WHERE id = ?", (status, reason, sequence_id))


def receive(db: sqlite3.Connection, sent: sqlite3.Row, text: str, email_id: str | None = None,
            subject: str = "", automatic: bool = False) -> int | None:
    """Save a reply and stop everything else at once, before any AI reads it. None if already saved."""
    if email_id and db.execute("SELECT 1 FROM messages WHERE email_id = ?", (email_id,)).fetchone():
        return None
    sequence = db.execute("SELECT * FROM sequences WHERE id = ?", (sent["sequence_id"],)).fetchone()
    # An unsubscribe link or button often sends an email with only a subject.
    fresh_subject = "" if re.match(r"\s*(re|fwd?)\s*:", subject, re.IGNORECASE) else subject
    intent = "opt_out" if OPT_OUT.search(f"{text}\n{fresh_subject}") and not automatic else "out_of_office" if automatic else None
    with transaction(db):
        reply_id = db.execute(
            "INSERT INTO messages (sequence_id, direction, channel, subject, body, status, email_id, reply_to,"
            " intent, handled_at) VALUES (?, 'in', ?, ?, ?, 'received', ?, ?, ?, CURRENT_TIMESTAMP)",
            (sequence["id"], sent["channel"], subject, text, email_id, sent["id"], intent)).lastrowid
        colleague = db.execute("SELECT 1 FROM sequences WHERE company_id = ? AND id != ?"
                               " AND status IN ('active', 'replied')", (sequence["company_id"], sequence["id"])).fetchone()
        if sequence["status"] != "stopped" and not colleague:  # one open conversation per company
            _close(db, sequence["id"], "replied", "replied")
            db.execute("UPDATE sequences SET needs_plan = 1 WHERE id = ?", (sequence["id"],))
    if intent:
        apply_intent(db, reply_id, intent)
    return reply_id


def apply_intent(db: sqlite3.Connection, reply_id: int, intent: str) -> None:
    """Act on what a reply means."""
    row = db.execute(
        "SELECT s.*, c.domain, p.email FROM messages m JOIN sequences s ON s.id = m.sequence_id"
        " JOIN companies c ON c.id = s.company_id JOIN contacts p ON p.id = s.contact_id WHERE m.id = ?",
        (reply_id,)).fetchone()
    with transaction(db):
        db.execute("UPDATE messages SET intent = ? WHERE id = ?", (intent, reply_id))
        if intent == "opt_out":
            _close(db, row["id"], "stopped", "opted out")
            set_outcome(db, row["id"], "not_interested")
            if row["mode"] == "live":  # a test must never block a real company
                _block(db, [value for value in (row["email"], row["domain"]) if value])
        elif intent == "out_of_office" and row["status"] == "replied" and row["outcome"] == "":
            others = db.execute("SELECT 1 FROM messages WHERE sequence_id = ? AND direction = 'in'"
                                " AND COALESCE(intent, '') != 'out_of_office'", (row["id"],)).fetchone()
            if not others:  # an auto-reply isn't an answer, so carry on in a week
                db.execute("UPDATE sequences SET status = 'active', stop_reason = '',"
                           " next_due = datetime('now', '+7 days') WHERE id = ?", (row["id"],))
        elif intent == "interested" and row["outcome"] != "won":
            set_outcome(db, row["id"], "interested")
        elif intent == "not_interested" and row["outcome"] != "won":
            _close(db, row["id"], "stopped", "not interested")
            set_outcome(db, row["id"], "not_interested")


def block(db: sqlite3.Connection, values: list[str]) -> list[str]:
    """Never contact these emails or domains again. Returns the companies this stopped."""
    with transaction(db):
        return _block(db, values)


def _block(db: sqlite3.Connection, values: list[str]) -> list[str]:
    stopped = []
    for value in values:
        value = value.strip().lower()
        db.execute("INSERT INTO opt_outs (value, reason) VALUES (?, 'asked us to stop')"
                   " ON CONFLICT (value) DO NOTHING", (value,))
        for row in db.execute(
            "SELECT s.id, c.name FROM sequences s JOIN companies c ON c.id = s.company_id JOIN contacts p"
            " ON p.id = s.contact_id WHERE s.mode = 'live' AND s.stop_reason != 'opted out'"
            " AND (c.domain = ? OR lower(p.email) = ? OR lower(substr(p.email, instr(p.email, '@') + 1)) = ?)", (value, value, value)
        ).fetchall():
            _close(db, row["id"], "stopped", "opted out")
            stopped.append(row["name"])
    return stopped


def win(db: sqlite3.Connection, sequence_id: int) -> None:
    """They said yes, so nothing more is sent automatically."""
    with transaction(db):
        finish(db, sequence_id, "won")
        set_outcome(db, sequence_id, "won")
        # An answer to what they said can still go.
        db.execute("UPDATE messages SET status = 'cancelled' WHERE sequence_id = ? AND step IS NOT NULL"
                   " AND status IN ('pending', 'approved', 'failed')", (sequence_id,))


def set_outcome(db: sqlite3.Connection, sequence_id: int, outcome: str) -> None:
    db.execute("UPDATE sequences SET outcome = ? WHERE id = ?", (outcome, sequence_id))


def bounced(db: sqlite3.Connection, sent: sqlite3.Row) -> None:
    """The address doesn't work. Stop, and never use it again."""
    with transaction(db):
        _close(db, sent["sequence_id"], "stopped", "bounced")
        db.execute("UPDATE contacts SET email = NULL WHERE id ="
                   " (SELECT contact_id FROM sequences WHERE id = ? AND mode = 'live')", (sent["sequence_id"],))


def end_tests(db: sqlite3.Connection, campaign_id: str) -> int:
    """When a campaign goes live, end its tests and free those companies for a real approach."""
    rows = db.execute("SELECT s.* FROM sequences s JOIN companies c ON c.id = s.company_id WHERE s.campaign = ?"
                      " AND s.mode = 'test' AND s.stop_reason != 'test over' AND c.source != 'pretend'",
                      (campaign_id,)).fetchall()
    for row in rows:
        with transaction(db):
            _close(db, row["id"], "stopped", "test over")
            db.execute("UPDATE companies SET status = 'researched' WHERE id = ? AND status = 'drafted'",
                       (row["company_id"],))
    return len(rows)
