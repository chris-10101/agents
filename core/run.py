"""Runs one agent once, in its own process.

    python -m core.run gohire-franchise             # its daily work, now
    python -m core.run gohire-franchise practice    # another of its tasks
"""

import argparse
import logging
import sys

from core import agents, config
from core.db import connect
from core.llm import LLM
from core.telegram import Telegram

log = logging.getLogger("core.run")
DAILY = "daily"


def run(db, llm: LLM, telegram: Telegram, agent: agents.Agent, task: str = DAILY) -> bool:
    """Do the work and record how it went. Returns whether it finished."""
    job = agents.job(agent.job)
    work = job.run if task == DAILY else job.TASKS[task]
    run_id = db.execute("INSERT INTO runs (agent, task, campaign) VALUES (?, ?, ?)",
                        (agent.id, task, agent.campaign)).lastrowid
    try:
        status, summary = "finished", work(db, llm.for_agent(agent), telegram, agent)
    except Exception as error:
        if db.in_transaction:
            db.execute("ROLLBACK")
        log.exception("%s failed", agent.id)
        status, summary = "failed", f"{type(error).__name__}: {error}"
    db.execute("UPDATE runs SET status = ?, summary = ?, finished_at = CURRENT_TIMESTAMP WHERE id = ?",
               (status, summary, run_id))
    log.info("%s %s %s: %s", agent.id, task, status, summary)
    return status == "finished"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one agent now.")
    parser.add_argument("agent", choices=[agent.id for agent in agents.load_all()])
    parser.add_argument("task", nargs="?", default=DAILY)
    args = parser.parse_args()
    agent = agents.load(args.agent)
    if args.task != DAILY and args.task not in agents.job(agent.job).TASKS:
        parser.error(f"{agent.id} has no task called {args.task}")
    config.setup_logging()
    db = connect(config.DB_PATH)
    return 0 if run(db, LLM(db), Telegram.from_secrets(), agent, args.task) else 1


if __name__ == "__main__":
    sys.exit(main())
