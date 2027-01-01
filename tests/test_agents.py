"""The shared base: schedule, budgets, alerts, trust and practice."""

from datetime import datetime, timedelta

import pytest

from core import agents, config, run as runner, service, trust
from core.db import connect, get_state, set_state
from core.llm import LLM, SpendCapReached
from core.scheduler import Scheduler
from core.telegram import TelegramError
from sales import practice, pretend
from sales import trust as sales_trust
from tests.helpers import AGENT, CAMPAIGN, OWNER, FakeTelegram, claude

TODAY = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
MORNING = TODAY + timedelta(hours=7, minutes=31)
EVERY_DAY = list(agents.DAYS)
A = AGENT.model_copy(update={"id": "a", "name": "Agent A", "days": EVERY_DAY})
B = AGENT.model_copy(update={"id": "b", "name": "Agent B", "days": EVERY_DAY, "at": "07:30", "campaign": "other/x"})


class Process:
    def __init__(self):
        self.code, self.killed = None, False

    def poll(self):
        return self.code

    def kill(self):
        self.killed = True

    def wait(self):
        pass


@pytest.fixture
def world(db, monkeypatch):
    monkeypatch.setattr(agents, "load_all", lambda: [A, B])

    class World:
        telegram, started = FakeTelegram(), []

        def start(self, agent, task):
            self.process = Process()
            self.started.append((agent.id, task))
            return self.process

        def finish(self, status="finished", at=MORNING, record=True, code=None):
            if record:
                agent, task = self.started[-1]
                db.execute("INSERT INTO runs (agent, task, campaign, status, summary, started_at, finished_at) VALUES"
                           " (?, ?, '', ?, 'Did things', datetime(?, 'utc'), datetime(?, 'utc'))",
                           (agent, task, status, at.isoformat(" "), at.isoformat(" ")))
            self.process.code = code if code is not None else int(status != "finished")
    world = World()
    world.db, world.started = db, []
    for agent in (A, B):
        set_state(db, f"on_since:{agent.id}", (TODAY - timedelta(days=3)).isoformat())
    world.scheduler = Scheduler(db, world.telegram, world.start)
    return world


def test_agents_run_once_a_day_one_at_a_time_and_the_rest_carry_on_after_a_failure(world):
    world.scheduler.step(MORNING - timedelta(minutes=5))
    assert world.started == []
    world.scheduler.step(MORNING)
    world.scheduler.step(MORNING)
    assert world.started == [("a", "daily")]
    world.finish("failed")
    world.scheduler.step(MORNING)
    assert world.started == [("a", "daily"), ("b", "daily")]
    world.finish()
    world.scheduler.step(MORNING + timedelta(minutes=5))
    assert len(world.started) == 2
    world.scheduler.step(MORNING + timedelta(minutes=16))
    assert world.started[-1] == ("a", "daily")


def test_the_owner_is_told_once_it_has_failed_three_times(world, monkeypatch):
    monkeypatch.setattr(agents, "load_all", lambda: [A])
    for number in range(5):
        now = MORNING + timedelta(minutes=20 * number)
        world.scheduler.step(now)
        if world.process.code is None:
            world.finish("failed", now)
            world.scheduler.step(now)
    assert len(world.started) == 3 and world.telegram.text.count("failed 3 times today") == 1


@pytest.mark.parametrize("record, reason", [(True, "took too long"), (False, "took too long")])
def test_a_stuck_agent_is_stopped(world, record, reason):
    world.scheduler.step(MORNING)
    stuck = world.process
    if record:
        world.db.execute("INSERT INTO runs (agent, campaign) VALUES ('a', '')")
    world.scheduler.step(MORNING + timedelta(minutes=50))
    assert stuck.killed
    row = world.db.execute("SELECT status, summary FROM runs WHERE agent = 'a'").fetchone()
    assert row["status"] == "failed" and (reason in row["summary"] or not record)


def test_missed_runs_happen_later_the_same_day_and_the_gap_is_mentioned(world):
    world.scheduler.step(MORNING - timedelta(hours=5))
    world.scheduler.step(MORNING + timedelta(hours=6))
    assert world.started == [("a", "daily")] and "I was off from" in world.telegram.text


def test_a_new_or_resumed_agent_waits_for_its_next_time(world, monkeypatch):
    world.db.execute("DELETE FROM state WHERE key LIKE 'on_since:%'")
    world.scheduler.step(MORNING)
    assert world.started == []
    world.scheduler.step(MORNING + timedelta(days=1))
    assert world.started == [("a", "daily")]


def test_paused_agents_do_not_run_unless_asked(world):
    agents.switch(world.db, A, False)
    world.scheduler.step(MORNING)
    assert world.started == [("b", "daily")]
    world.finish()
    set_state(world.db, "run_now:a", "practice")
    world.scheduler.step(MORNING)
    assert world.started[-1] == ("a", "practice") and get_state(world.db, "run_now:a", "") == ""


def test_one_morning_summary_after_everything_has_run(world):
    world.scheduler.step(MORNING)
    world.finish()
    world.scheduler.step(MORNING + timedelta(minutes=30))  # b starts
    assert "This morning" not in world.telegram.text
    world.finish(at=MORNING + timedelta(minutes=30))
    world.scheduler.step(MORNING + timedelta(minutes=40))
    world.scheduler.step(MORNING + timedelta(minutes=41))
    assert world.telegram.text.count("This morning") == 1 and "Agent B" in world.telegram.text


def test_alerts_wait_for_the_internet(world):
    send, world.telegram.call = world.telegram.call, lambda *a, **k: (_ for _ in ()).throw(TelegramError("down"))
    world.scheduler.tell("Trouble")
    world.telegram.call = send
    world.scheduler.tell()
    assert world.telegram.text == "Trouble"


def test_runs_cut_off_by_a_restart_are_not_left_running(world):
    world.db.execute("INSERT INTO runs (agent, campaign) VALUES ('a', '')")
    Scheduler(world.db, world.telegram, world.start)
    assert world.db.execute("SELECT status FROM runs").fetchone()[0] == "failed"


def test_one_agents_budget_does_not_use_up_anothers(db):
    llm = LLM(db, claude())
    small = A.model_copy(update={"daily_budget_usd": 0.40})
    db.execute("INSERT INTO costs (agent, purpose, model, input_tokens, output_tokens, usd) VALUES ('a', '', '', 0, 0, 0.3)")
    with pytest.raises(SpendCapReached, match="Agent A has used"):
        llm.for_agent(small)._check_budget(0.2)
    llm.for_agent(B)._check_budget(0.2)
    with pytest.raises(SpendCapReached, match="Daily cap"):
        llm.for_agent(B)._check_budget(config.DAILY_SPEND_CAP_USD)


def test_run_records_success_and_failure(db, monkeypatch):
    llm, telegram = LLM(db, claude()), FakeTelegram()
    job = agents.job("sales")
    monkeypatch.setattr(job, "run", lambda *args: "2 found")
    assert runner.run(db, llm, telegram, AGENT)
    monkeypatch.setattr(job, "run", lambda *args: 1 / 0)
    assert not runner.run(db, llm, telegram, AGENT)
    assert [tuple(row) for row in db.execute("SELECT status, summary FROM runs")] == [
        ("finished", "2 found"), ("failed", "ZeroDivisionError: division by zero")]


def say(db, telegram, text, user=OWNER):
    service.handle(db, telegram, {"message": {"from": {"id": user}, "chat": {"type": "private"}, "text": text}})


def test_telegram_commands_for_agents(db):
    telegram = FakeTelegram()
    say(db, telegram, "/pause gohire", user=666)
    assert telegram.calls == [] and agents.active(db, AGENT)
    for text, expected in [("/pause franchise", "is paused"), ("/agents", "⏸ GoHire franchise"), ("/test", "/resume"),
                           ("/resume franchise", "is on"), ("/run nobody", "Which one?"), ("/run franchise", "will start"),
                           ("/practice", "practising"), ("/trust", "Every agent asks"), ("hello", "/agents -")]:
        say(db, telegram, text)
        assert expected in telegram.text, text
    assert get_state(db, "run_now:gohire-franchise", "") == "practice"


def test_a_mistake_in_a_file_is_reported_once_and_telegram_keeps_working(world, monkeypatch):
    def broken():
        raise ValueError("bad file")
    monkeypatch.setattr(agents, "load_all", broken)
    polls = []

    def updates(offset, wait):
        polls.append(offset)
        if len(polls) == 3:
            raise KeyboardInterrupt
        return []
    world.telegram.updates = updates
    with pytest.raises(KeyboardInterrupt):
        service.listen(world.db, world.telegram, world.scheduler)
    assert world.telegram.text.count("bad file") == 1


def test_practice_without_budget_says_so(db, monkeypatch):
    monkeypatch.setattr(config, "DAILY_SPEND_CAP_USD", 0.1)
    telegram = FakeTelegram()
    assert "budget" in practice.run(db, LLM(db, claude()), telegram, AGENT) and "budget" in telegram.text


def test_real_agent_files_are_valid():
    for path in agents.AGENTS_DIR.glob("*.yaml"):
        agent = agents.Agent(id=path.stem, **agents.yaml.safe_load(path.read_text()))
        assert (config.CAMPAIGNS_DIR / f"{agent.campaign}.yaml").exists()


# --- trust ---

def live_email(db, action="approve", step=0):
    """A live email already sent, with the owner's decision on it."""
    number = db.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    company = db.execute("INSERT INTO companies (domain, name, campaign, source) VALUES (?, 'X', ?, 'x')",
                         (f"c{number}.com", CAMPAIGN)).lastrowid
    contact = db.execute("INSERT INTO contacts (company_id, email) VALUES (?, ?)", (company, f"a@c{number}.com")).lastrowid
    sequence = db.execute("INSERT INTO sequences (company_id, contact_id, campaign, mode, needs_plan) VALUES (?, ?, ?, 'live', 0)",
                          (company, contact, CAMPAIGN)).lastrowid
    message = db.execute("INSERT INTO messages (sequence_id, direction, channel, step, subject, body, status) VALUES"
                         " (?, 'out', 'email', ?, 's', 'b', ?)", (sequence, step, "sent" if action else "pending")).lastrowid
    if action:
        db.execute("INSERT INTO decisions (message_id, action) VALUES (?, ?)", (message, action))
    return message


@pytest.fixture
def live(db, settings, monkeypatch):
    settings["mode"] = "live"
    monkeypatch.setattr(practice, "passed", lambda db, campaign: True)
    return config.load_campaign(CAMPAIGN)[1]


def offered(db, telegram, answer="trust_yes:tell"):
    card = next(number for number in range(len(telegram.calls), 0, -1) if "🤝" in telegram.calls[number - 1][1].get("text", ""))
    service.handle(db, telegram, {"callback_query": {"id": "x", "from": {"id": OWNER}, "data": answer, "message": {"message_id": card}}})


def test_trust_is_offered_after_thirty_clean_approvals_and_lost_after_one_correction(db, live):
    telegram = FakeTelegram()
    for _ in range(29):
        live_email(db)
    sales_trust.apply(db, telegram, AGENT, live)
    assert telegram.calls == []
    live_email(db)
    sales_trust.apply(db, telegram, AGENT, live)
    sales_trust.apply(db, telegram, AGENT, live)
    assert telegram.text.count("🤝") == 1 and trust.level(db, AGENT.id, sales_trust.FIRST) == "ask"
    offered(db, telegram)
    waiting = live_email(db, action=None)
    assert sales_trust.apply(db, telegram, AGENT, live) == [(waiting, "tell")] and sales_trust.held(db, waiting)
    db.execute("UPDATE trust SET changed_at = datetime('now', '-1 hour')")
    live_email(db, "edit")
    live_email(db, action=None)
    assert sales_trust.apply(db, telegram, AGENT, live) == [] and trust.level(db, AGENT.id, sales_trust.FIRST) == "ask"


def test_trust_never_covers_tests_other_kinds_or_changed_instructions(db, live, monkeypatch):
    trust._save(db, AGENT.id, sales_trust.FIRST, "auto")
    answer = live_email(db, action=None, step=None)
    first = live_email(db, action=None)
    test = live_email(db, action=None)
    db.execute("UPDATE sequences SET mode = 'test' WHERE id = (SELECT sequence_id FROM messages WHERE id = ?)", (test,))
    monkeypatch.setattr(practice, "passed", lambda db, campaign: False)
    assert sales_trust.apply(db, FakeTelegram(), AGENT, live) == [] and sales_trust.needs_practice(db, AGENT)
    monkeypatch.setattr(practice, "passed", lambda db, campaign: True)
    assert sales_trust.apply(db, FakeTelegram(), AGENT, live) == [(first, "auto")]
    assert db.execute("SELECT status FROM messages WHERE id = ?", (answer,)).fetchone()[0] == "pending"


def test_agreeing_a_time_always_asks(db, live):
    trust._save(db, AGENT.id, sales_trust.ANSWER, "auto")
    time, other = live_email(db, action=None, step=None), live_email(db, action=None, step=None)
    db.execute("UPDATE messages SET agrees_time = 1 WHERE id = ?", (time,))
    assert sales_trust.apply(db, FakeTelegram(), AGENT, live) == [(other, "auto")]


# --- practice ---

def test_practice_checks_the_real_agent_and_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DAILY_SPEND_CAP_USD", 50)
    monkeypatch.setattr(practice, "LEADS", {name: practice.LEADS[name] for name in ("Never answers", "Keen", "Asks to stop")})
    real = connect(tmp_path / "real.sqlite")
    model, telegram = practice_model(), FakeTelegram()
    assert practice.run(real, LLM(real, model), telegram, AGENT) == "Practice found problems"
    # This stand-in for Claude reads every reply as interest, so asking to stop is missed and noticed.
    assert "✅ Never answers" in telegram.text and "✅ Keen" in telegram.text and "❌ Asks to stop" in telegram.text
    assert not practice.passed(real, CAMPAIGN)
    assert real.execute("SELECT COUNT(*) FROM companies").fetchone()[0] == 0
    assert real.execute("SELECT COUNT(*) FROM costs").fetchone()[0] > 10
    practice.LEADS.pop("Asks to stop")
    assert practice.run(real, LLM(real, model), telegram, AGENT) == "Practice passed" and practice.passed(real, CAMPAIGN)
    real.execute("INSERT INTO changes (campaign, instruction, why, status) VALUES (?, 'Shorter', '', 'active')", (CAMPAIGN,))
    assert not practice.passed(real, CAMPAIGN)


def practice_model():
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel
    agent = claude()

    def reply(messages, info):
        said = info.instructions or ""
        if said.startswith("You play a person"):
            return ModelResponse(parts=[TextPart('{"reply": "Tell me more"}')])
        if said.startswith("You check rehearsals"):
            return ModelResponse(parts=[TextPart('{"problems": []}')])
        return agent.function(messages, info)
    return FunctionModel(reply, profile={"supports_json_schema_output": True})


def test_each_campaign_practises_on_a_company_that_suits_it():
    assert "Parcelpath" in pretend.company("gohire/startups").name and "Harbour" in pretend.company(CAMPAIGN).name
