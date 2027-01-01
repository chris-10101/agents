"""Approving the day's messages together."""

import json

import pytest

from core.service import handle
from sales import outreach
from sales import sequence as rules
from tests.helpers import CAMPAIGN, OWNER, STEPS, FakeMailbox, claude
from tests.test_outreach import World, at, incoming, start_live


@pytest.fixture
def group(db, settings, monkeypatch):
    """Seven live emails, written before the working day starts."""
    settings["mode"] = "live"
    monkeypatch.setattr(outreach, "datetime", at(7))
    world = None
    for number in range(7):
        world = start_live(db, world.mailbox if world else FakeMailbox(), f"c{number}.com", f"p@c{number}.com")
    monkeypatch.setattr(outreach, "datetime", at(8))
    world.telegram.calls.clear()
    world.tick()
    return world


def cards_of(world):
    """Group cards, as (card number, text, buttons), oldest first."""
    found = []
    for number, (method, params) in enumerate(world.telegram.calls, 1):
        rows = params.get("reply_markup", {}).get("inline_keyboard", [])
        if method == "sendMessage" and any(b["callback_data"].startswith("open:") for row in rows for b in row):
            found.append((number, params["text"], {b["text"]: b["callback_data"] for row in rows for b in row}))
    return found


def press(world, card, data, user=OWNER):
    handle(world.db, world.telegram, {"callback_query": {"id": "x", "from": {"id": user}, "data": data,
                                                         "message": {"message_id": card}}})


def statuses(world):
    return [row[0] for row in world.db.execute("SELECT status FROM messages ORDER BY id")]


def test_messages_wait_for_the_morning_then_come_in_groups_once_a_day(db, settings, monkeypatch, group):
    assert [text.count("\nSubject: ") for _, text, _ in cards_of(group)] == [5, 2]
    group.tick()
    assert len(cards_of(group)) == 2
    late = start_live(db, group.mailbox, "late.com", "p@late.com")
    assert cards_of(late) == []  # tomorrow's group
    monkeypatch.setattr(outreach, "datetime", at(8, day=7))
    late.tick()
    assert len(cards_of(late)) == 1


def test_no_groups_at_the_weekend(db, settings, monkeypatch):
    settings["mode"] = "live"
    monkeypatch.setattr(outreach, "datetime", at(10, day=9))
    assert cards_of(start_live(db, FakeMailbox())) == []


def test_every_word_that_will_be_sent_is_on_the_card(group):
    _, text, _ = cards_of(group)[0]
    body = group.last(1)["body"].split("\n\nChris\n")[0]
    assert text.count(body) == 5 and "signature and opt-out line" in text


def test_one_tap_approves_that_group_only(group):
    card, _, buttons = cards_of(group)[0]
    press(group, card, buttons["✅ Approve all 5"], user=666)
    assert set(statuses(group)) == {"pending"}
    press(group, card, buttons["✅ Approve all 5"])
    press(group, card, buttons["✅ Approve all 5"])
    assert statuses(group).count("approved") == 5
    assert group.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 5
    group.tick()
    assert len(group.mailbox.sent) == 1  # still spaced out


@pytest.mark.parametrize("text, expected", [
    ("skip 2 and 4", ["pending", "skipped", "pending", "skipped", "pending"]),
    ("Stop 1, 3", ["cancelled", "pending", "cancelled", "pending", "pending"]),
    ("skip all", ["skipped"] * 5),
    ("skip 9", ["pending"] * 5), ("skip", ["pending"] * 5), ("looks good", ["pending"] * 5)])
def test_leaving_some_out(group, text, expected):
    card, _, buttons = cards_of(group)[0]
    group.say(text, to=card)
    assert statuses(group)[:5] == expected
    press(group, card, "all:1")
    assert "pending" not in statuses(group)[:5]


def test_an_opened_or_edited_message_leaves_the_group(group):
    card, _, buttons = cards_of(group)[0]
    press(group, card, buttons["2"])
    assert group.last(2)["telegram_message_id"]
    group.press("edit", 2)
    group.say("Brand new text", to=group.last(2)["edit_prompt_id"])
    press(group, card, "all:1")
    assert statuses(group)[:5] == ["approved", "pending", "approved", "approved", "approved"]
    group.press("approve", 2)
    assert statuses(group)[1] == "approved"


def test_a_reply_after_grouping_is_not_approved_over(group):
    card, _, _ = cards_of(group)[0]
    rules.stop(group.db, 1, "opted out")
    press(group, card, "all:1")
    assert statuses(group)[:2] == ["cancelled", "approved"]


def test_replies_are_shown_at_once_and_alone(group):
    card, _, _ = cards_of(group)[0]
    press(group, card, "all:1")
    group.tick()
    group.mailbox.incoming = [incoming("Tell me more", sender="p@c0.com")]
    before = len(cards_of(group))
    group.tick()
    assert "Tell me more" in group.telegram.text and "Suggested answer" in group.telegram.text
    assert len(cards_of(group)) == before


def test_steps_done_by_hand_are_grouped_apart(db, settings, monkeypatch):
    settings["mode"] = "live"
    monkeypatch.setattr(outreach, "datetime", at(7))
    world = start_live(db, FakeMailbox(), "a.com", "p@a.com", claude(steps=STEPS))
    world = start_live(db, world.mailbox, "b.com", "p@b.com")
    monkeypatch.setattr(outreach, "datetime", at(9))
    world.tick()
    emails, by_hand = cards_of(world)
    assert "1 email" in emails[1] and "1 LinkedIn or phone step" in by_hand[1]
    press(world, by_hand[0], by_hand[2]["✅ I've done 1"])
    assert world.last(1)["status"] == "sent" and world.last(2)["status"] == "pending"
    press(world, by_hand[0], by_hand[2]["1"])  # open it, to record what they said
    world.say("Happy to talk", to=world.last(1)["telegram_message_id"])
    assert world.db.execute("SELECT COUNT(*) FROM messages WHERE direction = 'in'").fetchone()[0] == 1


def test_review_shows_everything_waiting_and_retires_old_cards(db):
    world = World(db)
    world.say("/review")
    assert "Nothing is waiting" in world.telegram.text
    world.say("/test")
    world.tick()
    old = world.last()["telegram_message_id"]
    world.say("/review")
    assert len(cards_of(world)) == 1
    world.press("approve", card=old)
    assert world.last()["status"] == "pending"
    world.say("/review")
    first, second = cards_of(world)
    press(world, first[0], "all:1")
    assert world.last()["status"] == "pending"
    press(world, second[0], "all:2")
    assert world.last()["status"] == "sent"


def test_a_message_too_long_for_a_group_is_shown_alone(group):
    group.db.execute("UPDATE messages SET body = ?, review_id = NULL WHERE id = 1", ("x" * 3700,))
    group.say("/review")
    assert all("xxxx" not in text for _, text, _ in cards_of(group)[2:])
    group.tick()
    assert group.last(1)["telegram_message_id"]
