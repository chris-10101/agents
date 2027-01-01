import json

import httpx
import pytest

from core.llm import LLM
from sales import daily_run
from tests.helpers import CAMPAIGN, FakePeople, Source, claude
from tools.leads import LeadSourceError
from tools.people import Person, ProspeoPeople


@pytest.fixture
def run(db, sites, settings):
    settings["mode"] = "live"

    def go(people, domains=("a.com",)):
        return daily_run.run(db, LLM(db, claude()), Source(list(domains)), CAMPAIGN, people)
    return go


def contacts(db):
    return [tuple(row) for row in db.execute("SELECT name, role, email, source FROM contacts")]


def test_best_person_with_an_email_is_contacted(db, run):
    assert "1 started" in run(FakePeople({"p0": "ann@a.com", "p1": "sam@a.com"}))
    assert contacts(db) == [("Sam Jones", "Head of People", "sam@a.com", "Test database")]
    assert db.execute("SELECT mode FROM sequences").fetchone()[0] == "live"


def test_next_person_is_tried_if_the_first_has_no_email(db, run):
    run(FakePeople({"p0": "ann@a.com"}))
    assert contacts(db)[0][0] == "Ann Lee"


def test_a_miss_is_reported_and_not_paid_for_again(db, run):
    people = FakePeople({})
    assert "nobody we could find" in run(people)
    run(people)
    assert people.asked == ["a.com"]
    # Contacts are checked first, so nothing was spent looking into the company.
    assert db.execute("SELECT COUNT(*) FROM costs WHERE purpose = 'investigate'").fetchone()[0] == 0


@pytest.mark.parametrize("value", ["sam@a.com", "a.com"])
def test_opted_out_people_are_never_saved(db, run, value):
    db.execute("INSERT INTO opt_outs (value) VALUES (?)", (value,))
    run(FakePeople({"p1": "sam@a.com"}))
    assert contacts(db) == []


def test_same_person_is_not_contacted_through_two_companies(db, run):
    run(FakePeople({"p1": "sam@group.com"}), ["a.com", "b.com"])
    assert len(contacts(db)) == 1


def test_no_credits_stops_with_a_reason(run):
    class Empty(FakePeople):
        def search(self, domain):
            raise LeadSourceError("Prospeo: INSUFFICIENT_CREDITS")
    assert "INSUFFICIENT_CREDITS" in run(Empty({}))


def test_test_mode_uses_no_credits(db, run, settings):
    settings["mode"] = "test"
    people = FakePeople({"p1": "sam@a.com"})
    assert "1 started" in run(people) and people.asked == []


def prospeo(answer, seen):
    def respond(request):
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(400 if answer.get("error") else 200, json=answer)
    return ProspeoPeople("k", httpx.Client(transport=httpx.MockTransport(respond)))


def test_prospeo_search():
    seen = []
    person = {"person_id": "x", "full_name": "Sam Jones", "current_job_title": "HR", "linkedin_url": "u",
              "location": {"country": "United Kingdom"}}
    answer = {"error": False, "results": [{"person": person}, {"person": {"person_id": "no-title"}}]}
    assert prospeo(answer, seen).search("a.com") == [Person("x", "Sam Jones", "HR", "United Kingdom", "u")]
    assert seen[0][0] == "/search-person" and seen[0][1]["filters"]["company"] == {"websites": {"include": ["a.com"]}}
    assert prospeo({"error": True, "error_code": "NO_RESULTS"}, []).search("a.com") == []


@pytest.mark.parametrize("email, expected", [
    ({"status": "VERIFIED", "email": "Sam@a.com"}, "sam@a.com"), ({"status": "UNAVAILABLE", "email": None}, None),
    ({"status": "VERIFIED", "email": "sam.***@a.com"}, None), ({"status": "VERIFIED", "email": "sam@gmail.com"}, None)])
def test_only_verified_work_emails_are_used(email, expected):
    seen = []
    people = prospeo({"error": False, "person": {"email": email}}, seen)
    assert people.email(Person("x", "Sam", "HR", "", None)) == expected
    assert seen[0][1]["only_verified_email"] is True and seen[0][1]["enrich_mobile"] is False
    assert prospeo({"error": True, "error_code": "NO_MATCH"}, []).email(Person("x", "S", "H", "", None)) is None
