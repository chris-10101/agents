"""Finds people at a company and their verified work email, using Prospeo.

https://prospeo.io/api-docs/search-person - 1 credit per search, free to repeat for 30 days
https://prospeo.io/api-docs/enrich-person - 1 credit per email found, free to repeat for 90 days
"""

import re
from dataclasses import dataclass

import httpx

from core.secrets import get_secret
from tools.leads import LeadSourceError, _post_json

SENIOR = ["Founder/Owner", "C-Suite", "Partner", "Vice President", "Head", "Director", "Manager"]
# A personal address may belong to an individual rather than the company, which needs consent in the UK.
PERSONAL = re.compile(r"@(gmail|googlemail|yahoo|ymail|hotmail|outlook|live|msn|icloud|me|mac|aol|btinternet|sky"
                      r"|virginmedia|talktalk|proton|protonmail|gmx)\.", re.IGNORECASE)


@dataclass
class Person:
    id: str
    name: str
    title: str
    country: str
    linkedin_url: str | None


class ProspeoPeople:
    name = "Prospeo, a business contact database"

    def __init__(self, api_key: str, client: httpx.Client | None = None):
        self._headers = {"X-KEY": api_key}
        self._client = client or httpx.Client(timeout=60)

    @classmethod
    def from_secrets(cls) -> "ProspeoPeople":
        return cls(get_secret("prospeo_api_key"))

    def search(self, domain: str) -> list[Person]:
        """Up to 25 managers and above. Emails aren't shown until `email` is called."""
        data = self._post("search-person", {"page": 1, "filters": {
            "company": {"websites": {"include": [domain]}}, "person_seniority": {"include": SENIOR}}}, "NO_RESULTS")
        people = []
        for result in data.get("results") or []:
            person = result.get("person") or {}
            if person.get("person_id") and person.get("full_name") and person.get("current_job_title"):
                people.append(Person(person["person_id"], person["full_name"], person["current_job_title"],
                                     (person.get("location") or {}).get("country") or "", person.get("linkedin_url")))
        return people

    def email(self, person: Person) -> str | None:
        """Their verified work email, or None. Only charged if one is found."""
        data = self._post("enrich-person", {"only_verified_email": True, "enrich_mobile": False,
                                            "data": {"person_id": person.id}}, "NO_MATCH")
        email = ((data.get("person") or {}).get("email") or {})
        address = str(email.get("email") or "").strip().lower()
        usable = email.get("status") == "VERIFIED" and re.fullmatch(r"[^@\s*]+@[^@\s*]+\.[^@\s*]+", address)
        return address if usable and not PERSONAL.search(address) else None

    def _post(self, path: str, body: dict, nothing_found: str) -> dict:
        data = _post_json(self._client, "Prospeo", f"https://api.prospeo.io/{path}", headers=self._headers, json=body)
        if data.get("error"):
            code = data.get("error_code", "unknown error")
            if code == nothing_found:
                return {}
            raise LeadSourceError(f"Prospeo: {code} {data.get('filter_error', '')}".strip())
        return data
