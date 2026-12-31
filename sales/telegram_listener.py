"""Always-on listener for Approve, Reject and Edit.

    python -m sales.telegram_listener
    python -m sales.telegram_listener --whoami     # find your Telegram user ID during setup

Approving only records the decision. Email sending isn't built yet.
"""

import argparse
import logging
import sqlite3
import time

from core import config
from core.db import connect, get_state, set_state, spent_today
from core.keychain import get_secret
from core.telegram import Telegram, TelegramError
from sales.draft import buttons, format_draft

log = logging.getLogger("sales.telegram_listener")


def handle(db: sqlite3.Connection, telegram: Telegram, update: dict) -> None:
    if callback := update.get("callback_query"):
        if callback["from"]["id"] == telegram.owner_id:
            _button(db, telegram, callback)
        return
    message = update.get("message") or {}
    if (message.get("from", {}).get("id") != telegram.owner_id
            or message.get("chat", {}).get("type") != "private"):
        return
    text = (message.get("text") or "").strip()
    reply_to = message.get("reply_to_message", {}).get("message_id")
    if reply_to and text:
        _edited(db, telegram, reply_to, text)
    elif text == "/status":
        pending = db.execute("SELECT COUNT(*) FROM drafts WHERE status = 'pending'").fetchone()[0]
        last = db.execute("SELECT status, summary FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        telegram.send(f"{pending} drafts waiting for you. ${spent_today(db):.2f} spent today.\n"
                      + (f"Last run {last['status']}: {last['summary'] or ''}" if last else "No runs yet."))
    elif text:
        telegram.send("Use the buttons on a draft, or send /status.")


def _button(db: sqlite3.Connection, telegram: Telegram, callback: dict) -> None:
    action, _, draft_id = callback.get("data", "").partition(":")
    draft = db.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
    message_id = callback.get("message", {}).get("message_id")
    note = ""
    if action not in ("approve", "reject", "edit") or draft is None:
        note = "Unknown draft"
    elif draft["status"] != "pending":
        note = f"Already {draft['status']}"
    elif message_id != draft["telegram_message_id"]:
        note = "This is an older version. Use the latest message for this draft."
    elif action == "edit":
        prompt_id = telegram.send(
            "Reply to this message with the full new email. Start with 'Subject: ...' to change"
            " the subject too. The current version is below to copy.",
            {"force_reply": True},
        )
        db.execute("UPDATE drafts SET edit_prompt_id = ? WHERE id = ?", (prompt_id, draft["id"]))
        telegram.send(f"Subject: {draft['subject']}\n\n{draft['body']}")
    else:
        status = "approved" if action == "approve" else "rejected"
        db.execute("BEGIN")
        db.execute("UPDATE drafts SET status = ? WHERE id = ?", (status, draft["id"]))
        db.execute("INSERT INTO decisions (draft_id, action) VALUES (?, ?)", (draft["id"], action))
        db.execute("COMMIT")
        label = "✅ Approved (saved, not sent)" if action == "approve" else "❌ Rejected"
        note = label
        telegram.edit(message_id, f"{label}\n\n{format_draft(db, draft['id'])}")
    try:
        telegram.call("answerCallbackQuery", callback_query_id=callback["id"], text=note)
    except TelegramError as error:
        log.info("%s", error)  # the button press expired; the decision is already saved


def _edited(db: sqlite3.Connection, telegram: Telegram, prompt_id: int, text: str) -> None:
    draft = db.execute("SELECT * FROM drafts WHERE edit_prompt_id = ?", (prompt_id,)).fetchone()
    if draft is None:
        telegram.send("To edit a draft, press Edit and reply to the message I send.")
        return
    if draft["status"] != "pending":
        telegram.send(f"That draft is already {draft['status']}.")
        return
    subject, body = draft["subject"], text
    first, _, rest = text.partition("\n")
    if first.lower().startswith("subject:"):
        subject, body = first[len("subject:"):].strip() or subject, rest.strip()
    if not body:
        telegram.send("That had no email text, so I kept the current version.")
        return
    db.execute("BEGIN")
    db.execute("UPDATE drafts SET subject = ?, body = ?, edit_prompt_id = NULL WHERE id = ?",
               (subject, body, draft["id"]))
    db.execute("INSERT INTO decisions (draft_id, action) VALUES (?, 'edit')", (draft["id"],))
    db.execute("COMMIT")
    message_id = telegram.send(format_draft(db, draft["id"]), buttons(draft["id"]))
    db.execute("UPDATE drafts SET telegram_message_id = ? WHERE id = ?", (message_id, draft["id"]))
    if draft["telegram_message_id"]:
        telegram.edit(draft["telegram_message_id"], "✏️ Edited. See the new version below.")


def listen(db: sqlite3.Connection, telegram: Telegram) -> None:
    log.info("Listening")
    wait = 1
    while True:
        try:
            updates = telegram.updates(int(get_state(db, "telegram_offset", "0")))
            wait = 1
        except TelegramError as error:
            log.warning("%s; retrying in %ds", error, wait)
            time.sleep(wait)
            wait = min(wait * 2, 300)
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


def whoami() -> None:
    senders = {u["message"]["from"]["id"]: u["message"]["from"].get("first_name", "")
               for u in Telegram(get_secret("telegram_bot_token"), 0).updates(0, wait=0)
               if "message" in u}
    if not senders:
        print("Send your bot any message in Telegram, then run this again.")
    for user_id, name in senders.items():
        print(f"{user_id}  {name}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Listen for Telegram approvals.")
    parser.add_argument("--whoami", action="store_true", help="show who has messaged the bot")
    args = parser.parse_args()
    config.setup_logging()
    if args.whoami:
        whoami()
    else:
        listen(connect(config.DB_PATH), Telegram.from_keychain())


if __name__ == "__main__":
    main()
