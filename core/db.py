"""SQLite storage. Timestamps are UTC; "today" means the Mac's local day."""

import fcntl
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from core import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY,
    domain TEXT NOT NULL UNIQUE,           -- shared by all campaigns, so nobody is pitched twice
    name TEXT NOT NULL,
    campaign TEXT NOT NULL,
    source TEXT NOT NULL,
    sector TEXT NOT NULL DEFAULT '',
    details TEXT NOT NULL DEFAULT '{}',    -- JSON from the lead source
    status TEXT NOT NULL DEFAULT 'new'
        CHECK (status IN ('new', 'researched', 'drafted', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    score INTEGER,
    research TEXT,                         -- JSON
    made TEXT,                             -- JSON: what we made for them (sales/make.py). NULL until tried
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES companies(id),
    name TEXT,
    role TEXT,
    email TEXT UNIQUE,
    linkedin_url TEXT,
    source TEXT NOT NULL DEFAULT '',       -- where we got their details, in case they ask
    referred_by TEXT NOT NULL DEFAULT '',  -- the colleague who suggested them
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS sequences (    -- one person's conversation, across every channel
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES companies(id),
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    campaign TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('test', 'live')),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'replied', 'stopped', 'finished')),
    stop_reason TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT ''
        CHECK (outcome IN ('', 'interested', 'not_interested', 'won')),
    angle TEXT NOT NULL DEFAULT '',        -- the first message's angle, to compare results
    plan TEXT NOT NULL DEFAULT '{}',       -- JSON: why, and the steps still to come
    plan_notes TEXT NOT NULL DEFAULT '',   -- what the owner asked to change
    plan_prompt_id INTEGER,                -- the Telegram message asking for that
    needs_plan INTEGER NOT NULL DEFAULT 1, -- 1 when Claude should look at the plan again
    show_next INTEGER NOT NULL DEFAULT 0,  -- 1 to show the next message at once, not in a group
    skipped_days INTEGER NOT NULL DEFAULT 0,  -- days a test has jumped ahead
    next_step INTEGER NOT NULL DEFAULT 0,  -- how many planned messages have been dealt with
    next_due TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
-- Never two people at one company at the same time.
CREATE UNIQUE INDEX IF NOT EXISTS one_open_sequence ON sequences (company_id)
    WHERE status IN ('active', 'replied');
CREATE TABLE IF NOT EXISTS reviews (      -- a group of messages shown together for approval
    id INTEGER PRIMARY KEY,
    telegram_message_id INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    sequence_id INTEGER NOT NULL REFERENCES sequences(id),
    direction TEXT NOT NULL CHECK (direction IN ('out', 'in')),
    channel TEXT NOT NULL CHECK (channel IN ('email', 'linkedin_invite', 'linkedin_message', 'phone')),
    step INTEGER,                          -- NULL for incoming messages and our answers to them
    offer TEXT NOT NULL DEFAULT '',        -- the campaign offer it made, to compare results
    subject TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    original_subject TEXT NOT NULL DEFAULT '',  -- as the AI wrote it, to learn from edits
    original_body TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN
        ('pending', 'approved', 'sending', 'sent', 'skipped', 'cancelled', 'failed', 'received')),
    email_id TEXT UNIQUE,                  -- the email's Message-ID header
    reply_to INTEGER REFERENCES messages(id),
    intent TEXT,                           -- incoming only; NULL until read by Claude
    telegram_message_id INTEGER,           -- its own Telegram message; NULL until delivered, or if only in a group
    review_id INTEGER REFERENCES reviews(id),  -- the group it was shown in
    edit_prompt_id INTEGER,
    handled_at TEXT,                       -- when sent, skipped or received
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS one_message_per_step ON messages (sequence_id, step)
    WHERE step IS NOT NULL AND status != 'cancelled';
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL REFERENCES messages(id),
    action TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS changes (     -- what the weekly message suggested, and the owner's decision
    id INTEGER PRIMARY KEY,
    campaign TEXT NOT NULL,
    instruction TEXT NOT NULL,             -- given to Claude with every plan and message while active
    why TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'suggested' CHECK (status IN ('suggested', 'active', 'declined', 'off')),
    telegram_message_id INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS opt_outs (
    value TEXT PRIMARY KEY,                -- lower-case email or domain, for every business
    reason TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS trust (       -- what an agent may do without asking; no row means it asks
    agent TEXT NOT NULL,
    action TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'ask' CHECK (level IN ('ask', 'tell', 'auto')),
    offered INTEGER,                       -- the Telegram message with its buttons
    changed_at TEXT NOT NULL DEFAULT '',   -- only decisions after this count towards the next level
    PRIMARY KEY (agent, action)
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    agent TEXT NOT NULL DEFAULT '',
    task TEXT NOT NULL DEFAULT 'daily',
    campaign TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    summary TEXT,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS costs (
    id INTEGER PRIMARY KEY,
    agent TEXT NOT NULL DEFAULT '',
    purpose TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    usd REAL NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Columns added since the first version, for databases made before them.
ADDED = [
    ("contacts", "linkedin_url", "TEXT"),
    ("contacts", "source", "TEXT NOT NULL DEFAULT ''"),
    ("contacts", "referred_by", "TEXT NOT NULL DEFAULT ''"),
    ("sequences", "plan", "TEXT NOT NULL DEFAULT '{}'"),
    ("sequences", "plan_notes", "TEXT NOT NULL DEFAULT ''"),
    ("sequences", "plan_prompt_id", "INTEGER"),
    ("sequences", "needs_plan", "INTEGER NOT NULL DEFAULT 1"),
    ("sequences", "skipped_days", "INTEGER NOT NULL DEFAULT 0"),
    ("companies", "made", "TEXT"),
    ("messages", "offer", "TEXT NOT NULL DEFAULT ''"),
    ("messages", "review_id", "INTEGER REFERENCES reviews(id)"),
    ("messages", "agrees_time", "INTEGER NOT NULL DEFAULT 0"),  # it mentions a time, so a person must check it
    ("sequences", "show_next", "INTEGER NOT NULL DEFAULT 0"),
    ("runs", "agent", "TEXT NOT NULL DEFAULT ''"),
    ("runs", "task", "TEXT NOT NULL DEFAULT 'daily'"),
    ("costs", "agent", "TEXT NOT NULL DEFAULT ''"),
]


def connect(path: Path | str) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    # Autocommit: every statement is saved at once, so a crash loses nothing finished.
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA foreign_keys = ON")
    if _columns(db, "drafts"):
        _replace_drafts(db)
    db.executescript(SCHEMA)
    for table, name, kind in ADDED:
        if name not in _columns(db, table):
            try:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
            except sqlite3.OperationalError:
                if name not in _columns(db, table):  # else another process added it at the same moment
                    raise
    return db


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}


def _replace_drafts(db: sqlite3.Connection) -> None:
    """Databases from before sequences had one draft per company. Keep each as a first message."""
    angle = "angle" if "angle" in _columns(db, "drafts") else "''"
    try:
        # BEGIN sits inside the script because executescript commits anything already open.
        db.executescript(f"""BEGIN IMMEDIATE;
            ALTER TABLE decisions RENAME TO old_decisions;
            {SCHEMA}
            INSERT INTO contacts (id, company_id) SELECT id, company_id FROM drafts;
            INSERT INTO sequences (id, company_id, contact_id, campaign, mode, angle, status, stop_reason)
                SELECT id, company_id, id, campaign, 'test', {angle},
                       CASE status WHEN 'rejected' THEN 'stopped' ELSE 'active' END,
                       CASE status WHEN 'rejected' THEN 'rejected' ELSE '' END FROM drafts;
            INSERT INTO messages (id, sequence_id, direction, channel, step, subject, body, original_subject,
                                  original_body, status, telegram_message_id, created_at)
                SELECT id, id, 'out', 'email', 0, subject, replace(body, '{{first_name}}', 'there'),
                       original_subject, original_body,
                       CASE status WHEN 'rejected' THEN 'cancelled' ELSE 'pending' END,
                       -- Approved ones lost their buttons, so show those again.
                       CASE status WHEN 'approved' THEN NULL ELSE telegram_message_id END, created_at FROM drafts;
            INSERT INTO decisions (message_id, action, created_at)
                SELECT draft_id, action, created_at FROM old_decisions;
            DROP TABLE old_decisions;
            DROP TABLE drafts;
            COMMIT;""")
    except sqlite3.Error:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


@contextmanager
def transaction(db: sqlite3.Connection) -> Iterator[None]:
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")


@contextmanager
def run_lock(wait: bool) -> Iterator[bool]:
    """One run at a time, across processes. Yields False if another is busy and we aren't waiting."""
    config.DATA_DIR.mkdir(exist_ok=True)
    with open(config.DATA_DIR / "run.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def get_state(db: sqlite3.Connection, key: str, default: str) -> str:
    row = db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_state(db: sqlite3.Connection, key: str, value: str) -> None:
    db.execute(
        "INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def spent_today(db: sqlite3.Connection, agent_id: str | None = None) -> float:
    """By one agent, or by all of them."""
    return db.execute(
        "SELECT COALESCE(SUM(usd), 0) FROM costs"
        " WHERE date(created_at, 'localtime') = date('now', 'localtime') AND agent = COALESCE(?, agent)", (agent_id,)
    ).fetchone()[0]
