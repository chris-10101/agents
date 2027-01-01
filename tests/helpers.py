"""Stand-ins for Claude, Telegram, lead sources and a mailbox."""

import json

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage

from core import config
from core.agents import Agent
from core.config import Limits, Offer
from core.telegram import Telegram
from tools.leads import Lead, LeadPage
from tools.mailbox import Mailbox
from tools.people import Person

CAMPAIGN = "gohire/franchise"
OWNER = 42
AGENT = Agent(id="gohire-franchise", name="GoHire franchise", job="sales", campaign=CAMPAIGN, at="07:30",
              daily_budget_usd=50, tools=["read_page", "company_register", "web_search"])
QUOTE = "Email your CV to jobs@a.com"
LIMITS = Limits(channels=["email", "linkedin_invite", "linkedin_message", "phone"], max_messages=4,
                max_after_reply=2, min_days_between=2, max_wait_days=90, phone_min_score=95)
OFFERS = {"ideas": Offer(what="Two ideas", audience="Anyone", when="First", campaigns="all"),
         "booking_link": Offer(what="A demo", link="https://gohire.io/demo-request", audience="Anyone",
                              when="Once interested", campaigns="all")}


def step(channel, wait=2, offer="none"):
    return {"wait_days": wait, "channel": channel, "purpose": f"Say something by {channel}", "offer": offer}


STEPS = [step("linkedin_invite", 0), step("email", offer="ideas"), step("phone"), step("email")]
CHASE = [step("email", 3, "booking_link")]


def plan(*sectors):
    return config.SearchPlan(countries=["United Kingdom"],
                             sectors={s: config.Sector(industries=[s]) for s in sectors})


def claude(score=80, body="Hi {first_name},\n\nYou have roles in Leeds.", quote=QUOTE, worth=True,
           intent="interested", answer="Hi {first_name},\n\nWhat day suits?", steps=STEPS, chase=CHASE, action="continue",
           stray="unrelated", also=(), best=(), never=(), made=None, fresh=None, suggest=(), **reading):
    def reply(messages, info):
        prompt = str(messages)
        usage = RequestUsage(input_tokens=1000, output_tokens=500)
        if "<things_you_can_make>" in prompt:
            data = {"considered": ["One", "Two"], "offer": "none", "title": "", "taste": "", "content": "", "based_on": [], **(made or {})}
        elif "<findings_from_last_time>" in prompt:
            data = {"new_findings": [], "outdated": [], "changed": "", **(fresh or {})}
        elif "<edited_or_skipped_by_the_owner>" in prompt:
            data = {"summary": "Shorter is better.", "suggestions": [
                {"instruction": text, "why": "You cut four of them"} for text in suggest]}
        elif "<companies_to_choose_from>" in prompt:
            data = {"best": list(best), "never": list(never)}
        elif "<website_pages>" in prompt:
            data = {"summary": "Runs gyms", "score": score, "reasons": ["Five sites"], "hook": "Leeds",
                    "evidence": [{"claim": "Real", "url": "https://a.com/"},
                                 {"claim": "Made up", "url": "https://nowhere.com/"}]}
        elif "<already_known>" in prompt:
            if len(messages) == 1:
                return ModelResponse(parts=[ToolCallPart("read_page", {"url": "https://a.com/careers"})], usage=usage)
            data = {"findings": [{"claim": "People email CVs", "quote": quote, "url": "https://a.com/careers",
                                  "why_it_matters": "One inbox"}], "worth_contacting": worth, "reason": "Because"}
        elif "<roles_we_want>" in prompt:
            data = {"best": [7, 1, 0]}
        elif "<current_plan>" in prompt:
            text = messages[0].parts[-1].content
            current = text.split("<current_plan>\n")[1].split("\n</current_plan>")[0]
            if '"from": "them"' in text:
                said = text.split("<conversation>\n")[1].split("\n</conversation>")[0]
                wait = chase[0]["wait_days"] if json.loads(said.replace("&lt;", "<"))[-1]["from"] == "them" else 0
                planned = [{**chase[0], "wait_days": wait}, *chase[1:]]
            elif current.startswith("{"):  # due, and nobody has answered
                planned = json.loads(current)["steps"]
                planned = [{**planned[0], "wait_days": 0}, *planned[1:]]
            else:
                planned = steps
            data = {"action": action, "why": "It fits", "angle": "open_roles", "steps": planned}
        elif "doesn't match any conversation" in (info.instructions or ""):
            data = {"kind": stray, "also_leave_alone": list(also)}
        elif "<reply_to_read>" in prompt:
            data = {"intent": intent, "suggested_answer": answer, **reading}
        else:
            data = {"subject": "roles in Leeds", "body": body}
        return ModelResponse(parts=[TextPart(json.dumps(data))], usage=usage)
    return FunctionModel(reply, profile={"supports_json_schema_output": True})


class Source:
    def __init__(self, *pages):
        self.pages, self.asked = pages, []

    def fetch(self, search, page):
        self.asked.append(page)
        return LeadPage([Lead(d, d) for d in self.pages[page - 1]], page < len(self.pages))


class FakePeople:
    """Two managers. `emails` maps their ids to an address, or to nothing."""

    name = "Test database"

    def __init__(self, emails):
        self.emails, self.asked = emails, []

    def search(self, domain):
        self.asked.append(domain)
        return [Person("p0", "Ann Lee", "Owner", "", None), Person("p1", "Sam Jones", "Head of People", "", "https://in/sam")]

    def email(self, person):
        return self.emails.get(person.id)


class FakeTelegram(Telegram):
    def __init__(self):
        self.owner_id, self.calls = OWNER, []

    def call(self, method, **params):
        self.calls.append((method, params))
        return {"message_id": len(self.calls)}

    @property
    def last_buttons(self):
        """The buttons on the newest card, by label, with the card's number."""
        for number in range(len(self.calls), 0, -1):
            params = self.calls[number - 1][1]
            if "inline_keyboard" in params.get("reply_markup", {}):
                card = params.get("message_id", number)
                return card, {b["text"]: b["callback_data"] for row in params["reply_markup"]["inline_keyboard"] for b in row}

    @property
    def text(self):
        return "\n".join(params.get("text", "") for _, params in self.calls)


class FakeMailbox(Mailbox):
    def __init__(self, error=None):
        super().__init__("chris@send.example", "secret", "Chris")
        self.sent, self.incoming, self.error, self.read_error = [], [], error, None

    def send(self, to, subject, body, email_id, thread):
        if self.error:
            raise self.error
        self.sent.append({"to": to, "subject": subject, "body": body, "id": email_id, "thread": thread})

    def fetch(self, cursor):
        if self.read_error:
            raise self.read_error
        emails, self.incoming = self.incoming, []
        return emails, "1:99"
