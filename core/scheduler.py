"""Decides which agent runs when, and tells the owner when something goes wrong.

Agents run one at a time, each in its own process, so one that crashes or hangs can't stop the rest.
A run missed while the Mac was asleep happens later the same day.
"""

import logging
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timedelta

from core import agents, config
from core.agents import DAYS, Agent
from core.db import get_state, set_state, spent_today
from core.run import DAILY
from core.telegram import Telegram, TelegramError

log = logging.getLogger(__name__)
TRIES = 3
RETRY_AFTER = timedelta(minutes=15)
TIME_LIMIT = timedelta(minutes=45)
AWAY = timedelta(hours=2)            # a gap worth mentioning
SUMMARY_FROM, SUMMARY_BY = 8, 10     # hours. In between, wait for the morning's runs to finish


def start_process(agent: Agent, task: str) -> subprocess.Popen:
    with open(config.DATA_DIR / "logs" / f"{agent.id}.log", "a") as output:
        return subprocess.Popen([sys.executable, "-m", "core.run", agent.id, task], cwd=config.ROOT,
                                stdout=output, stderr=output)


class Scheduler:
    def __init__(self, db: sqlite3.Connection, telegram: Telegram,
                 start: Callable[[Agent, str], subprocess.Popen] = start_process):
        self.db, self.telegram, self._start = db, telegram, start
        self._child: tuple[subprocess.Popen, Agent, str, datetime] | None = None
        self._unsent: list[str] = []
        # Nothing of ours can be running yet, so these were cut off.
        db.execute("UPDATE runs SET status = 'failed', summary = 'It was interrupted',"
                   " finished_at = CURRENT_TIMESTAMP WHERE status = 'running' AND agent != ''")

    def step(self, now: datetime | None = None) -> None:
        now = now or datetime.now()
        self._heartbeat(now)
        if self._child:
            self._watch(now)
        if not self._child:
            self._start_next(now)
        self._morning_summary(now)
        self.tell()

    def stop(self) -> None:
        if self._child:
            self._child[0].terminate()

    def _start_next(self, now: datetime) -> None:
        everyone = agents.load_all()
        for agent in everyone:
            if task := get_state(self.db, f"run_now:{agent.id}", ""):
                self._launch(agent, task, now)
                self.db.execute("DELETE FROM state WHERE key = ?", (f"run_now:{agent.id}",))
                return
        for agent in sorted(everyone, key=lambda agent: agent.at):
            if self.due(agent, now):
                self._launch(agent, DAILY, now)
                return

    def _launch(self, agent: Agent, task: str, now: datetime) -> None:
        log.info("Starting %s %s", agent.id, task)
        self._child = self._start(agent, task), agent, task, now

    def due(self, agent: Agent, now: datetime) -> bool:
        if not agents.active(self.db, agent) or DAYS[now.weekday()] not in agent.days or now.time() < agent.time:
            return False
        # A new agent, or one just switched on, waits for its next proper time.
        since = datetime.fromisoformat(self._since(agent, now))
        if since > datetime.combine(now.date(), agent.time):
            return False
        runs = self._runs_today(agent, now)
        if any(run["status"] != "failed" for run in runs) or len(runs) >= TRIES:
            return False
        return not runs or now - datetime.fromisoformat(runs[-1]["ended"]) >= RETRY_AFTER

    def _since(self, agent: Agent, now: datetime) -> str:
        key, on = f"on_since:{agent.id}", agents.active(self.db, agent)
        saved = get_state(self.db, key, "")
        if not on or not saved:
            saved = now.isoformat() if on else ""
            set_state(self.db, key, saved)
        return saved

    def _runs_today(self, agent: Agent, now: datetime) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT status, summary, datetime(COALESCE(finished_at, started_at), 'localtime') AS ended FROM runs"
            " WHERE agent = ? AND task = ? AND date(started_at, 'localtime') = ? ORDER BY id",
            (agent.id, DAILY, now.date().isoformat())).fetchall()

    def _watch(self, now: datetime) -> None:
        process, agent, task, started = self._child
        code = process.poll()
        if code is None and now - started < TIME_LIMIT:
            return
        if code is None:
            process.kill()
            process.wait()
        # It normally records this itself, unless it was stopped or never got going.
        reason = "It took too long, so I stopped it" if code is None else "It stopped unexpectedly"
        row = self.db.execute("UPDATE runs SET status = 'failed', summary = ?, finished_at = CURRENT_TIMESTAMP"
                              " WHERE agent = ? AND status = 'running' RETURNING summary", (reason, agent.id)).fetchall()
        self._child = None
        if code == 0:
            return
        if not row and not self.db.execute("SELECT 1 FROM runs WHERE agent = ? AND task = ? AND status = 'failed' AND"
                                           " datetime(started_at, 'localtime') >= datetime(?, '-5 seconds')",
                                           (agent.id, task, started.isoformat(sep=" "))).fetchone():
            self.db.execute("INSERT INTO runs (agent, task, campaign, status, summary, finished_at)"
                            " VALUES (?, ?, ?, 'failed', 'It could not start', CURRENT_TIMESTAMP)",
                            (agent.id, task, agent.campaign))
        summary = self.db.execute("SELECT summary FROM runs WHERE agent = ? ORDER BY id DESC LIMIT 1",
                                  (agent.id,)).fetchone()["summary"]
        tries = len(self._runs_today(agent, now))
        if task != DAILY:
            self._unsent.append(f"⚠️ {agent.name}: {task} failed. {summary}")
        elif tries >= TRIES:
            self._unsent.append(f"⚠️ {agent.name} failed {tries} times today, so I've stopped trying until its next"
                                f" day. {summary}\nTo try again sooner: /run {agent.id}")

    def _heartbeat(self, now: datetime) -> None:
        last = get_state(self.db, "heartbeat", "")
        if last and now - datetime.fromisoformat(last) > AWAY:
            self._unsent.append(f"💤 I was off from {datetime.fromisoformat(last):%a %H:%M} to {now:%a %H:%M}."
                                " I'm catching up on anything missed today.")
        set_state(self.db, "heartbeat", now.isoformat())

    def _morning_summary(self, now: datetime) -> None:
        if now.hour < SUMMARY_FROM or get_state(self.db, "summary", "") == now.date().isoformat():
            return
        everyone = agents.load_all()
        if now.hour < SUMMARY_BY and (self._child or any(self.due(agent, now) for agent in everyone)):
            return
        lines = []
        for agent in everyone:
            if runs := self._runs_today(agent, now):
                mark = {"finished": "✅", "running": "⏳"}.get(runs[-1]["status"], "⚠️")
                lines.append(f"{mark} {agent.name}\n{runs[-1]['summary'] or 'Still running'}")
        if lines:
            waiting = [text for job in agents.jobs() if (text := job.waiting(self.db))]
            self._unsent.append("\n\n".join(["☀️ This morning", *lines, *waiting,
                                             f"${spent_today(self.db):.2f} of ${config.DAILY_SPEND_CAP_USD:.2f} spent today."]))
            set_state(self.db, "summary", now.date().isoformat())

    def tell(self, text: str = "") -> None:
        """Messages are kept until they arrive, so a problem isn't lost because the internet was down."""
        if text:
            self._unsent.append(text)
        while self._unsent:
            try:
                self.telegram.send(self._unsent[0])
            except TelegramError as error:
                log.warning("%s", error)
                return
            self._unsent.pop(0)
