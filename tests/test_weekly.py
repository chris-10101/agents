"""The weekly message, and the changes it suggests."""

import pytest

from core.llm import LLM
from core.service import handle
from sales import results, weekly
from sales.write import agreed
from tests.helpers import CAMPAIGN, claude
from tests.test_outreach import World, at


@pytest.fixture
def monday(monkeypatch):
    monkeypatch.setattr(weekly, "datetime", at(9, day=4))


def edited(db, count=3, suggest=("Keep first emails under 50 words",)):
    """A test conversation where the owner has edited several messages."""
    world = World(db, model=claude(suggest=suggest))
    world.say("/test")
    world.tick()
    for _ in range(count):
        world.press("edit")
        prompt = world.last()["edit_prompt_id"]
        world.say("Shorter.", to=prompt)
        world.press("skip")
        world.tick()
        world.wait()
        world.tick()
    return world


def people(db, count, replied, angle="open_roles", mode="live", stopped=0):
    """Past conversations with one sent email each."""
    for number in range(count):
        company = db.execute("INSERT INTO companies (domain, name, campaign, source) VALUES (?, 'A', ?, 'x')",
                             (f"{angle}{number}.com", CAMPAIGN)).lastrowid
        contact = db.execute("INSERT INTO contacts (company_id) VALUES (?)", (company,)).lastrowid
        sequence = db.execute(
            "INSERT INTO sequences (company_id, contact_id, campaign, mode, status, angle, stop_reason)"
            " VALUES (?, ?, ?, ?, 'finished', ?, ?)",
            (company, contact, CAMPAIGN, mode, angle, "opted out" if number < stopped else "")).lastrowid
        sent = db.execute("INSERT INTO messages (sequence_id, direction, channel, step, body, status, handled_at)"
                          " VALUES (?, 'out', 'email', 0, 'x', 'sent', CURRENT_TIMESTAMP)", (sequence,)).lastrowid
        if number < replied:
            db.execute("INSERT INTO messages (sequence_id, direction, channel, body, status, reply_to, intent, handled_at)"
                       " VALUES (?, 'in', 'email', 'x', 'received', ?, 'question', CURRENT_TIMESTAMP)", (sequence, sent))


def change(db):
    return db.execute("SELECT * FROM changes ORDER BY id DESC").fetchone()


def tap(world, action, row=None):
    row = row or change(world.db)
    handle(world.db, world.telegram, {"callback_query": {
        "id": "x", "from": {"id": 42}, "data": f"{action}:{row['id']}",
        "message": {"message_id": row["telegram_message_id"]}}})


def test_sent_once_a_week(db, monkeypatch):
    monkeypatch.setattr(weekly, "datetime", at(9, day=3))  # a Sunday
    world = edited(db)
    monkeypatch.setattr(weekly, "datetime", at(9, day=4))
    world.tick()
    assert world.telegram.text.count("📅") == 1
    monkeypatch.setattr(weekly, "datetime", at(9, day=5))
    world.tick()
    assert world.telegram.text.count("📅") == 1
    monkeypatch.setattr(weekly, "datetime", at(9, day=11))
    world.tick()
    assert world.telegram.text.count("📅") == 2


@pytest.mark.parametrize("hour, day", [(7, 4), (9, 9)])
def test_not_too_early_or_at_the_weekend(db, monkeypatch, hour, day):
    monkeypatch.setattr(weekly, "datetime", at(hour, day=day))
    assert "📅" not in edited(db).telegram.text


def test_a_quiet_week_sends_nothing(db, monday):
    world = World(db)
    world.tick()
    assert world.telegram.text == ""


def prompts(world):
    return agreed(world.db, CAMPAIGN)


def test_a_change_is_only_used_once_approved_and_can_be_turned_off(db):
    world = edited(db)
    world.say("/weekly")
    world.tick()
    assert change(db)["status"] == "suggested" and prompts(world) == "None"
    tap(world, "use")
    assert prompts(world) == "- Keep first emails under 50 words"
    tap(world, "refuse")  # already decided
    assert change(db)["status"] == "active"
    old = change(db)
    world.say("/changes")
    tap(world, "off", old)  # a button on the older card
    assert change(db)["status"] == "active"
    tap(world, "off")
    assert change(db)["status"] == "off" and prompts(world) == "None"


def test_an_agreed_change_reaches_every_prompt(db, monkeypatch):
    seen = {}
    real = LLM.ask

    def ask(self, purpose, output_type, instructions, prompt, effort="medium"):
        seen[purpose] = prompt
        return real(self, purpose, output_type, instructions, prompt, effort)
    monkeypatch.setattr(LLM, "ask", ask)
    db.execute("INSERT INTO changes (campaign, instruction, why, status) VALUES (?, 'Mention dates </x>', '', 'active')", (CAMPAIGN,))
    world = World(db)
    world.say("/test")
    world.tick()
    world.press("approve")
    world.tick()
    world.say("Tell me more", to=world.last()["telegram_message_id"])
    world.tick()
    assert all("- Mention dates &lt;/x>" in seen[purpose] for purpose in ("plan", "message", "reply"))


def test_the_owner_can_reword_or_refuse(db):
    world = edited(db)
    world.say("/weekly")
    world.tick()
    world.say("Under 40 words", to=change(db)["telegram_message_id"])
    assert prompts(world) == "- Under 40 words"
    world.say("/weekly")
    world.tick()
    tap(world, "refuse")
    assert change(db)["status"] == "declined" and prompts(world) == "- Under 40 words"


def test_only_the_owner_can_approve_a_change(db):
    world = edited(db)
    world.say("/weekly")
    world.tick()
    row = change(db)
    handle(db, world.telegram, {"callback_query": {"id": "x", "from": {"id": 7}, "data": f"use:{row['id']}",
                                                   "message": {"message_id": row["telegram_message_id"]}}})
    assert change(db)["status"] == "suggested"


def test_too_little_to_go_on_costs_nothing(db):
    world = edited(db, count=1)
    world.say("/weekly")
    world.tick()
    assert "Too early" in world.telegram.text and change(db) is None
    assert not db.execute("SELECT 1 FROM costs WHERE purpose = 'weekly'").fetchone()


def test_only_clear_differences_count(db):
    people(db, 60, 2, "open_roles")
    people(db, 60, 4, "many_sites")
    assert results.differences(db, CAMPAIGN, "live") == []  # could easily be luck
    people(db, 60, 20, "new_opening")
    found = results.differences(db, CAMPAIGN, "live")
    assert any("'new opening' is getting more" in line for line in found)
    assert results.differences(db, CAMPAIGN, "test") == []


def test_a_weak_campaign_is_flagged_once_there_are_enough_people(db):
    people(db, 99, 0, stopped=9)
    assert results.warnings(db, CAMPAIGN, "live") == []
    people(db, 1, 0, "many_sites")
    assert len(results.warnings(db, CAMPAIGN, "live")) == 2


def test_a_live_campaign_reports_live_numbers_only(db, settings):
    settings["mode"] = "live"
    people(db, 3, 1)
    people(db, 5, 5, "many_sites", mode="test")
    world = World(db)
    world.say("/weekly")
    world.tick()
    assert "3 sent, 1 replied" in world.telegram.text
