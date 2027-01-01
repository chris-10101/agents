import pytest
from pydantic_ai import models

from core import agents, config
from core.db import connect
from sales import investigate, outreach, research
from tests.helpers import AGENT, LIMITS, OFFERS, QUOTE, plan
from tools import for_claude
from tools.website import Page

models.ALLOW_MODEL_REQUESTS = False  # a test can never make a real, paid call


@pytest.fixture
def db():
    return connect(":memory:")


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    """Fixed settings, so editing the real campaign can't break these tests. Returns ones to change."""
    changes = {"search": plan("gyms"), "min_score": 65, "research_per_day": 15, "drafts_per_day": 5,
               "limits": LIMITS, "offers": OFFERS, "angles": {"open_roles": "Jobs open now"}, "mode": "test"}
    real = config.load_campaign

    def load(campaign_id):
        business, campaign = real(campaign_id)
        return business, campaign.model_copy(update=changes)
    monkeypatch.setattr(config, "load_campaign", load)
    monkeypatch.setattr(config, "campaign_ids", lambda: ["gohire/franchise"])
    monkeypatch.setattr(agents, "load_all", lambda: [AGENT])
    monkeypatch.setattr(outreach, "test_address", lambda: None)
    monkeypatch.setattr(for_claude.companies_house, "available", lambda: False)
    monkeypatch.setattr(investigate.investigate, "__defaults__",
                        (lambda url: Page(url, f"Jobs. {QUOTE}, please.", []),))
    return changes


@pytest.fixture
def sites(monkeypatch):
    monkeypatch.setattr(research.research_companies, "__defaults__",
                        (lambda domain: [Page(f"https://{domain}/", "Jobs in Leeds and York")],))
