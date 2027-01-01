"""Emails that match no conversation, such as someone asking us to stop from another address."""

import json
import logging
import sqlite3
from typing import Literal

from pydantic import BaseModel, Field

from core.config import skill
from core.llm import LLM, BadAnswer, ClaudeUnavailable, SpendCapReached
from sales import sequence as rules
from tools.mailbox import Incoming
from tools.people import PERSONAL

log = logging.getLogger(__name__)
PROMPT = skill("sales/stray")
MAX_OTHERS = 5


class Stray(BaseModel):
    kind: Literal["stop", "about_us", "unrelated"]
    also_leave_alone: list[str] = Field(description="Other emails or websites they name, exactly as written")


def handle_stray(db: sqlite3.Connection, llm: LLM, email: Incoming) -> str | None:
    """Obey a request to stop, whoever it's from. Returns what the owner should know, if anything."""
    if email.bulk or email.automatic or email.bounce or not email.sender:
        return None
    try:
        reading = llm.ask("stray", Stray, PROMPT, json.dumps(
            {"from": email.sender, "subject": email.subject, "text": email.text}, ensure_ascii=False
        ).replace("<", "&lt;"), effort="low")
    except (BadAnswer, SpendCapReached, ClaudeUnavailable) as error:
        # Without Claude, a clear request is still obeyed and anything else is passed on.
        log.warning("Could not read an unmatched email: %s", error)
        clear = rules.OPT_OUT.search(f"{email.subject}\n{email.text}")
        reading = Stray(kind="stop" if clear else "about_us", also_leave_alone=[])
    if reading.kind == "unrelated":
        return None
    if reading.kind == "about_us":
        return f"📨 {email.sender} emailed, but I can't match it to a conversation:\n\n{email.subject}\n{email.text[:1500]}"
    block = [email.sender]
    if not PERSONAL.search(email.sender):
        block.append(email.sender.partition("@")[2])
    # Others they name are only blocked if we know them, so one email can't block companies at random.
    for value in (item.strip().lower().removeprefix("www.") for item in reading.also_leave_alone[:MAX_OTHERS]):
        if db.execute("SELECT 1 FROM companies WHERE domain = ? UNION SELECT 1 FROM contacts WHERE lower(email) = ?",
                      (value, value)).fetchone():
            block.append(value)
    stopped = rules.block(db, block)
    note = f"🚫 {email.sender} asked us to stop. I've blocked {', '.join(block)}."
    if stopped:
        return f"{note} That ended our conversation with {', '.join(dict.fromkeys(stopped))}."
    return (f"{note} I don't know which company they're from. If you do, send /block followed by its website.\n\n"
            f"They wrote: {email.text[:500]}")
