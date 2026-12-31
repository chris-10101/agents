"""Step 1: top up the queue of companies to research."""

import hashlib
import json
import re
import sqlite3

from core.config import Business, Campaign
from core.db import get_state, set_state
from integrations.leads import LeadSource

MAX_PAGES_PER_RUN = 4  # each page costs a credit


def _plain(name: str) -> str:
    name = re.sub(r"[^a-z0-9 ]", "", name.lower())
    return re.sub(r"\b(ltd|limited|plc|llp|uk|group|the)\b", "", name).replace(" ", "")


def waiting(db: sqlite3.Connection, campaign_id: str) -> int:
    return db.execute(
        "SELECT COUNT(*) FROM companies WHERE campaign = ? AND status = 'new'", (campaign_id,)
    ).fetchone()[0]


def find_companies(db: sqlite3.Connection, source: LeadSource, campaign_id: str,
                   business: Business, campaign: Campaign) -> int:
    """Add new companies until there are enough for today. Returns how many were added."""
    # Remember the page we reached. A changed search starts again from page 1.
    search_id = hashlib.sha256(
        (type(source).__name__ + campaign.search.model_dump_json()).encode()
    ).hexdigest()[:12]
    page_key = f"next_page:{campaign_id}:{search_id}"
    excluded = {_plain(name) for name in business.exclude_companies}
    added = 0

    for _ in range(MAX_PAGES_PER_RUN):
        if waiting(db, campaign_id) >= campaign.research_per_day:
            break
        page = int(get_state(db, page_key, "1"))
        result = source.fetch(campaign.search, page)
        for lead in result.leads:
            opted_out = db.execute("SELECT 1 FROM opt_outs WHERE value = ?", (lead.domain,)).fetchone()
            if opted_out or _plain(lead.name) in excluded:
                continue
            added += db.execute(
                "INSERT INTO companies (domain, name, campaign, source, details) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT (domain) DO NOTHING",
                (lead.domain, lead.name, campaign_id, type(source).__name__, json.dumps(lead.details)),
            ).rowcount
        set_state(db, page_key, str(page + 1 if result.has_more else 1))
        if not result.has_more:
            break
    return added
