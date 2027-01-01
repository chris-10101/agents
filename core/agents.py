"""The list of agents: one small file each in agents/.

An agent's `job` is a folder with an agent.py, such as sales/agent.py, which provides:

    run(db, llm, telegram, agent) -> str     the scheduled work. Returns a one-line summary
    TASKS                                    other work that can be asked for, by name, called the same way
    check(db, telegram) -> bool              quick work every 15 minutes, for all its agents. False if busy
    handle(db, telegram, update) -> bool     a Telegram message or button. False if it isn't for this job
    waiting(db) -> str                       what is waiting for the owner, or empty
    COMMANDS                                 help text for its Telegram commands
"""

import importlib
import sqlite3
from datetime import time
from types import ModuleType
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from core import config
from core.db import get_state, set_state
from tools.for_claude import ToolName

AGENTS_DIR = config.ROOT / "agents"
Day = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAYS: tuple[Day, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class Agent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    job: str = Field(pattern=r"^[a-z_]+$")
    campaign: str = ""  # sales agents only
    days: list[Day] = Field(default=list(DAYS[:5]), min_length=1)
    at: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")  # the Mac's local time
    daily_budget_usd: float = Field(gt=0)
    tools: list[ToolName] = []  # what Claude may call itself. See tools/for_claude.py
    enabled: bool = True  # /pause and /resume in Telegram override this

    @property
    def time(self) -> time:
        return time.fromisoformat(self.at)


def load_all() -> list[Agent]:
    return [Agent(id=path.stem, **yaml.safe_load(path.read_text())) for path in sorted(AGENTS_DIR.glob("*.yaml"))]


def load(agent_id: str) -> Agent:
    for agent in load_all():
        if agent.id == agent_id:
            return agent
    raise ValueError(f"There is no agent called {agent_id}")


def for_campaign(campaign_id: str) -> Agent | None:
    return next((agent for agent in load_all() if agent.campaign == campaign_id), None)


def active(db: sqlite3.Connection, agent: Agent | None) -> bool:
    return agent is not None and get_state(db, f"switch:{agent.id}", "on" if agent.enabled else "off") == "on"


def switch(db: sqlite3.Connection, agent: Agent, on: bool) -> None:
    set_state(db, f"switch:{agent.id}", "on" if on else "off")


def job(name: str) -> ModuleType:
    return importlib.import_module(f"{name}.agent")


def jobs() -> list[ModuleType]:
    return [job(name) for name in sorted({agent.job for agent in load_all()})]
