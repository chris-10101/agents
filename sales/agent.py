"""The sales job, as core/agents.py runs it. Each sales agent looks after one campaign."""

import sqlite3

from core import agents, config
from core.db import run_lock
from core.llm import LLM
from core.telegram import Telegram
from sales import daily_run, outreach, practice
from sales.telegram import COMMANDS, check, handle
from tools.leads import get_source
from tools.people import ProspeoPeople

__all__ = ["COMMANDS", "TASKS", "check", "handle", "run", "waiting"]


def run(db: sqlite3.Connection, llm: LLM, telegram: Telegram, agent: agents.Agent) -> str:
    """The morning's work: find, research, start conversations and show what needs approving."""
    with run_lock(wait=True):  # the 15-minute check may be busy
        campaign = config.load_campaign(agent.campaign)[1]
        people = ProspeoPeople.from_secrets() if campaign.mode == "live" else None
        summary = daily_run.run(db, llm, get_source(campaign.lead_source), agent.campaign, people)
        outreach.tick(db, llm, telegram, morning=agent.campaign)
    return summary


TASKS = {"practice": practice.run}


def waiting(db: sqlite3.Connection) -> str:
    pending = db.execute("SELECT COUNT(*) FROM messages WHERE status = 'pending'").fetchone()[0]
    active = db.execute("SELECT COUNT(*) FROM sequences WHERE status = 'active'").fetchone()[0]
    if not pending and not active:
        return ""
    return (f"{pending} sales message{'s' if pending != 1 else ''} waiting for you."
            f" {active} conversation{'s' if active != 1 else ''} under way.")
