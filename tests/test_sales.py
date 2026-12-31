import json

import httpx
import pytest
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage

from core import config
from core.db import connect, spent_today
from core.llm import LLM, BadAnswer
from core.telegram import Telegram, TelegramError
from integrations import website
from integrations.leads import Apollo, CsvFile, Lead, LeadPage, LeadSourceError, Prospeo, clean_domain
from integrations.website import Page
from sales import daily_run, research
from sales.telegram_listener import handle

CAMPAIGN = "gohire/franchise"
OWNER = 42


@pytest.fixture
def db():
    return connect(":memory:")


@pytest.fixture
def sites(monkeypatch):
    monkeypatch.setattr(research.research_companies, "__defaults__",
                        (lambda domain: [Page(f"https://{domain}/", "Jobs in Leeds and York")],))


def claude(score=80, body="Hi {first_name},\n\nYou have roles in Leeds and York."):
    def answer(messages, info):
        prompt = str(messages)
        if "<website_pages>" in prompt:
            data = {"summary": "Runs gyms", "score": score, "reasons": ["Five sites"], "hook": "Leeds and York",
                    "evidence": [{"claim": "Real", "url": "https://a.com/"},
                                 {"claim": "Made up", "url": "https://nowhere.com/"}]}
        else:
            data = {"subject": "Hiring in Leeds", "body": body}
        return ModelResponse(parts=[TextPart(json.dumps(data))],
                             usage=RequestUsage(input_tokens=1000, output_tokens=500))
    return FunctionModel(answer, profile={"supports_json_schema_output": True})


class Source:
    def __init__(self, *pages):
        self.pages, self.asked = pages, []

    def fetch(self, search, page):
        self.asked.append(page)
        leads = [Lead(d, d) for d in self.pages[page - 1]]
        return LeadPage(leads, page < len(self.pages))


class FakeTelegram(Telegram):
    def __init__(self):
        self.owner_id, self.calls = OWNER, []

    def call(self, method, **params):
        self.calls.append((method, params))
        return {"message_id": len(self.calls)}


def press(action, draft_id=1, user=OWNER):
    return {"update_id": 1, "callback_query": {"id": "x", "from": {"id": user}, "data": f"{action}:{draft_id}",
                                               "message": {"message_id": 1}}}


def reply(text, to, user=OWNER):
    return {"update_id": 2, "message": {"from": {"id": user}, "chat": {"type": "private"}, "text": text,
                                        "reply_to_message": {"message_id": to}}}


# --- the whole run ---

def test_run_finds_researches_and_drafts(db, sites):
    summary = daily_run.run(db, LLM(db, claude()), Source(["a.com", "b.com"]), CAMPAIGN)
    assert "2 found, 2 researched, 2 drafted" in summary
    draft = db.execute("SELECT * FROM drafts").fetchone()
    assert "GoHire" in draft["body"] and "won't email you again" in draft["body"]
    evidence = json.loads(db.execute("SELECT research FROM companies WHERE domain='a.com'").fetchone()[0])["evidence"]
    assert [e["claim"] for e in evidence] == ["Real"]
    assert spent_today(db) == pytest.approx(4 * (1000 * 4 + 500 * 20) / 1e6)


def test_running_twice_repeats_nothing_and_keeps_daily_limit(db, sites):
    domains = [f"c{i}.com" for i in range(12)]
    for _ in range(2):
        daily_run.run(db, LLM(db, claude()), Source(domains), CAMPAIGN)
    assert db.execute("SELECT COUNT(*) FROM companies").fetchone()[0] == 12
    assert db.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 5


def test_low_scores_are_not_drafted(db, sites):
    daily_run.run(db, LLM(db, claude(score=40)), Source(["a.com"]), CAMPAIGN)
    assert db.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 0


def test_search_continues_from_the_next_page(db, sites):
    source = Source([f"p{i}.com" for i in range(15)], ["q.com"])
    daily_run.run(db, LLM(db, claude()), source, CAMPAIGN)
    daily_run.run(db, LLM(db, claude()), source, CAMPAIGN)
    assert source.asked == [1, 2]


def test_customers_and_opt_outs_are_skipped(db, sites):
    db.execute("INSERT INTO opt_outs (value) VALUES ('no.com')")

    class Named:
        def fetch(self, search, page):
            return LeadPage([Lead("Bubble CiTea Ltd", "bubble.com"), Lead("No", "no.com")], False)
    assert "0 found" in daily_run.run(db, LLM(db, claude()), Named(), CAMPAIGN)


def test_unreadable_site_is_retried_once_then_dropped(db, monkeypatch):
    monkeypatch.setattr(research.research_companies, "__defaults__", (lambda domain: [],))
    for expected in ("new", "failed"):
        daily_run.run(db, LLM(db, claude()), Source(["a.com"]), CAMPAIGN)
        assert db.execute("SELECT status FROM companies").fetchone()[0] == expected


# --- Claude ---

def test_spend_cap_stops_before_calling(db, sites, monkeypatch):
    monkeypatch.setattr(config, "DAILY_SPEND_CAP_USD", 0.01)
    summary = daily_run.run(db, LLM(db, claude()), Source(["a.com"]), CAMPAIGN)
    assert "Daily cap" in summary and spent_today(db) == 0
    assert db.execute("SELECT status FROM companies").fetchone()[0] == "new"


def test_no_credit_stops_the_run_and_keeps_leads(db, sites):
    def broke(messages, info):
        raise ModelHTTPError(400, "claude", {"error": {"message": "Your credit balance is too low"}})
    model = FunctionModel(broke, profile={"supports_json_schema_output": True})
    summary = daily_run.run(db, LLM(db, model), Source(["a.com", "b.com"]), CAMPAIGN)
    assert "credit balance is too low" in summary
    assert {r[0] for r in db.execute("SELECT status FROM companies")} == {"new"}


def test_unusable_answers_are_still_costed(db):
    model = FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("not json")],
                          usage=RequestUsage(input_tokens=100, output_tokens=100)),
                          profile={"supports_json_schema_output": True})
    with pytest.raises(BadAnswer):
        LLM(db, model).ask("research", research.Research, "x", "y")
    row = db.execute("SELECT * FROM costs").fetchone()
    assert row["output_tokens"] == 200


def test_real_claude_request_is_accepted_by_the_sdk(db):
    """Builds the actual HTTP request, to catch settings this model rejects."""
    import httpx2
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.providers.anthropic import AnthropicProvider
    seen = {}

    def respond(request):
        seen.update(json.loads(request.content))
        text = json.dumps({"summary": "s", "score": 7, "reasons": ["r"], "evidence": [], "hook": ""})
        return httpx2.Response(200, json={
            "id": "m", "type": "message", "role": "assistant", "model": config.MODEL, "stop_reason": "end_turn",
            "stop_sequence": None, "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": 10, "output_tokens": 5}})
    provider = AnthropicProvider(api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)))
    result = LLM(db, AnthropicModel(config.MODEL, provider=provider)).ask("t", research.Research, "i", "p")
    assert result.score == 7
    assert seen["model"] == "claude-opus-5-6"
    assert seen["output_config"]["effort"] == "medium"
    assert seen["output_config"]["format"]["type"] == "json_schema"
    assert "temperature" not in seen and "tool_choice" not in seen


# --- Telegram ---

@pytest.fixture
def drafted(db, sites):
    daily_run.run(db, LLM(db, claude()), Source(["a.com"]), CAMPAIGN)
    return db


def deliver(db):
    telegram = FakeTelegram()
    daily_run.deliver(db, telegram)  # becomes message 1
    return telegram


def status(db):
    return db.execute("SELECT status FROM drafts WHERE id = 1").fetchone()[0]


def test_drafts_are_delivered_once(drafted):
    telegram = FakeTelegram()
    daily_run.deliver(drafted, telegram)
    daily_run.deliver(drafted, telegram)
    assert len(telegram.calls) == 1
    assert "Subject: Hiring in Leeds" in telegram.calls[0][1]["text"]


@pytest.mark.parametrize("action, expected", [("approve", "approved"), ("reject", "rejected")])
def test_decisions_are_saved_once(drafted, action, expected):
    telegram = deliver(drafted)
    handle(drafted, telegram, press(action))
    handle(drafted, telegram, press("reject"))
    assert status(drafted) == expected
    assert drafted.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 1


def test_strangers_are_ignored(drafted):
    telegram = FakeTelegram()
    handle(drafted, telegram, press("approve", user=666))
    handle(drafted, telegram, reply("hello", 1, user=666))
    assert status(drafted) == "pending" and telegram.calls == []


def test_edit_keeps_the_original(drafted):
    telegram = deliver(drafted)
    handle(drafted, telegram, press("edit"))  # its prompt is message 2
    handle(drafted, telegram, reply("Subject: New one\n\nNew body", to=2))
    draft = drafted.execute("SELECT * FROM drafts").fetchone()
    assert (draft["subject"], draft["body"], draft["status"]) == ("New one", "New body", "pending")
    assert draft["original_subject"] == "Hiring in Leeds"
    handle(drafted, telegram, press("approve"))  # the old message must no longer work
    assert status(drafted) == "pending"


def test_long_background_never_cuts_the_email(drafted):
    drafted.execute("UPDATE companies SET research = json_set(research, '$.summary', ?)", ("x" * 9000,))
    text = daily_run.format_draft(drafted, 1)
    assert len(text) <= 4096 and text.endswith("won't email you again.")


def test_telegram_errors_never_show_the_token():
    def fail(request):
        raise httpx.ConnectError(f"cannot reach {request.url}")
    telegram = Telegram("SECRET", 1, httpx.Client(transport=httpx.MockTransport(fail)))
    with pytest.raises(TelegramError) as error:
        telegram.send("hi")
    assert "SECRET" not in str(error.value)
    assert error.value.__suppress_context__


# --- lead sources ---

def search():
    return config.load_campaign(CAMPAIGN)[1].search


def client(status, data, seen):
    def respond(request):
        seen.append(request)
        return httpx.Response(status, json=data)
    return httpx.Client(transport=httpx.MockTransport(respond))


def test_prospeo():
    seen = []
    data = {"error": False, "results": [{"company": {"name": "A", "domain": "a.com", "job_postings": {
        "active_count": 9, "active_titles": ["Chef"]}}}], "pagination": {"total_page": 2}}
    page = Prospeo("k", client(200, data, seen)).fetch(search(), 1)
    assert page.has_more and page.leads == [Lead("A", "a.com", {"open_jobs": 9, "job_titles": ["Chef"]})]
    filters = json.loads(seen[0].content)["filters"]
    assert filters["company_job_posting_quantity"] == {"min": 5, "max": 5000}


def test_prospeo_errors():
    empty = Prospeo("k", client(400, {"error": True, "error_code": "NO_RESULTS"}, [])).fetch(search(), 1)
    assert empty.leads == []
    with pytest.raises(LeadSourceError, match="INSUFFICIENT_CREDITS"):
        Prospeo("k", client(400, {"error": True, "error_code": "INSUFFICIENT_CREDITS"}, [])).fetch(search(), 1)


def test_apollo():
    seen = []
    data = {"organizations": [{"name": "A", "primary_domain": "a.com"}], "pagination": {"total_pages": 1}}
    page = Apollo("k", client(200, data, seen)).fetch(search(), 1)
    assert page == LeadPage([Lead("A", "a.com")], False)
    assert seen[0].url.params.get_list("organization_num_employees_ranges[]")[0] == "51,100"
    with pytest.raises(LeadSourceError):
        Apollo("k", client(403, {"error": "paid plans only"}, [])).fetch(search(), 1)


def test_csv(tmp_path):
    path = tmp_path / "leads.csv"
    path.write_text("Name,Website,City\nA,https://www.a.com/x,Leeds\nNo site,,York\n")
    assert CsvFile(path).fetch(search(), 1).leads == [Lead("A", "a.com", {"city": "Leeds"})]


def test_clean_domain():
    assert clean_domain("https://www.Example.co.uk/about") == "example.co.uk"
    assert clean_domain("not a site") is None


# --- websites ---

def site(pages, monkeypatch):
    monkeypatch.setattr(website, "is_public_host", lambda host: True)

    def respond(request):
        body = pages.get(str(request.url))
        if body is None:
            return httpx.Response(404)
        if body.startswith("->"):
            return httpx.Response(302, headers={"location": body[2:]})
        kind = "text/plain" if request.url.path == "/robots.txt" else "text/html"
        return httpx.Response(200, headers={"content-type": kind}, text=body)
    return httpx.Client(transport=httpx.MockTransport(respond))


def test_website_reads_useful_pages(monkeypatch):
    pages = {"https://a.com/": '<script>x()</script>Home <a href="/careers">Jobs</a><a href="/private/about">'
                               '</a><a href="/blog">Blog</a><a href="https://other.com/careers">x</a>',
             "https://a.com/careers": "Roles in Leeds", "https://a.com/private/about": "Hidden",
             "https://a.com/robots.txt": "User-agent: *\nDisallow: /private"}
    result = website.read_company_site("a.com", site(pages, monkeypatch))
    assert [p.url for p in result] == ["https://a.com/", "https://a.com/careers"]
    assert "x()" not in result[0].text


def test_website_never_follows_redirects_off_site(monkeypatch):
    client = site({"https://a.com/": "->http://127.0.0.1/admin", "http://127.0.0.1/admin": "secret"}, monkeypatch)
    assert website.read_company_site("a.com", client) == []


def test_private_addresses_are_refused():
    assert not website.is_public_host("localhost")
    assert not website.is_public_host("192.168.1.1")
