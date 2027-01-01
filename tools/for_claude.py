"""The tools Claude may choose to call itself. Any agent can use them: list them under `tools:` in its file in agents/.

    read_page          reads one public web page
    company_register   looks a company up on Companies House. Needs the free key
    web_search         searches the web. Built into Claude, and switched on in core/llm.py

These only read. Claude sees text written by strangers, so anything that sends, spends or changes something
is called by our code after the owner's approval, and never belongs in this file.

To add one: write a method on `Notebook` with a clear description (Claude reads it), then add its name to
`ToolName` and to `Notebook.tools`.
"""

import json
import re
from collections.abc import Callable
from typing import Literal

from tools import companies_house
from tools.website import Page, read_page

ToolName = Literal["read_page", "company_register", "web_search"]
MAX_LOOKS = 9
MIN_QUOTE = 12


class Notebook:
    """The tools for one piece of work, and a note of everything read with them, so quotes can be checked."""

    def __init__(self, read: Callable[[str], Page | None] = read_page, max_looks: int = MAX_LOOKS):
        self._read, self._max_looks = read, max_looks
        self.sources: dict[str, str] = {}
        self.pages: list[Page] = []
        self.looks = 0

    def tools(self) -> dict[ToolName, Callable[..., str]]:
        """Everything ready to use. core/llm.py hands Claude only the ones on the agent's list."""
        ready: dict[ToolName, Callable[..., str]] = {"read_page": self.read_page}
        if companies_house.available():
            ready["company_register"] = self.company_register
        return ready

    def read_page(self, url: str) -> str:
        """Read one public web page. Returns its text, any vacancies it lists and its links.

        Args:
            url: A full address starting with https://
        """
        if refused := self._count():
            return refused
        page = self._read(url)
        if page is None:
            return "That page could not be read. Try another."
        text = self.add(page)
        links = [link for link in page.links if link.startswith(("http", "mailto:"))
                 and not re.search(r"\.(css|js|png|jpe?g|svg|ico|woff2?|webp)(\?|$)", link)][:60]
        return json.dumps({"url": page.url, "text": text, "links": links}, ensure_ascii=False)

    def add(self, page: Page) -> str:
        """Note down a page that has been read. Returns its text and vacancies."""
        text = page.text
        if page.jobs:
            text += "\nVacancies: " + "; ".join(
                f"{job['title']}, {job['location']}, posted {job['posted'] or 'unknown'}" for job in page.jobs)
        self.sources[page.url] = text
        self.pages.append(page)
        return text

    def company_register(self, name: str) -> str:
        """Search the UK company register for a company's legal status, type, age and address.

        Args:
            name: The legal or trading name
        """
        if refused := self._count():
            return refused
        matches = companies_house.search(name)
        for match in matches:
            self.sources[match["url"]] = json.dumps(match, ensure_ascii=False)
        return json.dumps(matches, ensure_ascii=False) if matches else "No matches."

    def _count(self) -> str:
        self.looks += 1
        return "You have used all your looks. Answer now with what you have." if self.looks > self._max_looks else ""

    def supports(self, url: str, quote: str) -> bool:
        """Whether these words really are on a page that was read."""
        source, quote = self.sources.get(url), _plain(quote)
        return source is not None and len(quote) >= MIN_QUOTE and quote in _plain(source)


def _plain(text: str) -> str:
    text = text.translate(str.maketrans("‘’“”–—\u00a0", "''\"\"-- "))
    return re.sub(r"\s+", " ", text).strip().lower()
