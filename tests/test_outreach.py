import json
import sqlite3
from datetime import datetime
from email.message import EmailMessage

import pytest

from core import config
from core.db import connect
from core.llm import LLM
from core.service import handle
from core.telegram import TelegramError
from sales import daily_run, outreach, pretend, results
from sales import sequence as rules
from tests.helpers import CAMPAIGN, OWNER, STEPS, FakeMailbox, FakeTelegram, Source, claude, step
from tools import mailbox as mail
from tools.mailbox import AddressRefused, Incoming, MailboxError, SendUnclear
from tools.website import _parse

LEAD = "sam@lead.com"


class World:
    """One conversation, with everything around it faked."""

    def __init__(self, db, mailbox=None, model=None):
        self.db, self.mailbox, self.telegram = db, mailbox, FakeTelegram()
        self.llm = LLM(db, model or claude())

    def tick(self):
        outreach.tick(self.db, self.llm, self.telegram, lambda name, sender: self.mailbox)

    def press(self, action, message_id=None, user=OWNER, card=None):
        row = self.last(message_id)
        handle(self.db, self.telegram, {"callback_query": {
            "id": "x", "from": {"id": user}, "data": f"{action}:{row['id']}",
            "message": {"message_id": card or row["telegram_message_id"]}}})

    def say(self, text, to=None, user=OWNER):
        message = {"from": {"id": user}, "chat": {"type": "private"}, "text": text}
        if to:
            message["reply_to_message"] = {"message_id": to}
        handle(self.db, self.telegram, {"message": message})

    def last(self, message_id=None):
        return self.db.execute("SELECT * FROM messages WHERE id = COALESCE(?, (SELECT MAX(id) FROM messages))",
                               (message_id,)).fetchone()

    def sequence(self):
        return self.db.execute("SELECT * FROM sequences ORDER BY id DESC").fetchone()

    def step(self, action="approve"):
        """Deal with the waiting message, then jump to when the next is due."""
        self.press(action)
        self.tick()
        self.wait()
        self.tick()

    def wait(self, days=90):
        self.db.execute("UPDATE messages SET handled_at = datetime(handled_at, ?)", (f"-{days} days",))
        self.db.execute("UPDATE sequences SET next_due = CURRENT_TIMESTAMP")


@pytest.fixture
def world(db):
    world = World(db)
    world.say("/test")
    world.tick()
    return world


@pytest.fixture
def live(db, settings, monkeypatch):
    """A live conversation whose first email is waiting for approval."""
    settings["mode"] = "live"
    monkeypatch.setattr(outreach, "datetime", at(10))
    return start_live(db, FakeMailbox())


def start_live(db, mailbox, domain="lead.com", email=LEAD, model=None):
    company = db.execute("INSERT INTO companies (domain, name, campaign, source, status, score, research) VALUES"
                         " (?, 'Lead', ?, 'x', 'researched', 80, ?) RETURNING *",
                         (domain, CAMPAIGN, json.dumps(pretend.RESTAURANTS))).fetchone()
    db.execute("INSERT INTO contacts (company_id, name, email) VALUES (?, 'Sam Jones', ?)", (company["id"], email))
    assert rules.start(db, company, "live")
    world = World(db, mailbox, model or claude(steps=STEPS[1:]))
    world.tick()
    return world


def at(hour, day=6):  # 6 January 2027 is a Wednesday
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 1, day, hour)
    return Clock


def incoming(text, **changes):
    return Incoming(**{"cursor": "1:5", "email_id": "<r1@lead.com>", "refers_to": [], "sender": LEAD,
                       "subject": "Re: hi", "text": text, **changes})


# --- a whole conversation, in test mode ---

def test_full_sequence_runs_to_the_end(world):
    assert world.last()["channel"] == "linkedin_invite" and "🧪 TEST" in world.telegram.text
    world.step()
    first = world.last()
    assert first["channel"] == "email" and first["body"].startswith("Hi Sam,") and "GoHire" in first["body"]
    world.step()  # the phone step needs a higher score, so it was left out of the plan
    assert world.last()["step"] == 2 and world.last()["channel"] == "email" and world.last()["subject"] == "Re: roles in Leeds"
    world.step()
    assert (world.sequence()["status"], world.sequence()["stop_reason"]) == ("finished", "no reply")


def test_nothing_is_written_early_or_twice(world):
    world.press("approve")
    world.tick()
    world.tick()
    assert world.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    gap = world.db.execute("SELECT julianday(next_due) - julianday('now') FROM sequences").fetchone()[0]
    assert gap == pytest.approx(2, abs=0.01)


def test_playing_the_lead_stops_everything_and_suggests_an_answer(world):
    world.step()
    world.press("approve")
    world.tick()
    email = world.last()
    world.say("Yes, show me", to=email["telegram_message_id"])
    assert world.sequence()["status"] == "replied"  # before Claude has read it
    world.tick()
    answer = world.last()
    assert (answer["status"], answer["step"]) == ("pending", None) and "What day suits?" in answer["body"]
    assert world.sequence()["outcome"] == "interested"
    world.press("approve")
    world.tick()
    assert world.last()["id"] == answer["id"] and world.last()["status"] == "sent"


def test_a_reply_cancels_a_message_already_approved(world):
    world.step()
    world.step()
    world.wait()
    world.tick()
    waiting = world.last()
    world.press("approve")
    rules.receive(world.db, world.last(2), "no thanks")
    world.tick()
    assert world.last(waiting["id"])["status"] == "cancelled"


@pytest.mark.parametrize("action, sequence, message", [
    ("skip", "active", "skipped"), ("stop", "stopped", "cancelled"), ("reject", "stopped", "cancelled")])
def test_skip_and_stop(world, action, sequence, message):
    world.press(action)
    world.press("approve", card=world.last()["telegram_message_id"])  # too late to change
    assert (world.sequence()["status"], world.last()["status"]) == (sequence, message)
    assert world.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 1


def test_strangers_are_ignored(world):
    before = len(world.telegram.calls)
    world.press("approve", user=666)
    world.say("/test", user=666)
    world.say("hi", to=world.last()["telegram_message_id"], user=666)
    assert world.last()["status"] == "pending" and len(world.telegram.calls) == before


def test_edit_keeps_the_original_and_old_buttons_stop_working(world):
    world.step()
    old_card = world.last()["telegram_message_id"]
    world.press("edit")
    world.say("Subject: New one\n\nNew body", to=world.last()["edit_prompt_id"])
    edited = world.last()
    assert (edited["subject"], edited["body"], edited["status"]) == ("New one", "New body", "pending")
    assert edited["original_subject"] == "roles in Leeds"
    world.press("approve", card=old_card)
    assert world.last()["status"] == "pending"


def test_long_background_never_cuts_the_message(world):
    world.step()
    world.db.execute("UPDATE companies SET research = json_set(research, '$.findings[0].claim', ?)", ("x" * 9000,))
    text = outreach.cards.card(outreach.cards.load(world.db, world.last()["id"]), config.load_campaign(CAMPAIGN)[1])
    assert len(text) <= 4096 and text.endswith("won't email you again.")


def test_commands(world):
    world.say("/next")
    assert "Nothing to move on" in world.telegram.text  # the first message is still waiting
    world.press("approve")
    world.say("/next")
    world.tick()
    assert world.last()["channel"] == "email"
    for command, expected in [("/status", "1 sales message waiting"), ("/results test", "Contacted: 1"),
                              ("/results", "No live messages"), ("/block", "Send /block"), ("/test nope/x", "don't have that campaign")]:
        world.say(command)
        assert expected in world.telegram.text


# --- test mode can never reach a lead ---

def test_test_mode_only_ever_emails_the_owner(db, monkeypatch):
    monkeypatch.setattr(outreach, "test_address", lambda: "me@home.com")
    world = World(db, FakeMailbox())
    world.say("/test")
    db.execute("UPDATE contacts SET email = ?", (LEAD,))
    world.tick()
    world.step()
    world.press("approve")
    world.tick()
    assert [email["to"] for email in world.mailbox.sent] == ["me@home.com"]


def test_live_conversations_wait_if_the_campaign_goes_back_to_test(live, settings):
    settings["mode"] = "test"
    live.press("approve")
    live.tick()
    assert live.mailbox.sent == [] and "set to test" in live.telegram.text


def test_going_live_frees_tested_companies(db, settings, sites):
    daily_run.run(db, LLM(db, claude()), Source(["a.com"]), CAMPAIGN)
    settings["mode"] = "live"
    World(db, FakeMailbox()).tick()
    assert db.execute("SELECT status FROM companies").fetchone()[0] == "researched"
    # Nobody to contact yet, so nothing starts.
    assert "0 started" in daily_run.run(db, LLM(db, claude()), Source([]), CAMPAIGN)


def test_opting_out_in_a_test_blocks_nobody(world):
    world.press("approve")
    world.say("please stop emailing me", to=world.last()["telegram_message_id"])
    assert world.sequence()["stop_reason"] == "opted out"
    assert world.db.execute("SELECT COUNT(*) FROM opt_outs").fetchone()[0] == 0


# --- live email ---

def test_live_email_needs_approval_then_goes_once(live):
    live.tick()
    assert live.mailbox.sent == []
    live.press("approve")
    live.tick()
    live.tick()
    assert [email["to"] for email in live.mailbox.sent] == [LEAD]
    assert live.last()["status"] == "sent"


def test_reply_by_email_is_matched_threaded_and_answered(live):
    live.press("approve")
    live.tick()
    sent = live.mailbox.sent[0]
    live.mailbox.incoming = [incoming("Sure, tell me more", refers_to=[sent["id"]], sender="colleague@lead.com"),
                             incoming("Newsletter", email_id="<n@x>", sender="news@x.com")]
    live.tick()
    assert live.db.execute("SELECT COUNT(*) FROM messages WHERE direction = 'in'").fetchone()[0] == 1
    assert "looks interested" in live.telegram.text
    live.db.execute("UPDATE messages SET handled_at = datetime('now', '-1 hour')")
    live.press("approve")
    live.tick()
    assert live.mailbox.sent[1]["thread"] == [sent["id"], "<r1@lead.com>"]
    assert live.mailbox.sent[1]["subject"].startswith("Re: ")


def test_reply_without_thread_details_is_matched_by_sender(live):
    live.press("approve")
    live.tick()
    live.mailbox.incoming = [incoming("Not for us")]
    live.tick()
    assert live.db.execute("SELECT COUNT(*) FROM messages WHERE direction = 'in'").fetchone()[0] == 1


def test_opt_out_is_obeyed_without_claude(live, monkeypatch):
    live.press("approve")
    live.tick()
    monkeypatch.setattr(config, "DAILY_SPEND_CAP_USD", 0)
    live.mailbox.incoming = [incoming("Please remove me from your list")]
    live.tick()
    assert {row[0] for row in live.db.execute("SELECT value FROM opt_outs")} == {LEAD, "lead.com"}
    assert live.sequence()["status"] == "stopped"


def test_unread_reply_still_stops_and_reaches_telegram(live, monkeypatch):
    live.press("approve")
    live.tick()
    monkeypatch.setattr(config, "DAILY_SPEND_CAP_USD", 0)
    live.mailbox.incoming = [incoming("Tell me more")]
    live.tick()
    assert live.sequence()["status"] == "replied" and "Tell me more" in live.telegram.text


def test_out_of_office_carries_on_later(live):
    live.press("approve")
    live.tick()
    live.mailbox.incoming = [incoming("On holiday", automatic=True)]
    live.tick()
    sequence = live.sequence()
    assert sequence["status"] == "active" and sequence["next_due"] > "2" and live.last()["direction"] == "in"
    assert "Replied: 0" in results.report(live.db)


def test_bounce_stops_and_forgets_the_address(live):
    live.press("approve")
    live.tick()
    live.mailbox.incoming = [incoming("", bounce=True, sender="mailer-daemon@x", refers_to=[live.mailbox.sent[0]["id"]])]
    live.tick()
    assert live.sequence()["stop_reason"] == "bounced"
    assert live.db.execute("SELECT email FROM contacts").fetchone()[0] is None


def test_no_live_email_when_replies_cannot_be_read(live):
    live.press("approve")
    live.mailbox.read_error = MailboxError("down")
    live.tick()
    assert live.mailbox.sent == [] and live.last()["status"] == "approved"


@pytest.mark.parametrize("clock", [at(6), at(18), at(10, day=9)])
def test_live_email_waits_for_working_hours(live, monkeypatch, clock):
    monkeypatch.setattr(outreach, "datetime", clock)
    live.press("approve")
    live.tick()
    assert live.mailbox.sent == []


def test_emails_are_spaced_out_and_limited(live):
    live.press("approve")
    second = start_live(live.db, live.mailbox, "two.com", "two@two.com")
    second.press("approve")
    second.tick()
    assert len(live.mailbox.sent) == 1
    live.db.execute("UPDATE messages SET handled_at = datetime('now', '-20 minutes') WHERE status = 'sent'")
    second.tick()
    assert len(live.mailbox.sent) == 2


def test_too_many_bounces_pause_sending(live):
    first = live.last()["id"]
    for number in range(2):
        other = start_live(live.db, live.mailbox, f"b{number}.com", f"b@b{number}.com")
        rules.handled(live.db, other.last(), "sent")
        rules.bounced(live.db, other.last())
    live.press("approve", first)
    live.tick()
    assert live.mailbox.sent == [] and "bounced" in live.telegram.text


def test_refused_email_is_retried_but_an_unclear_one_is_not(live):
    live.press("approve")
    live.mailbox.error = MailboxError("refused")
    live.tick()
    assert live.last()["status"] == "approved"
    live.mailbox.error = SendUnclear("dropped")
    live.tick()
    live.mailbox.error = None
    live.tick()
    assert live.last()["status"] == "failed" and live.mailbox.sent == []
    live.press("retry")
    live.tick()
    assert len(live.mailbox.sent) == 1


def test_crash_while_sending_never_sends_twice(live):
    live.db.execute("UPDATE messages SET status = 'sending'")
    live.tick()
    assert live.last()["status"] == "failed" and "may or may not have" in live.telegram.text


def test_send_again_is_refused_once_they_have_answered(live):
    live.press("approve")
    live.mailbox.error = SendUnclear("dropped")
    live.tick()
    failed = live.last()
    assert "may or may not have gone" in live.telegram.text
    live.mailbox.error = None
    live.mailbox.incoming = [incoming("Not for us", refers_to=[failed["email_id"]])]
    live.tick()
    live.press("retry", failed["id"])
    live.tick()
    assert live.last(failed["id"])["status"] == "cancelled" and live.mailbox.sent == []


def test_interrupted_send_is_shown_once_telegram_is_back(live, monkeypatch):
    live.press("approve")
    live.mailbox.error = SendUnclear("dropped")
    monkeypatch.setattr(live.telegram, "send", lambda *a: (_ for _ in ()).throw(TelegramError("down")))
    with pytest.raises(TelegramError):
        live.tick()
    monkeypatch.undo()
    live.tick()
    assert "may or may not have gone" in live.telegram.text and live.last()["telegram_message_id"]


def test_refused_address_stops_for_good(live):
    live.press("approve")
    live.mailbox.error = AddressRefused("no such user")
    live.tick()
    assert (live.sequence()["stop_reason"], live.last()["status"]) == ("bounced", "cancelled")


def test_a_win_is_never_downgraded(live):
    live.press("approve")
    live.tick()
    live.mailbox.incoming = [incoming("Booked", refers_to=[live.last()["email_id"]])]
    live.tick()
    live.press("won", live.db.execute("SELECT id FROM messages WHERE direction = 'in'").fetchone()[0])
    live.mailbox.incoming = [incoming("See you Thursday", email_id="<r2@lead.com>")]
    live.tick()
    assert live.sequence()["outcome"] == "won"


def test_one_conversation_per_company(live):
    company = live.db.execute("SELECT * FROM companies").fetchone()
    live.db.execute("INSERT INTO contacts (company_id, email) VALUES (?, 'b@lead.com')", (company["id"],))
    with pytest.raises(sqlite3.IntegrityError):
        rules.start(live.db, company, "live")


# --- plans and nurturing ---

def plan_of(world):
    return json.loads(world.sequence()["plan"])


def test_plan_is_kept_within_the_limits(db):
    wild = [step("linkedin_message", 0), step("phone", 0), step("email", 0, "free_money"), step("email", 0),
            step("linkedin_invite", 500), step("linkedin_message", 1), step("email"), step("email")]
    world = World(db, model=claude(steps=wild))
    world.say("/test")
    world.tick()
    steps = plan_of(world)["steps"]
    assert [(s["channel"], s["wait_days"]) for s in steps] == [
        ("email", 0), ("email", 2), ("linkedin_invite", 90), ("linkedin_message", 2)]
    assert steps[0]["offer"] == ""


def test_plan_is_shown_with_the_first_message(world):
    assert "Plan: It fits" in world.telegram.text and "Email, 2 days later" in world.telegram.text


def test_interested_lead_who_goes_quiet_is_chased_but_not_forever(world):
    world.press("approve")
    world.say("Yes, tell me more", to=world.last()["telegram_message_id"])
    world.tick()
    assert "Next, if they don't answer" in world.telegram.text and world.sequence()["status"] == "active"
    world.press("approve")  # our answer
    assert world.db.execute("SELECT julianday(next_due) - julianday('now') FROM sequences").fetchone()[0] > 2.9
    world.say("/next")
    world.tick()
    chase = world.last()
    assert (chase["step"], chase["offer"], chase["status"]) == (1, "booking_link", "pending")
    world.press("approve")
    world.tick()
    assert world.sequence()["status"] == "finished" and world.sequence()["outcome"] == "interested"


def test_not_now_comes_back_later_and_a_test_can_jump_there(db):
    world = World(db, model=claude(intent="not_now", chase=[step("linkedin_message", 60)]))
    world.say("/test")
    world.tick()
    world.press("approve")
    world.say("Try me in March", to=world.last()["telegram_message_id"])
    world.tick()
    world.press("approve")
    world.tick()
    assert world.last()["step"] is None
    world.say("/next")
    world.tick()
    assert world.last()["step"] == 1 and world.sequence()["skipped_days"] == 60


def test_no_more_messages_than_allowed_without_an_answer(db):
    world = World(db, model=claude(steps=[step("email")] * 9))
    world.say("/test")
    world.tick()
    for _ in range(9):
        if world.last()["status"] == "pending":
            world.step()
    assert world.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 4
    assert world.sequence()["status"] == "finished"


def test_owner_can_change_the_plan(world):
    first = world.last()
    world.press("plan")
    world.say("Skip LinkedIn", to=world.sequence()["plan_prompt_id"])
    assert world.last(first["id"])["status"] == "cancelled" and "Skip LinkedIn" in world.sequence()["plan_notes"]
    world.tick()
    assert world.last()["id"] != first["id"] and world.last()["status"] == "pending"
    world.press("approve", first["id"])  # the old one can't be sent any more
    assert world.last(first["id"])["status"] == "cancelled"


def test_a_first_message_is_never_delayed_but_a_later_wait_is_shown(db):
    world = World(db, model=claude(steps=[step("linkedin_invite", 4), step("email")]))
    world.say("/test")
    world.tick()
    assert world.last()["status"] == "pending"
    assert "New plan:" not in world.telegram.text
    world.press("plan")
    world.say("Wait until March", to=world.sequence()["plan_prompt_id"])
    db.execute("UPDATE sequences SET plan = '{}'")
    world.llm = LLM(db, claude(steps=[step("email", 40)]))
    world.tick()
    assert "New plan:" in world.telegram.text and "Email, 40 days later" in world.telegram.text
    assert world.last()["status"] == "cancelled"


@pytest.mark.parametrize("action, status", [("hand_over", "replied"), ("stop", "finished")])
def test_agent_can_hand_over_or_stop(db, action, status):
    world = World(db, model=claude(action=action))
    world.say("/test")
    world.tick()
    world.tick()
    assert world.sequence()["status"] == status and world.last() is None
    assert world.telegram.text.count("needs you") == (action == "hand_over")


def test_winning_ends_the_chasing_but_keeps_our_answer(world):
    world.press("approve")
    world.say("Yes, Thursday", to=world.last()["telegram_message_id"])
    world.tick()
    world.press("won", world.db.execute("SELECT id FROM messages WHERE direction = 'in'").fetchone()[0])
    assert world.sequence()["status"] == "finished" and world.last()["status"] == "pending"
    world.press("approve")
    world.wait()
    world.tick()
    assert world.db.execute("SELECT COUNT(*) FROM messages WHERE direction = 'out'").fetchone()[0] == 2


@pytest.mark.parametrize("text, email, moved", [
    ("Ask Jo: jo@lead.com", "jo@lead.com", True), ("Ask Jo: jo@rival.com", "jo@rival.com", False),
    ("Ask Jo", "jo@lead.com", False)])
def test_a_colleague_is_only_contacted_at_an_address_they_gave(live, text, email, moved):
    live.press("approve")
    live.tick()
    live.llm = LLM(live.db, claude(steps=STEPS[1:], intent="wrong_person", colleague_name="Jo Bell", colleague_email=email))
    live.mailbox.incoming = [incoming(text)]
    live.tick()
    rows = live.db.execute("SELECT p.email, p.referred_by, s.status FROM sequences s JOIN contacts p"
                           " ON p.id = s.contact_id ORDER BY s.id").fetchall()
    assert len(rows) == 1 + moved
    if moved:
        assert tuple(rows[1]) == ("jo@lead.com", "Sam Jones", "active") and rows[0]["status"] == "finished"
        # The first person writing again can't break the one-conversation rule, and an opt-out ends both.
        live.mailbox.incoming = [incoming("Unsubscribe", email_id="<r2@lead.com>")]
        live.tick()
        assert {row[0] for row in live.db.execute("SELECT status FROM sequences")} == {"stopped"}


@pytest.mark.parametrize("body", ["See https://evil.com", "See {secret}"])
def test_unknown_links_are_never_written(db, body):
    world = World(db, model=claude(body=body))
    world.say("/test")
    world.tick()
    assert world.last() is None and world.sequence()["stop_reason"] == "with you"
    assert "needs you" in world.telegram.text


@pytest.mark.parametrize("offer, written", [("booking_link", True), ("ideas", False), ("none", False)])
def test_a_link_is_only_filled_in_when_that_tool_is_the_offer(db, offer, written):
    world = World(db, model=claude(body="Hi {first_name}, {booking_link}", steps=[step("email", 0, offer)]))
    world.say("/test")
    world.tick()
    if written:
        assert "https://gohire.io/demo-request" in world.last()["body"]
    else:
        assert world.last() is None and "needs you" in world.telegram.text


# --- requests to stop that match no thread ---

def opt_outs(db):
    return {row[0] for row in db.execute("SELECT value FROM opt_outs")}


def test_colleague_writing_separately_is_matched_by_company(live):
    live.press("approve")
    live.tick()
    live.mailbox.incoming = [incoming("Stop emailing us", sender="boss@lead.com")]
    live.tick()
    assert "lead.com" in opt_outs(live.db) and live.sequence()["stop_reason"] == "opted out"


def test_unsubscribe_with_only_a_subject_is_obeyed(live):
    live.press("approve")
    live.tick()
    live.mailbox.incoming = [incoming("", subject="Unsubscribe")]
    live.tick()
    assert live.sequence()["stop_reason"] == "opted out"


def test_stop_from_an_unknown_address_is_obeyed(live):
    live.press("approve")
    live.llm = LLM(live.db, claude(stray="stop", also=["www.lead.com", "rival.com"]))
    live.mailbox.incoming = [incoming("Leave Lead out of this", sender="sam@gmail.com")]
    live.tick()
    assert opt_outs(live.db) == {"sam@gmail.com", "lead.com"}  # never all of gmail.com, or companies we don't know
    assert live.sequence()["status"] == "stopped" and live.mailbox.sent == []
    assert "asked us to stop" in live.telegram.text


@pytest.mark.parametrize("answer, flagged, warned", [
    ("Hi {first_name},\n\nTuesday at 10am works.", False, True), ("Hi {first_name},\n\nTuesday works.", True, True),
    ("Hi {first_name},\n\nWhat day suits?", False, False)])
def test_an_answer_that_mentions_a_time_says_so(db, answer, flagged, warned):
    world = World(db, model=claude(answer=answer, agrees_time=flagged))
    world.say("/test")
    world.tick()
    world.press("approve")
    world.tick()
    world.say("Could you do Tuesday at 10am?", to=world.last()["telegram_message_id"])
    world.tick()
    assert ("mentions a time" in world.telegram.text) == warned


def test_strays_without_claude(live, monkeypatch):
    monkeypatch.setattr(config, "DAILY_SPEND_CAP_USD", 0)
    live.mailbox.incoming = [incoming("please unsubscribe me", sender="a@x.com"),
                             incoming("Who are you?", sender="b@y.com"),
                             incoming("Sale! unsubscribe here", sender="news@z.com", bulk=True)]
    live.tick()
    assert opt_outs(live.db) == {"a@x.com", "x.com"} and "Who are you?" in live.telegram.text


def test_block_command(live):
    live.say("/block https://www.lead.com/")
    assert opt_outs(live.db) == {"lead.com"} and live.sequence()["stop_reason"] == "opted out"


# --- research ---

@pytest.mark.parametrize("model, started, reason", [
    (claude(), 1, None),
    (claude(quote="We are struggling to hire anyone"), 0, "No finding could be checked"),
    (claude(worth=False), 0, "Because"),
])
def test_only_findings_with_a_real_source_count(db, sites, model, started, reason):
    assert f"{started} started" in daily_run.run(db, LLM(db, model), Source(["a.com"]), CAMPAIGN)
    research = json.loads(db.execute("SELECT research FROM companies").fetchone()[0])
    assert research.get("skipped") == reason
    if started:
        assert research["findings"][0]["url"] == "https://a.com/careers"


def test_vacancies_are_read_from_the_page_data():
    data = {"@graph": [{"@type": "JobPosting", "title": "Chef", "datePosted": "2026-12-01T09:00",
                        "jobLocation": [{"address": {"addressLocality": "Leeds"}}]}]}
    page = _parse(f'<script type="application/ld+json">{json.dumps(data)}</script>Jobs', "https://a.com/")
    assert page.jobs == [{"title": "Chef", "location": "Leeds", "posted": "2026-12-01"}]


# --- results ---

def test_results_count_people_once_and_credit_the_right_message(world):
    world.step()
    world.press("approve")
    world.tick()
    card = world.last()["telegram_message_id"]
    world.say("Yes please", to=card)
    world.say("Today works", to=card)
    world.tick()
    world.press("won", world.db.execute("SELECT MAX(id) FROM messages WHERE direction = 'in'").fetchone()[0])
    text = results.report(world.db, "test")
    assert "Contacted: 1" in text and "Replied: 1 (100%)" in text and "Won (demo booked): 1" in text
    assert "Email: 1 sent, 1 replied" in text and "LinkedIn invite: 1 sent, 0 replied" in text
    assert "ideas: 1 sent, 1 replied" in text


# --- the mailbox itself ---

def raw(text, **headers):
    email = EmailMessage()
    for name, value in {"From": "Sam <SAM@lead.com>", "Message-ID": "<r@lead.com>", **headers}.items():
        email[name.replace("_", "-")] = value
    email.set_content(text)
    return email.as_bytes()


def test_reading_an_email_keeps_only_what_they_wrote():
    email = mail.parse(raw("Yes please\n\nOn Mon, 4 Jan 2027 at 10:00, Chris from GoHire\n<c@send.example> wrote:\n> Hi",
                           In_Reply_To="<a@send.example>", References="<z@send.example> <a@send.example>"), "1:2")
    assert (email.text, email.sender) == ("Yes please", LEAD)
    assert email.refers_to == ["<a@send.example>", "<z@send.example>"] and not email.automatic
    assert mail.parse(raw("Away", Auto_Submitted="auto-replied"), "1:2").automatic
    below = mail.parse(raw("On Mon, 4 Jan 2027, Chris wrote:\n> Hello\n\nPlease stop emailing me."), "1:2")
    assert below.text == "Please stop emailing me."
    assert mail.parse(raw("> all quoted"), "1:2").text == "> all quoted"
    delay = mail.parse(raw("Action: delayed\nMessage-ID: <a@send.example>", From="mailer-daemon@x.com"), "1:2")
    assert not delay.bounce and delay.refers_to == []
    bounce = mail.parse(raw("Message-ID: <a@send.example>", From="mailer-daemon@x.com"), "1:2")
    assert bounce.bounce and "<a@send.example>" in bounce.refers_to


class FakeIMAP:
    def __init__(self, *args, **kwargs): pass
    def login(self, *args): pass
    def select(self, folder, readonly): return ('OK' if readonly else 'NO'), [b'1']
    def response(self, name): return name, [b"7" if name == "UIDVALIDITY" else b"12"]
    def shutdown(self): pass

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [b"11"]
        return "OK", [(b"11", raw("Hello")), b")"]


def test_inbox_starts_from_now_and_reads_each_email_once(monkeypatch):
    monkeypatch.setattr(mail.imaplib, "IMAP4_SSL", FakeIMAP)
    box = mail.Mailbox("a@b.com", "p")
    assert box.fetch("") == ([], "7:11")
    emails, cursor = box.fetch("7:10")
    assert [email.text for email in emails] == ["Hello"] and cursor == "7:11"
    assert box.fetch("7:11") == ([], "7:11")


def test_a_broken_email_is_skipped_and_a_server_error_is_not(monkeypatch):
    class Broken(FakeIMAP):
        def uid(self, command, *args):
            if command == "SEARCH":
                return "OK", [b"11 12"]
            return "OK", [(b"x", b"From: =?utf-8?q?a=0Ab?= <x@y.com>\r\n\r\nHi" if args[0] == "11" else raw("Hello"))]
    monkeypatch.setattr(mail.imaplib, "IMAP4_SSL", Broken)
    emails, cursor = mail.Mailbox("a@b.com", "p").fetch("7:10")
    assert [email.text for email in emails] == ["Hello"] and cursor == "7:12"

    class Down(FakeIMAP):
        def uid(self, command, *args):
            return ("OK", [b"11"]) if command == "SEARCH" else ("NO", [b"[UNAVAILABLE]"])
    monkeypatch.setattr(mail.imaplib, "IMAP4_SSL", Down)
    with pytest.raises(MailboxError):
        mail.Mailbox("a@b.com", "p").fetch("7:10")


def test_connections_check_who_they_are_talking_to(monkeypatch):
    contexts = []

    def refuse(*args, context=None, ssl_context=None, **kwargs):
        contexts.append(context or ssl_context)
        raise OSError
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", refuse)
    monkeypatch.setattr(mail.imaplib, "IMAP4_SSL", refuse)
    box = mail.Mailbox("a@b.com", "p")
    for attempt in (lambda: box.fetch(""), lambda: box.send("x@y.com", "s", "b", "<1@b>", [])):
        with pytest.raises(MailboxError):
            attempt()
    assert all(context.check_hostname and context.verify_mode == mail.ssl.CERT_REQUIRED for context in contexts)


def test_sending_builds_a_threaded_email_and_hides_the_password(monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, *args, **kwargs): pass
        def login(self, *args): pass
        def send_message(self, email): sent.append(email)
        def close(self): pass
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTP)
    box = mail.Mailbox("a@b.com", "hunter2", "Chris")
    box.send("x@y.com", "Re: hi", "Body", box.new_id(), ["<1@b.com>", "<2@b.com>"])
    assert sent[0]["In-Reply-To"] == "<2@b.com>" and sent[0]["From"] == "Chris <a@b.com>"
    assert "hunter2" not in repr(box)

    FakeSMTP.login = lambda self, *args: (_ for _ in ()).throw(mail.smtplib.SMTPAuthenticationError(535, b"hunter2"))
    with pytest.raises(MailboxError) as error:
        box.send("x@y.com", "hi", "Body", "<3@b.com>", [])
    assert "hunter2" not in str(error.value)


# --- moving from the old database ---

def test_old_drafts_are_kept(tmp_path):
    path = tmp_path / "old.sqlite"
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE companies (id INTEGER PRIMARY KEY, domain TEXT, name TEXT, campaign TEXT, source TEXT,
            sector TEXT, details TEXT, status TEXT, attempts INTEGER, score INTEGER, research TEXT, created_at TEXT);
        CREATE TABLE contacts (id INTEGER PRIMARY KEY, company_id INTEGER, name TEXT, role TEXT, email TEXT UNIQUE,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE drafts (id INTEGER PRIMARY KEY, company_id INTEGER, campaign TEXT, subject TEXT, body TEXT,
            original_subject TEXT, original_body TEXT, status TEXT, telegram_message_id INTEGER,
            edit_prompt_id INTEGER, created_at TEXT);
        CREATE TABLE decisions (id INTEGER PRIMARY KEY, draft_id INTEGER, action TEXT, created_at TEXT);
        INSERT INTO companies (id, domain) VALUES (5, 'a.com'), (6, 'b.com'), (7, 'c.com');
        INSERT INTO drafts VALUES (1, 5, 'c', 's', 'Hi {first_name},', 's', 'b', 'pending', 9, NULL, '2026-12-31'),
                                  (2, 6, 'c', 's', 'b', 's', 'b', 'rejected', 10, NULL, '2026-12-31'),
                                  (3, 7, 'c', 's', 'b', 's', 'b', 'approved', 11, NULL, '2026-12-31');
        INSERT INTO decisions VALUES (1, 2, 'reject', '2026-12-31');""")
    old.commit()
    for _ in range(2):  # opening it again changes nothing
        db = connect(path)
        rows = db.execute("SELECT * FROM messages ORDER BY id").fetchall()
        assert [(r["body"], r["status"], r["telegram_message_id"]) for r in rows] == [
            ("Hi there,", "pending", 9), ("b", "cancelled", 10), ("b", "pending", None)]
        assert db.execute("SELECT message_id FROM decisions").fetchone()[0] == 2
        db.close()
