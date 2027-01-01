"""The one program that is always on: Telegram, the schedule and each job's 15-minute check.

    python -m core.service
    python -m core.service --whoami     # find your Telegram user ID during setup
"""

import argparse
import fcntl
import logging
import signal
import sqlite3
import sys
import time

from core import agents, config, trust
from core.db import connect, get_state, set_state, spent_today
from core.run import DAILY
from core.scheduler import Scheduler
from core.secrets import get_secret
from core.telegram import Telegram, TelegramError

log = logging.getLogger("core.service")
CHECK_EVERY = 15 * 60  # seconds
WAIT = 25              # seconds to wait for Telegram, so the schedule is looked at about twice a minute
HELP = """/agents - every agent, when it runs and how it's doing
/run name - run one now
/pause name - stop one (replies are still read and opt-outs obeyed)
/resume name - start it again
/trust - what each agent may do without asking
/status - what's waiting and today's spending"""


def handle(db: sqlite3.Connection, telegram: Telegram, update: dict) -> None:
    callback, message = update.get("callback_query"), update.get("message") or {}
    sender = (callback or message).get("from", {}).get("id")
    if sender != telegram.owner_id or (not callback and message.get("chat", {}).get("type") != "private"):
        return
    if callback and callback.get("data", "").startswith("trust_"):
        note = trust.button(db, telegram, callback)
        telegram.call("answerCallbackQuery", callback_query_id=callback["id"], text=note)
        return
    text = (message.get("text") or "").strip()
    if text.startswith("/") and "reply_to_message" not in message and _command(db, telegram, *text.split(maxsplit=1)):
        return
    if not any([job.handle(db, telegram, update) for job in agents.jobs()]) and not callback:
        telegram.send("\n\n".join([HELP, *(job.COMMANDS for job in agents.jobs())]))


def _command(db: sqlite3.Connection, telegram: Telegram, command: str, argument: str = "") -> bool:
    command = command.partition("@")[0].lower()
    if command == "/agents":
        telegram.send("\n\n".join(_describe(db, agent) for agent in agents.load_all()))
    elif command == "/status":
        waiting = [text for job in agents.jobs() if (text := job.waiting(db))]
        telegram.send("\n".join([*(waiting or ["Nothing is waiting for you."]),
                                 f"${spent_today(db):.2f} of ${config.DAILY_SPEND_CAP_USD:.2f} spent today."]))
    elif command == "/trust":
        trust.show(db, telegram)
    elif command in ("/run", "/pause", "/resume"):
        name, _, task = argument.strip().lower().partition(" ")
        agent = _find(name)
        if agent is None:
            telegram.send("Which one? " + ", ".join(agent.id for agent in agents.load_all()))
        elif command == "/run":
            task = task.strip() or DAILY
            if task != DAILY and task not in agents.job(agent.job).TASKS:
                telegram.send(f"{agent.name} can't do that.")
            else:
                set_state(db, f"run_now:{agent.id}", task)
                telegram.send(f"▶️ {agent.name} will start within a minute, after anything already running.")
        else:
            agents.switch(db, agent, command == "/resume")
            telegram.send(f"▶️ {agent.name} is on. It next runs at {agent.at} on {', '.join(agent.days)}."
                          if command == "/resume" else
                          f"⏸ {agent.name} is paused. Nothing goes out, but I still read replies and obey opt-outs.")
    else:
        return False
    return True


def _find(name: str) -> agents.Agent | None:
    """By its full name, or any part that fits only one."""
    everyone = agents.load_all()
    matches = [agent for agent in everyone if agent.id == name] or [agent for agent in everyone if name and name in agent.id]
    return matches[0] if len(matches) == 1 else None


def _describe(db: sqlite3.Connection, agent: agents.Agent) -> str:
    last = db.execute("SELECT status, summary, strftime('%d/%m %H:%M', started_at, 'localtime') AS at FROM runs"
                      " WHERE agent = ? ORDER BY id DESC LIMIT 1", (agent.id,)).fetchone()
    return "\n".join([
        f"{'🟢' if agents.active(db, agent) else '⏸'} {agent.name}", agent.id,
        f"{agent.at} on {', '.join(agent.days)}. ${spent_today(db, agent.id):.2f} of ${agent.daily_budget_usd:.2f} spent today.",
        f"Last run {last['at']}, {last['status']}: {last['summary'] or 'no details yet'}" if last else "Not run yet."])


def listen(db: sqlite3.Connection, telegram: Telegram, scheduler: Scheduler) -> None:
    log.info("Listening")
    wait, check_at, problem = 1, 0.0, ""
    while True:
        try:
            if time.time() >= check_at:
                check_at = time.time() + 60  # soon, if this fails
                if all([job.check(db, telegram) for job in agents.jobs()]):
                    check_at = time.time() + CHECK_EVERY
            scheduler.step()
            problem = ""
        except Exception as error:  # such as a mistake in an agent's file
            log.exception("The schedule failed")
            if problem != (problem := f"{type(error).__name__}: {error}"):
                scheduler.tell(f"⚠️ No agents can run until this is fixed. {problem}"[:1000])
        try:
            updates = telegram.updates(int(get_state(db, "telegram_offset", "0")), WAIT)
            wait = 1
        except TelegramError as error:
            log.warning("%s; retrying in %ds", error, wait)
            time.sleep(wait)
            wait = min(wait * 2, 60)  # the schedule waits too
            continue
        for update in updates:
            try:
                handle(db, telegram, update)
            except Exception:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                log.exception("Could not handle update %s", update.get("update_id"))
            # Saved even after a failure, so one bad message can't block the rest.
            set_state(db, "telegram_offset", str(update["update_id"] + 1))
        if updates:
            check_at = 0.0  # act on a decision straight away


def whoami() -> None:
    senders = {u["message"]["from"]["id"]: u["message"]["from"].get("first_name", "")
               for u in Telegram(get_secret("telegram_bot_token"), 0).updates(0, wait=0)
               if "message" in u}
    if not senders:
        print("Send your bot any message in Telegram, then run this again.")
    for user_id, name in senders.items():
        print(f"{user_id}  {name}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run every agent on its schedule and listen to Telegram.")
    parser.add_argument("--whoami", action="store_true", help="show who has messaged the bot")
    args = parser.parse_args()
    config.setup_logging()
    if args.whoami:
        whoami()
        return
    (config.DATA_DIR / "logs").mkdir(parents=True, exist_ok=True)
    with open(config.DATA_DIR / "service.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("Already running. Two at once would take each other's Telegram messages.")
        db, telegram = connect(config.DB_PATH), Telegram.from_secrets()
        scheduler = Scheduler(db, telegram)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        try:
            listen(db, telegram, scheduler)
        finally:
            scheduler.stop()


if __name__ == "__main__":
    main()
