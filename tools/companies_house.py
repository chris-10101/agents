"""UK company register lookup. Needs a free key from https://developer.company-information.service.gov.uk"""

import httpx

from core.secrets import MissingSecret, get_secret

URL = "https://api.company-information.service.gov.uk/search/companies"
PAGE = "https://find-and-update.company-information.service.gov.uk/company/"


def available() -> bool:
    try:
        return bool(get_secret("companies_house_api_key"))
    except MissingSecret:
        return False


def search(name: str, client: httpx.Client | None = None) -> list[dict]:
    """Up to five possible matches. Empty if there are none or the register can't be reached."""
    try:
        response = (client or httpx.Client(timeout=15)).get(
            URL, params={"q": name, "items_per_page": 5}, auth=(get_secret("companies_house_api_key"), ""))
        response.raise_for_status()
        items = response.json().get("items") or []
    except (httpx.HTTPError, ValueError):
        return []
    return [{"name": item.get("title"), "status": item.get("company_status"), "type": item.get("company_type"),
             "started": item.get("date_of_creation"), "address": item.get("address_snippet"),
             "url": PAGE + str(item.get("company_number"))} for item in items]
