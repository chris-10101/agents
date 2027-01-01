"""Sales messages, buttons and commands in Telegram, and the 15-minute check. core/service.py does the listening."""

import logging
import sqlite3

from core import agents, config
from core.db import run_lock, set_state
from core.llm import LLM
from core.telegram import Telegram, TelegramError
from sales import cards, outreach, pretend, results, review, weekly
from sales import sequence as rules

log = logging.getLogger(__name__)
TEST_CAMPAIGN = "gohire/franchise"
COMMANDS = """Sales:
/test campaign - try a whole conversation with a made-up company
/next - skip the wait before the next test message
/practice name - Claude plays eight different leads and reports back (about $1.50)
/review - show everything waiting for approval, in groups
/weekly - the weekly performance message, now
/changes - changes you've agreed, with a button to turn each off
/results - live results (/results test for tests)
/block company.co.uk - never contact a company or email address

To record a reply on LinkedIn or by phone, or to answer as the lead in a test, reply to the message I sent."""


def handle(db: sqlite3.Connection, telegram: Telegram, update: dict) -> bool:
    """Returns False if it isn't about sales."""
    if callback := update.get("callback_query"):
        if callback["from"]["id"] == telegram.owner_id:
            _button(db, telegram, callback)
        return True
    message = update.get("message") or {}
    if (message.get("from", {}).get("id") != telegram.owner_id
            or message.get("chat", {}).get("type") != "private"):
        return True
    text = (message.get("text") or "").strip()
    reply_to = message.get("reply_to_message", {}).get("message_id")
    if reply_to and text:
        return _replied(db, telegram, reply_to, text)
    return text.startswith("/") and _command(db, telegram, *text.split(maxsplit=1))


def _command(db: sqlite3.Connection, telegram: Telegram, command: str, argument: str = "") -> bool:
    command = command.partition("@")[0].lower()
    if command == "/test":
        campaign_id = argument or TEST_CAMPAIGN
        if campaign_id not in config.campaign_ids():
            telegram.send("I don't have that campaign. Choose from: " + ", ".join(config.campaign_ids()))
            return True
        if not agents.active(db, agent := agents.for_campaign(campaign_id)):
            telegram.send(f"{agent.name} is paused. Send /resume {agent.id} first." if agent
                          else "That campaign has no agent yet. It needs a file in agents/.")
            return True
        pretend.start(db, campaign_id)
        telegram.send("🧪 Starting a test with a made-up company. Writing the first message now.")
    elif command == "/next":
        telegram.send(pretend.skip_wait(db))
    elif command == "/review":
        shown = sum(review.send_groups(db, telegram, name, *config.load_campaign(name), everything=True)
                    for name in config.campaign_ids())
        if not shown:
            telegram.send("Nothing is waiting for approval.")
    elif command == "/block":
        value = argument.strip().lower().removeprefix("https://").removeprefix("http://").removeprefix("www.").strip("/")
        if "." not in value or " " in value:
            telegram.send("Send /block followed by a website or email address, such as /block company.co.uk")
            return True
        stopped = rules.block(db, [value])
        telegram.send(f"🚫 Blocked {value}." + (f" Stopped: {', '.join(dict.fromkeys(stopped))}." if stopped else ""))
    elif command == "/weekly":
        for name in config.campaign_ids():
            weekly.ask_now(db, name)
        telegram.send("📅 Putting it together now.")
    elif command == "/changes":
        weekly.show_agreed(db, telegram)
    elif command == "/results":
        telegram.send(results.report(db, "test" if argument == "test" else "live"))
    elif command == "/practice":
        campaigns = {agent.id: agent for agent in agents.load_all() if agent.job == "sales"}
        matches = [agent for name, agent in campaigns.items() if (argument.strip() or TEST_CAMPAIGN.partition("/")[2]) in name]
        if len(matches) != 1:
            telegram.send("Which one? " + ", ".join(campaigns))
        else:
            set_state(db, f"run_now:{matches[0].id}", "practice")
            telegram.send(f"🎭 {matches[0].name}: practising with eight made-up leads. It takes about 15 minutes.")
    else:
        return False
    return True


def _button(db: sqlite3.Connection, telegram: Telegram, callback: dict) -> None:
    action, _, message_id = callback.get("data", "").partition(":")
    action = {"reject": "stop"}.get(action, action)  # buttons on messages from before sequences
    pressed = callback.get("message", {}).get("message_id")
    if action in ("all", "open"):
        _answer(telegram, callback, _group_button(db, telegram, action, message_id, pressed))
        return
    if action in ("use", "refuse", "off"):
        _answer(telegram, callback, weekly.decide(db, telegram, action, message_id, pressed))
        return
    message = cards.load(db, message_id)
    if message is None:
        note = "Unknown message"
    elif pressed != message["telegram_message_id"]:
        note = "This is an older version. Use the latest one."
    elif action == "plan":
        note = _ask_for_plan(db, telegram, message)
    elif message["direction"] == "in":
        note = _outcome(db, telegram, message, action)
    elif message["status"] == "failed":
        note = _after_failure(db, telegram, message, action)
    elif message["status"] != "pending" and not (action == "stop" and message["status"] == "approved"):
        note = f"Already {message['status']}"
    else:
        note = _decision(db, telegram, message, action)
    _answer(telegram, callback, note)


def _group_button(db: sqlite3.Connection, telegram: Telegram, action: str, number: str, pressed: int) -> str:
    group = db.execute("SELECT id FROM reviews WHERE telegram_message_id = ?", (pressed,)).fetchone()
    messages = review.members(db, group["id"]) if group else []
    if not messages:
        return "This is an older version. Use the latest one."
    business, campaign = config.load_campaign(messages[0]["campaign"])
    if action == "all":
        return review.approve_all(db, telegram, group["id"], business, campaign)
    if number not in {str(message["id"]) for message in messages}:
        return "Unknown message"
    outreach.show(db, telegram, int(number), campaign)
    review.refresh(db, telegram, group["id"], business, campaign)
    return ""


def _answer(telegram: Telegram, callback: dict, note: str) -> None:
    try:
        telegram.call("answerCallbackQuery", callback_query_id=callback["id"], text=note)
    except TelegramError as error:
        log.info("%s", error)  # the button press expired; the decision is already saved


def _ask_for_plan(db: sqlite3.Connection, telegram: Telegram, message: sqlite3.Row) -> str:
    if message["sequence_status"] not in ("active", "replied"):
        return "This conversation is over"
    prompt_id = telegram.send(f"What should I do differently with {message['company']}? Reply to this in your own"
                              " words, such as: skip LinkedIn, or wait until March.", {"force_reply": True})
    db.execute("UPDATE sequences SET plan_prompt_id = ? WHERE id = ?", (prompt_id, message["sequence_id"]))
    return ""


def _decision(db: sqlite3.Connection, telegram: Telegram, message: sqlite3.Row, action: str) -> str:
    campaign = config.load_campaign(message["campaign"])[1]
    if action == "edit":
        prompt_id = telegram.send(
            "Reply to this message with the full new version."
            + (" Start with 'Subject: ...' to change the subject too." if message["subject"] else "")
            + " The current version is below to copy.", {"force_reply": True})
        db.execute("UPDATE messages SET edit_prompt_id = ? WHERE id = ?", (prompt_id, message["id"]))
        telegram.send((f"Subject: {message['subject']}\n\n" if message["subject"] else "") + message["body"])
        return ""
    if action == "approve":
        rules.approve(db, message)
        note = ("✅ Approved. It goes at the next sending time." if message["channel"] == "email"
                else "✅ Done. If they answer, reply to this message with what they said.")
    elif action == "skip":
        rules.handled(db, message, "skipped")
        note = "⏭ Skipped"
    elif action == "stop":
        rules.stop(db, message["sequence_id"], "stopped by you")
        note = "🛑 Stopped"
    else:
        return "Unknown button"
    db.execute("INSERT INTO decisions (message_id, action) VALUES (?, ?)", (message["id"], action))
    telegram.edit(message["telegram_message_id"], cards.card(cards.load(db, message["id"]), campaign, note))
    return note


def _outcome(db: sqlite3.Connection, telegram: Telegram, message: sqlite3.Row, action: str) -> str:
    if action not in ("interested", "not_interested", "won"):
        return "Unknown button"
    if action == "not_interested":
        rules.stop(db, message["sequence_id"], "not interested")
    if action == "won":
        rules.win(db, message["sequence_id"])
    else:
        rules.set_outcome(db, message["sequence_id"], action)
    note = {"interested": "👍 Marked as interested", "not_interested": "👎 Marked as not interested",
            "won": "🏆 Marked as won"}[action]
    telegram.call("sendMessage", chat_id=telegram.owner_id, text=f"{note}: {message['company']}",
                  reply_parameters={"message_id": message["telegram_message_id"],
                                    "allow_sending_without_reply": True})
    return note


def _after_failure(db: sqlite3.Connection, telegram: Telegram, message: sqlite3.Row, action: str) -> str:
    if action == "was_sent":
        rules.handled(db, message, "sent")
        note = "✅ Marked as sent"
    elif action == "retry":
        db.execute("UPDATE messages SET status = 'approved', email_id = NULL WHERE id = ?", (message["id"],))
        note = "Trying again at the next sending time"
    elif action == "stop":
        rules.stop(db, message["sequence_id"], "stopped by you")
        note = "🛑 Stopped"
    else:
        return "Unknown button"
    telegram.edit(message["telegram_message_id"], f"{note}: {message['company']}, \"{message['subject']}\"")
    return note


def _replied(db: sqlite3.Connection, telegram: Telegram, reply_to: int, text: str) -> bool:
    """Replying means a new version if it answers my edit prompt, otherwise what the lead said."""
    if edited := db.execute("SELECT id FROM messages WHERE edit_prompt_id = ?", (reply_to,)).fetchone():
        _edited(db, telegram, cards.load(db, edited["id"]), text)
        return True
    if planned := db.execute("SELECT id FROM sequences WHERE plan_prompt_id = ?", (reply_to,)).fetchone():
        changed = rules.change_plan(db, planned["id"], text)
        telegram.send("🗺 Got it. Making a new plan now." if changed else "That conversation is over, so there's no plan to change.")
        return True
    if group := db.execute("SELECT id FROM reviews WHERE telegram_message_id = ?", (reply_to,)).fetchone():
        if messages := review.members(db, group["id"]):
            telegram.send(review.leave_out(db, telegram, group["id"], text, *config.load_campaign(messages[0]["campaign"])))
        else:
            telegram.send("This is an older version. Use the latest one.")
        return True
    if change := db.execute("SELECT * FROM changes WHERE telegram_message_id = ?", (reply_to,)).fetchone():
        weekly.reword(db, telegram, change, text)
        return True
    sent = db.execute("SELECT * FROM messages WHERE telegram_message_id = ? AND direction = 'out'",
                      (reply_to,)).fetchone()
    if sent is None:
        return False
    if sent["status"] != "sent":
        telegram.send("That message hasn't been sent. To change it, press Edit first.")
    elif sent["channel"] == "email" and cards.load(db, sent["id"])["mode"] == "live":
        telegram.send("I read email replies from the mailbox myself, so there's no need to add them here.")
    else:
        rules.receive(db, sent, text)
    return True


def _edited(db: sqlite3.Connection, telegram: Telegram, message: sqlite3.Row, text: str) -> None:
    if message["status"] != "pending":
        telegram.send(f"That message is already {message['status']}.")
        return
    subject, body = message["subject"], text
    first, _, rest = text.partition("\n")
    if subject and first.lower().startswith("subject:"):
        subject, body = " ".join(first[len("subject:"):].split()) or subject, rest.strip()
    if not body:
        telegram.send("That had no text, so I kept the current version.")
        return
    # Sent to Telegram again as a new message, so the version approved is the one on screen.
    db.execute("UPDATE messages SET subject = ?, body = ?, edit_prompt_id = NULL, telegram_message_id = NULL,"
               " review_id = NULL WHERE id = ?", (subject, body, message["id"]))
    db.execute("INSERT INTO decisions (message_id, action) VALUES (?, 'edit')", (message["id"],))
    outreach.show(db, telegram, message["id"], config.load_campaign(message["campaign"])[1])
    if message["telegram_message_id"]:
        telegram.edit(message["telegram_message_id"], "✏️ Edited. See the new version below.")


def check(db: sqlite3.Connection, telegram: Telegram) -> bool:
    """Run the follow-up check. False if another run is busy, so it can be tried again shortly."""
    with run_lock(wait=False) as free:
        if not free:
            return False
        try:
            outreach.tick(db, LLM(db), telegram)
        except Exception as error:
            if db.in_transaction:
                db.execute("ROLLBACK")
            log.exception("Follow-up check failed")
            try:
                outreach.notify_once(db, telegram, f"⚠️ The follow-up check failed: {type(error).__name__}. See the log.")
            except TelegramError as failure:
                log.info("%s", failure)
        return True
