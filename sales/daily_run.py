"""The morning run: find, research, draft, then send drafts to Telegram for approval.

    python -m sales.daily_run                      # normal run, once a day
    python -m sales.daily_run --force              # run again today
    python -m sales.daily_run --dry-run            # print drafts; separate database, no Telegram
    python -m sales.daily_run --source csv         # use data/leads.csv instead

No emails are sent. --dry-run still uses Claude and lead credits.
"""

import argparse
import fcntl
import logging
import sqlite3
import sys

from core import config
from core.db import connect, spent_today
from core.llm import LLM, ClaudeUnavailable, SpendCapReached
from core.telegram import Telegram, TelegramError
from integrations.leads import LeadSource, LeadSourceError, get_source
from sales.draft import buttons, format_draft, write_drafts
from sales.find import find_companies, waiting
from sales.research import research_companies

log = logging.getLogger("sales.daily_run")


def run(db: sqlite3.Connection, llm: LLM, source: LeadSource, campaign_id: str) -> str:
    """Find, research and draft. Returns a summary, including anything that stopped it early."""
    business, campaign = config.load_campaign(campaign_id)
    notes = []
    found = researched = drafted = 0
    try:
        found = find_companies(db, source, campaign_id, business, campaign)
    except LeadSourceError as error:
        notes.append(str(error))  # companies already waiting can still be researched
    try:
        researched = research_companies(db, llm, campaign_id, business, campaign,
                                        campaign.research_per_day)
    except (SpendCapReached, ClaudeUnavailable) as error:
        notes.append(str(error))
    try:
        # Still worth trying after a research stop: a draft may fit in what's left of the budget.
        drafted = write_drafts(db, llm, campaign_id, business, campaign)
    except (SpendCapReached, ClaudeUnavailable) as error:
        if str(error) not in notes:
            notes.append(str(error))
    summary = (f"{campaign.name}: {found} found, {researched} researched, {drafted} drafted. "
               f"{waiting(db, campaign_id)} waiting. ${spent_today(db):.2f} spent today.")
    return "\n".join([summary, *(f"⚠️ {note}" for note in notes)])


def deliver(db: sqlite3.Connection, telegram: Telegram) -> None:
    """Send every pending draft that hasn't reached Telegram, including from earlier runs."""
    for row in db.execute(
        "SELECT id FROM drafts WHERE status = 'pending' AND telegram_message_id IS NULL ORDER BY id"
    ).fetchall():
        message_id = telegram.send(format_draft(db, row["id"]), buttons(row["id"]))
        db.execute("UPDATE drafts SET telegram_message_id = ? WHERE id = ?", (message_id, row["id"]))


def already_ran_today(db: sqlite3.Connection, campaign_id: str) -> bool:
    return db.execute(
        "SELECT 1 FROM runs WHERE campaign = ? AND status = 'finished'"
        " AND date(started_at, 'localtime') = date('now', 'localtime')", (campaign_id,)
    ).fetchone() is not None


def main() -> int:
    parser = argparse.ArgumentParser(description="Find leads and draft emails for approval.")
    parser.add_argument("--campaign", default="gohire/franchise")
    parser.add_argument("--source", choices=["prospeo", "apollo", "csv"])
    parser.add_argument("--force", action="store_true", help="run even if it already ran today")
    parser.add_argument("--dry-run", action="store_true", help="print drafts, don't use Telegram")
    args = parser.parse_args()
    config.setup_logging()
    config.DATA_DIR.mkdir(exist_ok=True)

    with open(config.DATA_DIR / "daily_run.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info("Another run is in progress")
            return 0

        db = connect(config.DRY_RUN_DB_PATH if args.dry_run else config.DB_PATH)
        if not (args.force or args.dry_run) and already_ran_today(db, args.campaign):
            log.info("Already ran today; use --force to run again")
            return 0

        telegram = None if args.dry_run else Telegram.from_keychain()
        run_id = db.execute("INSERT INTO runs (campaign) VALUES (?)", (args.campaign,)).lastrowid
        try:
            _, campaign = config.load_campaign(args.campaign)
            source = get_source(args.source or campaign.lead_source)
            summary = run(db, LLM(db), source, args.campaign)
            log.info(summary)
            if telegram:
                deliver(db, telegram)
                telegram.send(summary)
            else:
                for row in db.execute("SELECT id FROM drafts ORDER BY id").fetchall():
                    print(f"\n{'=' * 60}\n{format_draft(db, row['id'])}")
        except Exception as error:
            log.exception("Run failed")
            _finish(db, run_id, "failed", str(error))
            if telegram:
                try:
                    telegram.send(f"⚠️ {args.campaign} run failed: {error}")
                except TelegramError:
                    log.exception("Could not report the failure")
            return 1
        _finish(db, run_id, "finished", summary)
        return 0


def _finish(db: sqlite3.Connection, run_id: int, status: str, summary: str) -> None:
    db.execute("UPDATE runs SET status = ?, summary = ?, finished_at = CURRENT_TIMESTAMP WHERE id = ?",
               (status, summary, run_id))


if __name__ == "__main__":
    sys.exit(main())
