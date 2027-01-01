"""Works out which hiring system a company uses from what its website links to or loads."""

import re
import socket
from collections.abc import Callable
from urllib.parse import unquote, urlsplit

from tools.website import Page, read_company_site, same_site

# Domains that give each system away. Add more as we come across them.
SYSTEMS = {
    "GoHire": ["gohire.io"],
    "allhires": ["allhires.com"],
    "Applied": ["beapplied.com"],
    "Ashby": ["ashbyhq.com"],
    "BambooHR": ["bamboohr.com"],
    "Breezy HR": ["breezy.hr"],
    "Cezanne HR": ["cezannehr.com", "cezanneondemand.com"],
    "Ciphr iRecruit": ["ciphr-irecruit.com"],
    "CoreHR": ["corehr.com"],
    "Eploy": ["eploy.co.uk", "eploy.net"],
    "Greenhouse": ["greenhouse.io"],
    "Harri": ["harri.com"],
    "HiBob": ["hibob.com"],
    "hireful": ["hireful.co.uk"],
    "iCIMS": ["icims.com"],
    "isolved Hire": ["isolvedhire.com"],
    "JazzHR": ["applytojob.com"],
    "Jobtrain": ["jobtrain.co.uk"],
    "Jobvite": ["jobvite.com"],
    "JOIN": ["join.com"],
    "Lever": ["lever.co"],
    "Networx": ["networxrecruitment.com"],
    "Occupop": ["occupop.com"],
    "Oracle": ["taleo.net", "oraclecloud.com"],
    "PeopleHR": ["peoplehr.net"],
    "Personio": ["personio.com", "personio.de"],
    "Pinpoint": ["pinpointhq.com"],
    "Recruitee": ["recruitee.com"],
    "SAP SuccessFactors": ["successfactors.com", "successfactors.eu"],
    "SmartRecruiters": ["smartrecruiters.com"],
    "Talos360": ["talosats-careers.com", "talos360.co.uk"],
    "Teamtailor": ["teamtailor.com", "teamtailor-cdn.com"],
    "Tribepad": ["tribepad.com"],
    "Workable": ["workable.com"],
    "Workday": ["myworkdayjobs.com"],
    "Zoho Recruit": ["zohorecruit.com", "zohorecruit.eu"],
}
CAREERS = re.compile(r"careers?\b|jobs?\b|vacanc|join-?(us|our-?team|the-?team)|work-?(with|for)-?us|recruit", re.IGNORECASE)


def aliases(host: str) -> list[str]:
    """Other names for a host. careers.company.com is often an alias for the hiring system."""
    try:
        name, others, _ = socket.gethostbyname_ex(host)
    except (OSError, UnicodeError):
        return []
    return [name, *others]


def front_page(host: str) -> list[Page]:
    return read_company_site(host, max_pages=1)


def hiring_system(pages: list[Page], lookup: Callable[[str], list[str]] = aliases,
                  read: Callable[[str], list[Page]] = front_page) -> str:
    """One plain sentence for the research step and for the person approving the email."""
    branded: dict[str, str] = {}
    for page in pages:
        for link in page.links:
            host = (urlsplit(link).hostname or "").lower()
            if system := _match(host):
                return f"Uses {system} (found on {page.url})"
            if re.match(r"(careers?|jobs?|recruitment|vacancies|apply)\.", host):
                branded.setdefault(host, page.url)
    for host, url in list(branded.items())[:3]:
        for alias in lookup(host):
            if system := _match(alias.lower()):
                return f"Uses {system} ({host} points to it, linked from {url})"
        for page in read(host):
            for link in page.links:
                if system := _match((urlsplit(link).hostname or "").lower()):
                    return f"Uses {system} (found on {page.url})"
    if branded:
        return f"Has a separate careers site, {next(iter(branded))}, but we couldn't tell what runs it"

    careers = [page for page in pages if CAREERS.search(urlsplit(page.url).path)]
    if not careers:
        return "Unknown: no careers page was read"
    emails = dict.fromkeys(
        unquote(link[len("mailto:"):].split("?")[0]).strip().lower()
        for page in careers for link in page.links if link.lower().startswith("mailto:"))
    found = f" Email addresses on it: {', '.join(list(emails)[:3])}." if emails else ""
    return f"No hiring system we recognise on the careers page.{found}"


def seen_in(pages: list[Page], domain: str) -> str:
    """The system shown by pages read later: the company's own site linking to one, or a page on one."""
    for page in pages:
        host = (urlsplit(page.url).hostname or "").lower()
        links = page.links if same_site(host, domain) else []
        for link in [page.url, *links]:
            if system := _match((urlsplit(link).hostname or "").lower()):
                return f"Uses {system} (found on {page.url})"
    return ""


def _match(host: str) -> str | None:
    for system, domains in SYSTEMS.items():
        if any(host == domain or host.endswith("." + domain) for domain in domains):
            return system
    return None
