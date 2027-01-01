"""Making something useful for each new lead, and only ever sending it with approval."""

import json

import pytest

from core import config, trust
from core.config import Offer
from core.llm import LLM
from sales import make, practice, write
from sales import trust as sales_trust
from tests.helpers import AGENT, OFFERS, FakeMailbox, FakeTelegram, claude, step
from tests.test_outreach import World, at, incoming, start_live
from tools.for_claude import Notebook
from tools.website import Page

URL, QUOTE = "https://harbourandsmoke.example/news", "Sheffield, we open our doors on 14 February"  # in the made-up findings
CONTENT = "Hiring plan for Sheffield\n\n- Head chef to start by 10am on 18 January\n" + "- One more useful step\n" * 10
MADE = {"offer": "opening_plan", "title": "A hiring plan for Sheffield", "taste": "The head chef needs to accept by Friday.",
        "content": CONTENT, "based_on": [{"quote": QUOTE, "url": URL}]}
PLANS = [step("email", 0, "opening_plan"), step("email", 3, "opening_plan")]


@pytest.fixture(autouse=True)
def can_make(settings, monkeypatch):
    settings["offers"] = {**OFFERS, "opening_plan": Offer(what="A plan", audience="New sites", when="First", campaigns="all", make="Work back"),
                          "advert_rewrite": Offer(what="An advert", audience="Anyone", when="First", campaigns="all", make="Rewrite it")}
    monkeypatch.setattr(config, "DAILY_SPEND_CAP_USD", 50)


def begin(db, made=MADE, **changes):
    world = World(db, model=claude(made=made, steps=PLANS, **changes))
    world.say("/test")
    world.tick()
    return world


def made(db):
    return json.loads(db.execute("SELECT made FROM companies ORDER BY id DESC").fetchone()[0])


def test_it_is_made_once_offered_and_shown_to_the_owner(db):
    world = begin(db)
    assert made(db)["title"] == MADE["title"] and world.last()["offer"] == "opening_plan"
    assert "🎁 Made for them: A hiring plan for Sheffield" in world.telegram.text and "Head chef to start" in world.telegram.text
    assert CONTENT.strip() not in world.last()["body"]
    world.step()
    world.tick()
    assert db.execute("SELECT COUNT(*) FROM costs WHERE purpose = 'make'").fetchone()[0] == 1


def test_saying_yes_gets_exactly_what_was_made(db):
    world = begin(db, answer="Hi {first_name},\n\nHere it is.\n\n{made}")
    world.press("approve")
    world.tick()
    world.say("Yes please, send it over", to=world.last()["telegram_message_id"])
    world.tick()
    answer = db.execute("SELECT * FROM messages WHERE reply_to IS NOT NULL AND direction = 'out'").fetchone()
    assert CONTENT.strip() in answer["body"] and answer["offer"] == "opening_plan"
    assert not answer["agrees_time"]  # the time is in the plan, not an agreement to talk


@pytest.mark.parametrize("change", [
    {"offer": "none"}, {"offer": "booking_link"}, {"offer": "made_up"}, {"content": "Too short"}, {"content": "x" * 5000},
    {"content": CONTENT + "https://evil.com"}, {"content": CONTENT + "{booking_link}"}, {"taste": ""}, {"based_on": []},
    {"based_on": [{"quote": "We are opening in Paris next year", "url": URL}]},
    {"based_on": [{"quote": QUOTE, "url": "https://elsewhere.com"}]}])
def test_nothing_is_offered_unless_it_is_sound(db, change):
    world = begin(db, {**MADE, **change})
    assert "content" not in made(db) and world.last()["offer"] == ""  # the message still goes ahead without it
    assert "🎁" not in world.telegram.text


def test_it_cannot_be_promised_or_filled_in_when_there_is_none(db):
    world = begin(db, {"offer": "none"}, body="Hi {first_name},\n\n{made}")
    assert "needs you" in world.telegram.text and world.last() is None
    campaign = config.load_campaign("gohire/franchise")[1]
    assert set(write.usable(campaign, {})) == set(OFFERS)
    assert set(write.usable(campaign, {"offer": "opening_plan"})) == {*OFFERS, "opening_plan"}


def test_real_leads_wait_a_day_when_money_runs_out_but_tests_carry_on(db, settings, monkeypatch):
    def broke(*args, **kwargs):
        raise make.SpendCapReached("Daily cap reached")
    monkeypatch.setattr(LLM, "investigate", broke)
    assert begin(db).last()["status"] == "pending"
    settings["mode"] = "live"
    monkeypatch.setattr("sales.outreach.datetime", at(10))
    world = start_live(db, FakeMailbox(), model=claude(steps=PLANS))
    assert "1 new lead will wait until tomorrow" in world.telegram.text
    assert db.execute("SELECT made FROM companies WHERE domain = 'lead.com'").fetchone()[0] is None
    assert world.sequence()["needs_plan"] and world.sequence()["next_due"] > world.sequence()["created_at"]


def test_it_never_goes_without_asking(db, settings, monkeypatch):
    settings["mode"] = "live"
    monkeypatch.setattr("sales.outreach.datetime", at(10))
    monkeypatch.setattr(practice, "passed", lambda db, campaign: True)
    for action in sales_trust.ACTIONS:
        trust._save(db, AGENT.id, action, "auto")
    world = start_live(db, FakeMailbox(), model=claude(made=MADE, steps=PLANS, answer="Hi {first_name},\n\n{made}"))
    assert world.last()["status"] == "pending"
    if world.last()["telegram_message_id"] is None:
        world.db.execute("UPDATE sequences SET show_next = 1")
        world.tick()
    world.press("approve")
    world.tick()
    world.mailbox.incoming = [incoming("Yes please")]
    world.tick()
    assert CONTENT.strip() in world.last()["body"] and world.last()["status"] == "pending"
    assert len(world.mailbox.sent) == 1
    db.execute("UPDATE sequences SET show_next = 0")
    db.execute("UPDATE messages SET telegram_message_id = NULL, offer = 'ideas' WHERE id = ?", (world.last()["id"],))
    campaign = config.load_campaign("gohire/franchise")[1]
    assert len(sales_trust.apply(db, FakeTelegram(), AGENT, campaign)) == 1  # other offers still can


def test_it_is_dropped_if_what_it_rests_on_has_gone(db):
    world = begin(db)
    notebook = Notebook()
    notebook.add(Page("https://harbourandsmoke.example/", "Home"))
    company = db.execute("SELECT * FROM companies").fetchone()
    make.out_of_date(db, company, notebook)
    assert made(db)["title"]  # that page wasn't read again, so nothing is known to have changed
    notebook.add(Page(URL, "Sheffield is now open"))
    world.press("approve")
    world.tick()
    make.out_of_date(db, company, notebook)
    assert made(db)["title"]  # already offered, so it has to be kept in case they say yes
    db.execute("UPDATE messages SET status = 'cancelled'")
    make.out_of_date(db, company, notebook)
    assert "title" not in made(db)
    make.out_of_date(db, db.execute("SELECT * FROM companies").fetchone(), notebook)  # nothing left to drop


def test_campaigns_that_make_nothing_cost_nothing(db, settings):
    settings["offers"] = OFFERS
    begin(db)
    assert db.execute("SELECT COUNT(*) FROM costs WHERE purpose = 'make'").fetchone()[0] == 0
