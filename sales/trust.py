"""Which live emails may go without asking. See core/trust.py for the levels.

Only approvals of real, live emails count. LinkedIn and phone steps are always done by hand, and
tests always ask. The practice test must have passed with today's instructions, or everything asks.
"""

import sqlite3

from core import agents, trust
from core.config import Campaign
from core.db import get_state
from core.telegram import Telegram
from sales import practice
from sales import sequence as rules

FIRST, FOLLOW_UP, ANSWER = "first emails", "follow-up emails", "answers to replies"
ACTIONS = (FIRST, FOLLOW_UP, ANSWER)
MINUTES_TO_STOP = 15
KIND = (f"CASE WHEN m.step IS NULL THEN '{ANSWER}' WHEN EXISTS (SELECT 1 FROM messages e WHERE e.sequence_id = m.sequence_id"
        " AND e.id < m.id AND e.direction = 'out' AND e.channel = 'email' AND e.status = 'sent')"
        f" THEN '{FOLLOW_UP}' ELSE '{FIRST}' END")


def apply(db: sqlite3.Connection, telegram: Telegram, agent: agents.Agent, campaign: Campaign) -> list[tuple[int, str]]:
    """Approve what this agent is trusted with. Returns those messages and their level."""
    if campaign.mode != "live":
        return []
    levels = {}
    for action in ACTIONS:
        streak, corrected = _streak(db, agent, action)
        if corrected and trust.level(db, agent.id, action) != "ask":
            trust.lower(db, agent.id, action)
            telegram.send(f"🤝 {agent.name}: you corrected one, so I'll ask first again for {action}.")
        else:
            trust.offer(db, telegram, agent, action, streak)
        levels[action] = trust.level(db, agent.id, action)
    if set(levels.values()) == {"ask"} or not practice.passed(db, agent.campaign):
        return []
    done = []
    # A mention of a time always needs a person, and so does anything made for one company.
    # Ones they have asked to see, edited or been shown already are theirs.
    for row in db.execute(
        f"SELECT m.*, {KIND} AS kind FROM messages m JOIN sequences s ON s.id = m.sequence_id"
        " JOIN companies c ON c.id = s.company_id WHERE s.campaign = ?"
        " AND (m.offer = '' OR m.offer != COALESCE(json_extract(c.made, '$.offer'), ''))"
        " AND s.mode = 'live' AND s.show_next = 0 AND m.agrees_time = 0 AND m.status = 'pending' AND m.channel = 'email'"
        " AND m.telegram_message_id IS NULL AND m.review_id IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM decisions d WHERE d.message_id = m.id) ORDER BY m.id", (agent.campaign,)).fetchall():
        if levels[row["kind"]] != "ask":
            rules.approve(db, row)
            db.execute("INSERT INTO decisions (message_id, action) VALUES (?, 'auto')", (row["id"],))
            done.append((row["id"], levels[row["kind"]]))
    return done


def held(db: sqlite3.Connection, message_id: int) -> bool:
    """Whether the owner still has time to stop one that nobody approved."""
    return db.execute("SELECT 1 FROM decisions WHERE message_id = ? AND action = 'auto' AND created_at > datetime('now', ?)",
                      (message_id, f"-{MINUTES_TO_STOP} minutes")).fetchone() is not None


def needs_practice(db: sqlite3.Connection, agent: agents.Agent) -> bool:
    """Trusted with something, but asking anyway because the instructions have changed."""
    return any(trust.level(db, agent.id, action) != "ask" for action in ACTIONS) and not practice.passed(db, agent.campaign)


def _streak(db: sqlite3.Connection, agent: agents.Agent, action: str) -> tuple[int, bool]:
    """Messages in a row that were fine as they were, newest first, and whether the newest was corrected."""
    rows = db.execute(
        "SELECT MAX(d.action IN ('edit', 'skip', 'stop')) AS corrected FROM decisions d JOIN messages m ON m.id = d.message_id"
        " JOIN sequences s ON s.id = m.sequence_id WHERE s.campaign = ? AND s.mode = 'live' AND m.channel = 'email'"
        f" AND d.created_at > ? AND {KIND} = ? GROUP BY m.id ORDER BY MAX(d.id) DESC LIMIT ?",
        (agent.campaign, trust.since(db, agent.id, action), action, trust.IN_A_ROW)).fetchall()
    streak = next((number for number, row in enumerate(rows) if row["corrected"]), len(rows))
    return streak, bool(rows and rows[0]["corrected"])
