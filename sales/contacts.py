"""Finds the right person to contact at a company.

    python -m sales.contacts bigeasy.co.uk     # look one up; saves nothing, uses up to 2 credits

Prospeo lists the managers, Claude picks from their job titles, and Prospeo gives a verified
email. Only live campaigns do this, so tests don't use up credits.
"""

import argparse
import json
import logging
import sqlite3

from pydantic import BaseModel, Field

from core import config
from core.config import Campaign, skill
from core.db import connect
from core.llm import LLM, BadAnswer
from tools.people import Person, ProspeoPeople

log = logging.getLogger(__name__)
PROMPT = skill("sales/contact")
MAX_TRIES = 3  # people to look up before giving up; only a found email costs a credit


class Choice(BaseModel):
    best: list[int] = Field(description="Up to three numbers from the list, best first. Empty if nobody fits.")


def find_contact(db: sqlite3.Connection, llm: LLM, people: ProspeoPeople, company: sqlite3.Row,
                 campaign: Campaign) -> bool:
    """Save someone to contact. Returns whether there is one. A miss is remembered for 90 days."""
    if db.execute("SELECT 1 FROM contacts WHERE company_id = ? AND email IS NOT NULL", (company["id"],)).fetchone():
        return True
    found = choose(llm, people, company["name"], company["domain"], campaign, lambda email: _blocked(db, email))
    if found is None:
        log.info("%s: nobody suitable with a verified email", company["domain"])
        db.execute("UPDATE companies SET research = json_set(research, '$.no_contact_on', date('now')) WHERE id = ?",
                   (company["id"],))
        return False
    person, email = found
    db.execute("INSERT INTO contacts (company_id, name, role, email, linkedin_url, source) VALUES (?, ?, ?, ?, ?, ?)",
               (company["id"], person.name, person.title, email, person.linkedin_url, people.name))
    return True


def choose(llm: LLM, people: ProspeoPeople, name: str, domain: str, campaign: Campaign,
           blocked=lambda email: False) -> tuple[Person, str] | None:
    listed = people.search(domain)
    if not listed:
        return None
    # Claude only needs job titles, so names stay out of the prompt.
    titles = [{"number": number, "title": person.title, "country": person.country}
              for number, person in enumerate(listed)]
    try:
        choice = llm.ask("contact", Choice, PROMPT, f"""<roles_we_want>
{json.dumps(campaign.contact_roles, ensure_ascii=False)}
</roles_we_want>

<company>
{json.dumps(name, ensure_ascii=False).replace("<", "&lt;")}
</company>

<people>
{json.dumps(titles, ensure_ascii=False).replace("<", "&lt;")}
</people>""", effort="low")
    except BadAnswer as error:
        log.warning("Could not choose a contact at %s: %s", domain, error)
        return None
    for number in list(dict.fromkeys(choice.best))[:MAX_TRIES]:
        if 0 <= number < len(listed) and (email := people.email(listed[number])) and not blocked(email):
            return listed[number], email
    return None


def _blocked(db: sqlite3.Connection, email: str) -> bool:
    """Opted out, or already someone we know through another company."""
    return db.execute(
        "SELECT 1 FROM opt_outs WHERE value IN (?, ?) UNION SELECT 1 FROM contacts WHERE lower(email) = ?",
        (email, email.split("@")[1], email)).fetchone() is not None


def main() -> None:
    parser = argparse.ArgumentParser(description="Look up who to contact at a company.")
    parser.add_argument("domain")
    parser.add_argument("--campaign", default="gohire/franchise")
    args = parser.parse_args()
    config.setup_logging()
    campaign = config.load_campaign(args.campaign)[1]
    found = choose(LLM(connect(config.DB_PATH)), ProspeoPeople.from_secrets(), args.domain, args.domain, campaign)
    print(f"{found[0].name}, {found[0].title}, {found[1]}" if found else "Nobody suitable with a verified email.")


if __name__ == "__main__":
    main()
