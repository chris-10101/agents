"""Looking at a company again before a follow-up."""

import json
from datetime import date

import pytest

from core import config, llm
from sales import outreach, refresh
from tests.helpers import STEPS, FakeMailbox, claude
from tests.test_outreach import at, start_live
from tools.website import Page

CAREERS = "https://lead.com/careers"
OLD = [{"claim": "Six jobs in Sheffield", "quote": "Six jobs open in Sheffield", "url": CAREERS,
        "why_it_matters": "x", "checked": "2026-01-01"},
       {"claim": "CVs by email", "quote": "Email your CV to jobs@lead.com", "url": CAREERS,
        "why_it_matters": "x", "checked": "2026-01-01"}]
NEW = {"claim": "Opening in Hull", "quote": "Our Hull site opens in June", "url": CAREERS, "why_it_matters": "x"}
TODAY = date.today().isoformat()


@pytest.fixture
def follow_up(db, settings, monkeypatch):
    """Returns a function that makes a follow-up due, with old research and this website and answer."""
    settings["mode"] = "live"
    monkeypatch.setattr(outreach, "datetime", at(10))

    def make(site="Email your CV to jobs@lead.com. Our Hull site opens in June.", old=OLD, **fresh):
        world = start_live(db, FakeMailbox(), model=claude(steps=STEPS[1:], fresh=fresh))
        world.press("approve")
        world.tick()
        research = json.loads(db.execute("SELECT research FROM companies").fetchone()[0])
        db.execute("UPDATE companies SET research = ?", (json.dumps({**research, "findings": old}),))
        pages = [Page(CAREERS, site)] if site else []
        monkeypatch.setattr(refresh.refresh_due, "__defaults__", (lambda domain: pages, lambda url: None))
        world.wait()
        return world
    return make


def research(world):
    return json.loads(world.db.execute("SELECT research FROM companies").fetchone()[0])


def calls(world, purpose="refresh"):
    return world.db.execute("SELECT COUNT(*) FROM costs WHERE purpose = ?", (purpose,)).fetchone()[0]


def test_gone_findings_are_dropped_and_new_ones_come_first(follow_up):
    world = follow_up(new_findings=[NEW], changed="They are opening in Hull.")
    plans = calls(world, "plan")
    world.tick()
    found = research(world)
    assert [f["claim"] for f in found["findings"]] == ["Opening in Hull", "CVs by email"]
    assert {f["checked"] for f in found["findings"]} == {TODAY}
    assert found["looked_again"] == {"on": TODAY, "changed": "They are opening in Hull."}
    assert calls(world, "plan") == plans + 1 and world.last()["status"] == "pending"


def test_made_up_findings_are_not_kept(follow_up):
    world = follow_up(new_findings=[{**NEW, "quote": "Our Paris site opens in June"}])
    world.tick()
    assert [f["claim"] for f in research(world)["findings"]] == ["CVs by email"]


def test_claude_can_drop_a_finding_that_is_out_of_date(follow_up):
    world = follow_up(outdated=[2, 9])
    world.tick()
    assert research(world)["findings"] == []


def test_an_unreadable_site_keeps_what_we_had_without_calling_it_checked(follow_up):
    world = follow_up(site="")
    world.tick()
    assert [f["checked"] for f in research(world)["findings"]] == ["2026-01-01"] * 2
    world.tick()
    assert calls(world) == 1  # not tried again every 15 minutes


def test_recent_research_is_not_repeated(follow_up):
    world = follow_up(old=[{**OLD[1], "checked": TODAY}])
    world.tick()
    assert calls(world) == 0 and world.last()["step"] == 1


def test_a_long_wait_is_checked_and_planned_again(follow_up):
    """After 'try me in March' the plan is already made, so without this nothing would look again."""
    world = follow_up(changed="They have been sold.")
    world.db.execute("UPDATE sequences SET needs_plan = 0")
    plans = calls(world, "plan")
    world.tick()
    assert calls(world, "plan") == plans + 1


def test_with_no_budget_the_follow_up_waits_a_day_instead_of_using_old_facts(follow_up, monkeypatch):
    world = follow_up()
    before = world.last()["id"]
    monkeypatch.setattr(llm, "QUICK_LOOK", llm.QUICK_LOOK._replace(reserve_usd=config.DAILY_SPEND_CAP_USD + 1))
    world.tick()
    assert world.last()["id"] == before and "wait until tomorrow" in world.telegram.text
    assert world.db.execute("SELECT next_due > datetime('now', '+20 hours') FROM sequences").fetchone()[0]


def test_the_made_up_company_is_left_alone(follow_up):
    world = follow_up()
    world.db.execute("UPDATE companies SET source = 'pretend'")
    world.tick()
    assert calls(world) == 0
