"""What each agent may do without asking first.

Every kind of action starts at "ask". After enough approvals in a row with no changes, the owner is
offered the next level. Only the owner raises a level. A single correction lowers it again.
"""

import sqlite3

from core import agents
from core.telegram import Telegram

LEVELS = ("ask", "tell", "auto")
MEANING = {"ask": "asks you first", "tell": "does it and tells you", "auto": "does it without telling you"}
IN_A_ROW = 30


def level(db: sqlite3.Connection, agent_id: str, action: str) -> str:
    row = db.execute("SELECT level FROM trust WHERE agent = ? AND action = ?", (agent_id, action)).fetchone()
    return row["level"] if row else "ask"


def since(db: sqlite3.Connection, agent_id: str, action: str) -> str:
    """When the count last started again."""
    row = db.execute("SELECT changed_at FROM trust WHERE agent = ? AND action = ?", (agent_id, action)).fetchone()
    return row["changed_at"] if row else ""


def offer(db: sqlite3.Connection, telegram: Telegram, agent: agents.Agent, action: str, streak: int) -> None:
    """Suggest the next level, once per streak."""
    now = level(db, agent.id, action)
    waiting = db.execute("SELECT offered FROM trust WHERE agent = ? AND action = ?", (agent.id, action)).fetchone()
    if streak < IN_A_ROW or now == LEVELS[-1] or (waiting and waiting["offered"]):
        return
    after = LEVELS[LEVELS.index(now) + 1]
    sent = telegram.send(
        f"🤝 {agent.name}: {action}\n\nThe last {streak} were fine as they were. From now on, should I do these"
        f" {'and tell you, with a few minutes to stop each one' if after == 'tell' else 'without telling you each time'}?"
        "\n\nLimits and opt-outs still apply, and if you correct one I'll go back to asking.",
        {"inline_keyboard": [[{"text": "✅ Yes", "callback_data": f"trust_yes:{after}"},
                              {"text": "Not yet", "callback_data": "trust_no:"}]]})
    _save(db, agent.id, action, now, sent, keep_count=True)


def lower(db: sqlite3.Connection, agent_id: str, action: str) -> None:
    _save(db, agent_id, action, "ask")


def button(db: sqlite3.Connection, telegram: Telegram, callback: dict) -> str:
    kind, _, wanted = callback["data"].partition(":")
    pressed = callback.get("message", {}).get("message_id")
    row = db.execute("SELECT * FROM trust WHERE offered = ?", (pressed,)).fetchone()
    if row is None:
        return "Already decided, or an older version"
    if kind == "trust_yes" and wanted in LEVELS:
        new = wanted
    elif kind == "trust_ask":
        new = "ask"
    else:
        new = row["level"]
    _save(db, row["agent"], row["action"], new)
    telegram.edit(pressed, f"{agents.load(row['agent']).name}: {row['action']}\n\nNow {MEANING[new]}.")
    return f"Now {MEANING[new]}"


def show(db: sqlite3.Connection, telegram: Telegram) -> None:
    raised = db.execute("SELECT * FROM trust WHERE level != 'ask' ORDER BY agent, action").fetchall()
    if not raised:
        telegram.send(f"Every agent asks you first. After {IN_A_ROW} live approvals in a row with no changes, I'll"
                      " offer to stop asking for that kind of message.")
    for row in raised:
        sent = telegram.send(f"{agents.load(row['agent']).name}: {row['action']}\n\nNow {MEANING[row['level']]}.",
                             {"inline_keyboard": [[{"text": "Ask me first again", "callback_data": "trust_ask:"}]]})
        _save(db, row["agent"], row["action"], row["level"], sent, keep_count=True)


def _save(db: sqlite3.Connection, agent_id: str, action: str, new: str, offered: int | None = None,
          keep_count: bool = False) -> None:
    db.execute("INSERT INTO trust (agent, action, level, offered, changed_at) VALUES (?, ?, ?, ?,"
               " CASE WHEN ? THEN '' ELSE CURRENT_TIMESTAMP END) ON CONFLICT (agent, action) DO UPDATE SET"
               " level = excluded.level, offered = excluded.offered,"
               " changed_at = CASE WHEN ? THEN changed_at ELSE excluded.changed_at END",
               (agent_id, action, new, offered, keep_count, keep_count))
