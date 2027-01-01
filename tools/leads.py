"""Lead sources behind one interface: Prospeo, Apollo or a CSV file.

Each source has `fetch(search, page)` returning a page of companies and whether
there are more pages.
"""

import csv
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from core import config
from core.config import LeadSourceName, Search
from core.secrets import get_secret


RATE_LIMIT_WAITS = (2, 5, 15)  # seconds; Prospeo's free plan allows about one search a second


class LeadSourceError(RuntimeError):
    pass


@dataclass
class Lead:
    name: str
    domain: str
    details: dict = field(default_factory=dict)


@dataclass
class LeadPage:
    leads: list[Lead]
    has_more: bool


class LeadSource(Protocol):
    def fetch(self, search: Search, page: int) -> LeadPage: ...


def clean_domain(value: str | None) -> str | None:
    """'https://www.Example.co.uk/about' -> 'example.co.uk'"""
    value = (value or "").strip().lower()
    if not value:
        return None
    try:
        host = urlsplit(value if "://" in value else f"https://{value}").hostname or ""
    except ValueError:
        return None
    host = host.removeprefix("www.")
    return host if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host) else None


def _to_leads(rows: list[tuple[str | None, str | None, dict]]) -> list[Lead]:
    leads = []
    for name, website, details in rows:
        domain = clean_domain(website)
        if name and domain:
            leads.append(Lead(name, domain, {k: v for k, v in details.items() if v not in (None, "", [])}))
    return leads


class Prospeo:
    """https://prospeo.io/api-docs/search-company - 1 credit per page of 25."""

    def __init__(self, api_key: str, client: httpx.Client | None = None):
        self._key = api_key
        self._client = client or httpx.Client(timeout=60)

    def fetch(self, search: Search, page: int) -> LeadPage:
        filters: dict = {"company_location_search": {"include": search.countries}}
        if search.industries:
            filters["company_industry"] = {"include": search.industries}
        if search.keywords:
            filters["company_keywords"] = {"include": search.keywords}
        if search.headcount_ranges:
            filters["company_headcount_range"] = search.headcount_ranges
        if search.min_open_jobs is not None:
            filters["company_job_posting_quantity"] = {"min": search.min_open_jobs, "max": 5000}
        if search.hiring_for:
            filters["company_job_posting_hiring_for"] = {"include": search.hiring_for}

        data = _post_json(self._client, "Prospeo", "https://api.prospeo.io/search-company",
                          headers={"X-KEY": self._key}, json={"page": page, "filters": filters})
        if data.get("error"):
            code = data.get("error_code", "unknown error")
            if code == "NO_RESULTS":
                return LeadPage([], False)
            raise LeadSourceError(f"Prospeo: {code} {data.get('filter_error', '')}".strip())

        rows = []
        for result in data.get("results", []):
            company = result.get("company") or {}
            jobs = company.get("job_postings") or {}
            location = company.get("location") or {}
            rows.append((company.get("name"), company.get("domain") or company.get("website"), {
                "industry": company.get("industry"),
                "employees": company.get("employee_count") or company.get("employee_range"),
                "city": location.get("city"),
                "country": location.get("country"),
                "open_jobs": jobs.get("active_count"),
                "job_titles": (jobs.get("active_titles") or [])[:25],
            }))
        return LeadPage(_to_leads(rows), page < (data.get("pagination") or {}).get("total_page", 0))


class Apollo:
    """https://docs.apollo.io/reference/organization-search - 1 credit per page.

    Apollo has no matching industry filter, so only keywords are used for sector.
    """

    PER_PAGE = 25

    def __init__(self, api_key: str, client: httpx.Client | None = None):
        self._key = api_key
        self._client = client or httpx.Client(timeout=60)

    def fetch(self, search: Search, page: int) -> LeadPage:
        params: list[tuple[str, str | int]] = [("page", page), ("per_page", self.PER_PAGE)]
        params += [("organization_locations[]", c) for c in search.countries]
        params += [("q_organization_keyword_tags[]", k) for k in search.keywords]
        params += [("organization_num_employees_ranges[]", r.replace("-", ","))
                   for r in search.headcount_ranges]
        params += [("q_organization_job_titles[]", t) for t in search.hiring_for]
        if search.min_open_jobs is not None:
            params.append(("organization_num_jobs_range[min]", search.min_open_jobs))

        data = _post_json(self._client, "Apollo", "https://api.apollo.io/api/v1/mixed_companies/search",
                          headers={"x-api-key": self._key}, params=params)
        if data.get("error"):
            raise LeadSourceError(f"Apollo: {data['error']}")
        rows = [(o.get("name"), o.get("primary_domain") or o.get("website_url"),
                 {"founded": o.get("founded_year")})
                for o in data.get("organizations") or []]
        return LeadPage(_to_leads(rows), page < (data.get("pagination") or {}).get("total_pages", 0))


class CsvFile:
    """data/leads.csv with 'name' and 'website' columns; other columns are kept as details."""

    def __init__(self, path: Path):
        self._path = path

    def fetch(self, search: Search, page: int) -> LeadPage:
        if not self._path.exists():
            raise LeadSourceError(f"No lead file at {self._path}")
        with self._path.open(newline="", encoding="utf-8-sig") as file:
            reader = csv.DictReader(file)
            columns = {(c or "").strip().lower(): c for c in reader.fieldnames or []}
            if not {"name", "website"} <= columns.keys():
                raise LeadSourceError(f"{self._path} needs 'name' and 'website' columns")
            rows = [(row[columns["name"]], row[columns["website"]],
                     {k: row[c] for k, c in columns.items() if k and k not in ("name", "website")})
                    for row in reader]
        return LeadPage(_to_leads(rows), False)


def _post_json(client: httpx.Client, source: str, url: str, **kwargs) -> dict:
    try:
        response = client.post(url, **kwargs)
        for wait in RATE_LIMIT_WAITS:
            if response.status_code != 429:
                break
            time.sleep(wait)
            response = client.post(url, **kwargs)
    except httpx.HTTPError as error:
        raise LeadSourceError(f"{source} request failed: {type(error).__name__}") from error
    try:
        data = response.json()
    except ValueError:
        data = None
    # Prospeo explains its 400s in the body, so let the caller read those.
    if not isinstance(data, dict) or (response.is_error and not data.get("error")):
        raise LeadSourceError(f"{source} returned HTTP {response.status_code}")
    return data


def get_source(name: LeadSourceName) -> LeadSource:
    if name == "prospeo":
        return Prospeo(get_secret("prospeo_api_key"))
    if name == "apollo":
        return Apollo(get_secret("apollo_api_key"))
    return CsvFile(config.LEADS_CSV)
