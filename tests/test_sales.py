import json
from concurrent.futures import ThreadPoolExecutor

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
from sales import cards, daily_run, investigate, research
from sales.find import find_companies
from sales.planner import plan_due
from sales.write import write_due
from tests.helpers import CAMPAIGN, QUOTE, Source, claude, plan
from tools import website
from tools.hiring_systems import hiring_system, seen_in
from tools.leads import Apollo, CsvFile, Lead, LeadPage, LeadSourceError, Prospeo, clean_domain
from tools.website import Page

# --- the whole run ---

def test_run_finds_researches_and_starts(db, sites):
    summary = daily_run.run(db, LLM(db, claude()), Source(["a.com", "b.com"]), CAMPAIGN)
    assert "2 found, 2 researched, 2 started" in summary
    evidence = json.loads(db.execute("SELECT research FROM companies WHERE domain='a.com'").fetchone()[0])["evidence"]
    assert [e["claim"] for e in evidence] == ["Real"]
    # Per company: one research call, then two requests to investigate.
    assert spent_today(db) == pytest.approx(6 * (1000 * 4 + 500 * 20) / 1e6)


def test_running_twice_repeats_nothing_and_keeps_daily_limit(db, sites):
    domains = [f"c{i}.com" for i in range(12)]
    for _ in range(2):
        daily_run.run(db, LLM(db, claude()), Source(domains), CAMPAIGN)
    assert db.execute("SELECT COUNT(*) FROM companies").fetchone()[0] == 12
    assert db.execute("SELECT COUNT(*) FROM sequences").fetchone()[0] == 5


def test_low_scores_are_not_contacted(db, sites):
    daily_run.run(db, LLM(db, claude(score=40)), Source(["a.com"]), CAMPAIGN)
    assert db.execute("SELECT COUNT(*) FROM sequences").fetchone()[0] == 0


def test_search_continues_from_the_next_page(db, sites):
    source = Source([f"p{i}.com" for i in range(15)], ["q.com"])
    daily_run.run(db, LLM(db, claude()), source, CAMPAIGN)
    daily_run.run(db, LLM(db, claude()), source, CAMPAIGN)
    assert source.asked == [1, 2]


def test_sectors_share_the_day_and_finished_ones_rest(db):
    business, campaign = config.load_campaign(CAMPAIGN)
    campaign = campaign.model_copy(update={"search": plan("big", "small"), "research_per_day": 4})
    asked = []

    class BySector:
        def fetch(self, search, page):
            sector = search.industries[0]
            asked.append((sector, page))
            count = 25 if sector == "big" else 3
            return LeadPage([Lead(sector, f"{sector}{page}-{i}.com") for i in range(count)], sector == "big")

    find_companies(db, BySector(), CAMPAIGN, business, campaign)
    assert asked == [("big", 1), ("small", 1)]
    researched = research.research_companies(db, LLM(db, claude()), CAMPAIGN, business, campaign, 4,
                                             lambda domain: [Page(f"https://{domain}/", "Jobs")])
    assert researched == 4
    done = [r[0] for r in db.execute("SELECT sector FROM companies WHERE status = 'researched'")]
    assert sorted(done) == ["big", "big", "small", "small"]

    find_companies(db, BySector(), CAMPAIGN, business, campaign)  # 'small' is short but resting
    assert ("small", 2) not in asked and asked.count(("small", 1)) == 1


def test_every_campaign_file_is_valid():
    for path in config.CAMPAIGNS_DIR.glob("*/*.yaml"):
        if path.stem not in config.NOT_CAMPAIGNS:
            _, campaign = config.load_campaign(f"{path.parent.name}/{path.stem}")
            assert campaign.search.by_sector()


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
    from pydantic_ai import models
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
    with models.override_allow_model_requests(True):  # goes to the fake client above
        result = LLM(db, AnthropicModel(config.MODEL, provider=provider)).ask("t", research.Research, "i", "p")
    assert result.score == 7
    assert seen["model"] == "claude-opus-5-6"
    assert seen["output_config"]["effort"] == "medium"
    assert seen["output_config"]["format"]["type"] == "json_schema"
    assert "temperature" not in seen and "tool_choice" not in seen


# --- Telegram ---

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
    return config.Search(countries=["United Kingdom"], headcount_ranges=["51-100"], min_open_jobs=5)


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


def test_rate_limit_is_retried(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    answers = [httpx.Response(429, json={"error": True}),
               httpx.Response(200, json={"error": False, "results": [], "pagination": {"total_page": 1}})]
    http = httpx.Client(transport=httpx.MockTransport(lambda request: answers.pop(0)))
    assert Prospeo("k", http).fetch(search(), 1) == LeadPage([], False)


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


def test_website_follows_a_move_to_a_new_domain_once(monkeypatch):
    pages = {"https://a.com/": "->https://www.new.com/", "https://www.new.com/": 'Hi <a href="/careers">Jobs</a>',
             "https://www.new.com/careers": "Roles", "https://b.com/": "->https://a.com/"}
    client = site(pages, monkeypatch)
    assert [p.url for p in website.read_company_site("a.com", client)] == ["https://www.new.com/",
                                                                          "https://www.new.com/careers"]
    assert website.read_company_site("b.com", client) == []


def test_website_never_follows_a_move_to_a_private_address(monkeypatch):
    client = site({"https://a.com/": "->http://127.0.0.1/", "http://127.0.0.1/": "secret"}, monkeypatch)
    monkeypatch.setattr(website, "is_public_host", lambda host: host != "127.0.0.1")
    assert website.read_company_site("a.com", client) == []


def test_careers_pages_are_found_when_the_homepage_does_not_link_to_them(monkeypatch):
    sub = {"https://a.com/": 'Hi <a href="https://careers.a.com/">x</a>', "https://careers.a.com/": "Roles"}
    guess = {"https://b.com/uk/": "Hi", "https://b.com/": "->https://b.com/uk/", "https://b.com/uk/careers": "Roles"}
    policy = {"https://c.com/": 'Hi <a href="/recruitment-privacy-policy">x</a>',
              "https://c.com/recruitment-privacy-policy": "Legal"}
    read = lambda domain, pages: [p.url for p in website.read_company_site(domain, site(pages, monkeypatch))]
    assert read("a.com", sub) == ["https://a.com/", "https://careers.a.com/"]
    assert read("b.com", guess) == ["https://b.com/uk/", "https://b.com/uk/careers"]
    assert read("c.com", policy) == ["https://c.com/"]


def test_the_first_look_goes_as_far_as_one_job(monkeypatch):
    pages = {"https://a.com/": 'Hi <a href="/careers">Jobs</a>',
             "https://a.com/careers": 'Us <a href="/careers/privacy-policy">x</a><a href="/careers/our-vacancies">x</a>',
             "https://a.com/careers/our-vacancies": 'List <a href="/careers/our-vacancies/cook">x</a>',
             "https://a.com/careers/our-vacancies/cook": 'Cook <a href="https://a.careers.hibob.com/1">Apply</a>'}
    read = website.read_company_site("a.com", site(pages, monkeypatch))
    assert len(read) == 4 and "Uses HiBob" in hiring_system(read)


def test_a_hiring_system_seen_later_is_noticed():
    harri = Page("https://harri.com/a-leeds", "Waiter")
    news = Page("https://news.com/a", "Story", ["https://harri.com/other"])
    own = Page("https://a.com/people", "Us", ["https://harri.com/a"])
    assert seen_in([news], "a.com") == ""
    assert seen_in([news, harri], "a.com") == "Uses Harri (found on https://harri.com/a-leeds)"
    assert seen_in([own], "a.com") == "Uses Harri (found on https://a.com/people)"


def test_other_pages_never_leave_the_site(monkeypatch):
    pages = {"https://a.com/": 'Hi <a href="/careers">Jobs</a>', "https://a.com/careers": "->https://other.com/",
             "https://other.com/": "Not theirs"}
    assert len(website.read_company_site("a.com", site(pages, monkeypatch))) == 1


def test_malformed_redirect_is_skipped(monkeypatch):
    assert website.read_company_site("a.com", site({"https://a.com/": "->http://[bad/"}, monkeypatch)) == []


def test_private_addresses_are_refused():
    assert not website.is_public_host("localhost")
    assert not website.is_public_host("192.168.1.1")


def test_secrets_come_from_env_file_then_keychain(tmp_path, monkeypatch):
    from core import secrets

    env = tmp_path / ".env"
    env.write_text("# comment\nANTHROPIC_API_KEY = 'abc=1'\nPROSPEO_API_KEY=\n")
    monkeypatch.setattr(secrets, "ENV_FILE", env)
    monkeypatch.setattr(secrets, "_from_keychain", {"prospeo_api_key": "kc"}.get)

    assert secrets.get_secret("anthropic_api_key") == "abc=1"
    assert secrets.get_secret("prospeo_api_key") == "kc"
    with pytest.raises(secrets.MissingSecret):
        secrets.get_secret("telegram_bot_token")


@pytest.mark.parametrize("path, links, expected", [
    ("/careers", ["https://harri.com/parogon"], "Uses Harri"),
    ("/", ["https://careers.a.com/"], "Uses Teamtailor"),
    ("/careers", ["https://notharri.com/", "mailto:Jobs@a.com?subject=CV"], "jobs@a.com"),
    ("/", ["https://x.com/a"], "Unknown"),
])
def test_hiring_system(path, links, expected):
    page = Page(f"https://a.com{path}", "text", links)
    assert expected in hiring_system([page], lambda host: ["ext.teamtailor.com"])


def test_hiring_system_behind_a_branded_careers_site():
    home = Page("https://a.com/", "text", ["https://jobs.a-careers.com/"])
    behind = [Page("https://jobs.a-careers.com/", "text", ["https://cdn.harri.com/x.js"])]
    assert "Uses Harri" in hiring_system([home], lambda host: [], lambda host: behind)


def test_intel_reaches_the_approver(db, monkeypatch):
    monkeypatch.setattr(research.research_companies, "__defaults__", (
        lambda domain: [Page(f"https://{domain}/careers", "Jobs", ["https://harri.com/a"])],))
    llm = LLM(db, claude())
    daily_run.run(db, llm, Source(["a.com"]), CAMPAIGN)
    business, campaign = config.load_campaign(CAMPAIGN)
    plan_due(db, llm, CAMPAIGN, business, campaign, print)
    write_due(db, llm, CAMPAIGN, business, campaign)
    text = cards.card(cards.load(db, 1), campaign)
    assert "Hiring system: Uses Harri" in text and "Angle: open roles" in text


def test_processes_can_open_an_older_database_at_the_same_moment(tmp_path):
    for attempt in range(5):
        path = tmp_path / f"{attempt}.sqlite"
        connect(path).execute("ALTER TABLE messages DROP COLUMN agrees_time")
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda _: connect(path).close(), range(8)))


@pytest.mark.parametrize("best, never, read, left", [
    ((3, 99, 3, 1), (2,), ["c.com", "a.com"], ["d.com"]), ((), (1,), ["b.com", "c.com"], ["d.com"])])
def test_the_most_promising_are_read_first_and_hopeless_ones_dropped(db, best, never, read, left):
    for name in "abcd":
        db.execute("INSERT INTO companies (domain, name, campaign, source) VALUES (?, ?, ?, 'x')", (f"{name}.com", name, CAMPAIGN))
    seen = []

    def site(domain):
        seen.append(domain)
        return [Page(f"https://{domain}/", "Jobs")]
    business, campaign = config.load_campaign(CAMPAIGN)
    research.research_companies(db, LLM(db, claude(best=best, never=never)), CAMPAIGN, business, campaign, 2, site)
    assert sorted(seen) == sorted(read)
    assert [row[0] for row in db.execute("SELECT domain FROM companies WHERE status = 'new'")] == left


@pytest.mark.parametrize("system, strict, later, started", [
    ("teamtailor.com", True, False, 0), ("teamtailor.com", False, False, 1), ("gohire.io", False, False, 0), ("teamtailor.com", True, True, 0)])
def test_companies_with_a_hiring_system_are_skipped_if_the_campaign_says_so(db, settings, monkeypatch, system, strict, later, started):
    settings.update(skip_if_hiring_system=strict, intel=["hiring_system"])
    link = [f"https://{system}/a"]
    monkeypatch.setattr(research.research_companies, "__defaults__",
                        (lambda domain: [Page(f"https://{domain}/careers", "Jobs", [] if later else link)],))
    monkeypatch.setattr(investigate.investigate, "__defaults__", (lambda url: Page(url, f"Jobs. {QUOTE}, please.", link),))
    assert f"{started} started" in daily_run.run(db, LLM(db, claude()), Source(["a.com"]), CAMPAIGN)
