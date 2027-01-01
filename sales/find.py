"""Step 1: top up the queue of companies to research."""

import hashlib
import json
import math
import re
import sqlite3
from datetime import date, timedelta

from core.config import Business, Campaign
from core.db import get_state, set_state
from tools.leads import CsvFile, LeadSource

MAX_PAGES_PER_RUN = 6  # each page costs a credit
REST_DAYS = 30


def _plain(name: str) -> str:
    name = re.sub(r"[^a-z0-9 ]", "", name.lower())
    return re.sub(r"\b(ltd|limited|plc|llp|uk|group|the)\b", "", name).replace(" ", "")


def waiting(db: sqlite3.Connection, campaign_id: str) -> int:
    return db.execute(
        "SELECT COUNT(*) FROM companies WHERE campaign = ? AND status = 'new'", (campaign_id,)
    ).fetchone()[0]


def find_companies(db: sqlite3.Connection, source: LeadSource, campaign_id: str,
                   business: Business, campaign: Campaign) -> int:
    """Add new companies until every sector has its share for today. Returns how many were added."""
    searches = campaign.search.by_sector()
    if isinstance(source, CsvFile):  # a file has no sectors to search
        searches = {"": next(iter(searches.values()))}
    share = math.ceil(campaign.research_per_day / len(searches))
    # Remember the page each sector reached. A changed search starts again from page 1.
    page_keys = {
        sector: f"next_page:{campaign_id}:{sector}:" + hashlib.sha256(
            (type(source).__name__ + search.model_dump_json()).encode()).hexdigest()[:12]
        for sector, search in searches.items()
    }
    excluded = {_plain(name) for name in business.exclude_companies}
    finished = {sector for sector, key in page_keys.items() if _resting(get_state(db, key, "1"))}
    added = 0

    for _ in range(MAX_PAGES_PER_RUN):
        stock = {sector: _waiting_in(db, campaign_id, sector) for sector in searches}
        available = [sector for sector in searches if sector not in finished]
        if not available:
            break
        sector = min(available, key=lambda name: stock[name])
        if stock[sector] >= share and waiting(db, campaign_id) >= campaign.research_per_day:
            break
        saved = get_state(db, page_keys[sector], "1")
        page = int(saved) if saved.isdigit() else 1
        result = source.fetch(searches[sector], page)
        for lead in result.leads:
            opted_out = db.execute("SELECT 1 FROM opt_outs WHERE value = ?", (lead.domain,)).fetchone()
            if opted_out or _plain(lead.name) in excluded:
                continue
            added += db.execute(
                "INSERT INTO companies (domain, name, campaign, source, sector, details)"
                " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (domain) DO NOTHING",
                (lead.domain, lead.name, campaign_id, type(source).__name__, sector,
                 json.dumps(lead.details)),
            ).rowcount
        if result.has_more:
            set_state(db, page_keys[sector], str(page + 1))
        else:
            finished.add(sector)
            # Small sectors run out. Rest them so we don't pay daily for the same results.
            resume = date.today() + timedelta(days=REST_DAYS)
            set_state(db, page_keys[sector],
                      "1" if isinstance(source, CsvFile) else f"rest until {resume.isoformat()}")
    return added


def _waiting_in(db: sqlite3.Connection, campaign_id: str, sector: str) -> int:
    return db.execute(
        "SELECT COUNT(*) FROM companies WHERE campaign = ? AND sector = ? AND status = 'new'",
        (campaign_id, sector),
    ).fetchone()[0]


def _resting(state: str) -> bool:
    return state.startswith("rest until ") and date.today().isoformat() < state.split()[-1]
