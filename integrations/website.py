"""Reads a few useful pages from a company's public website.

Follows robots.txt, stays on the company's own site and refuses private network
addresses, since both the domain and any redirects come from outside.
"""

import ipaddress
import re
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

USER_AGENT = "Mozilla/5.0 (compatible; CompanyResearchBot/1.0)"
MAX_PAGES = 5
MAX_BYTES = 2_000_000
MAX_CHARS_PER_PAGE = 6000
MAX_REDIRECTS = 5

# Most useful first.
WANTED = [
    r"franchis",
    r"careers?|jobs|vacanc|join-?us|work-?(with|for)-?us|recruit",
    r"locations?|branches|stores?|restaurants|our-?(sites|homes|clubs|nurseries|salons|gyms)|find-?(us|a|your)",
    r"about|our-?story|who-?we-?are",
]


@dataclass
class Page:
    url: str
    text: str


class _Skip(Exception):
    pass


def same_site(host: str | None, domain: str) -> bool:
    host = (host or "").lower()
    return host == domain or host.endswith("." + domain)


def is_public_host(host: str) -> bool:
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except (OSError, UnicodeError):
        return False
    return bool(addresses) and all(ipaddress.ip_address(a.split("%")[0]).is_global for a in addresses)


def read_company_site(domain: str, client: httpx.Client | None = None) -> list[Page]:
    """The homepage plus the best matching inner pages. Empty if the site can't be read."""
    client = client or httpx.Client(timeout=20, headers={"User-Agent": USER_AGENT})
    for start in (f"https://{domain}/", f"https://www.{domain}/"):
        try:
            robots = _robots(client, start, domain)
            url, html = _get(client, start, domain, robots)
            break
        except _Skip:
            continue
    else:
        return []

    text, links = _parse(html, url, domain)
    pages = [Page(url, text)] if text else []
    for link in _pick(links, exclude=url):
        try:
            final_url, html = _get(client, link, domain, robots)
        except _Skip:
            continue
        text, _ = _parse(html, final_url, domain)
        if text and final_url not in {p.url for p in pages}:
            pages.append(Page(final_url, text))
    return pages


def _robots(client: httpx.Client, start: str, domain: str) -> RobotFileParser:
    parser = RobotFileParser()
    try:
        _, text = _get(client, urljoin(start, "/robots.txt"), domain, None, "text/")
        parser.parse(text.splitlines())
    except _Skip:
        parser.parse([])  # no readable robots.txt means no restrictions
    return parser


def _get(client: httpx.Client, url: str, domain: str, robots: RobotFileParser | None,
         content_type: str = "text/html") -> tuple[str, str]:
    for _ in range(MAX_REDIRECTS + 1):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not same_site(parts.hostname, domain):
            raise _Skip
        if robots and not robots.can_fetch(USER_AGENT, url):
            raise _Skip
        if not is_public_host(parts.hostname):
            raise _Skip
        try:
            with client.stream("GET", url, follow_redirects=False) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["location"])
                    continue
                if response.status_code != 200 or not response.headers.get(
                    "content-type", ""
                ).startswith(content_type):
                    raise _Skip
                body = b""
                for chunk in response.iter_bytes():
                    body += chunk
                    if len(body) >= MAX_BYTES:
                        break
                return url, body.decode(response.encoding or "utf-8", errors="replace")
        except (httpx.HTTPError, httpx.InvalidURL, LookupError):
            raise _Skip from None
    raise _Skip


def _parse(html: str, url: str, domain: str) -> tuple[str, list[str]]:
    soup = BeautifulSoup(html, "html.parser")
    links = []
    for anchor in soup.find_all("a", href=True):
        try:
            link = urljoin(url, anchor["href"]).split("#")[0]
            if same_site(urlsplit(link).hostname, domain):
                links.append(link)
        except ValueError:
            continue
    for tag in soup(["script", "style", "noscript", "svg", "template"]):
        tag.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" ")).strip()
    return text[:MAX_CHARS_PER_PAGE], list(dict.fromkeys(links))


def _pick(links: list[str], exclude: str) -> list[str]:
    """One page per topic, shortest path first, so /careers beats /careers/some-old-job."""
    picked: list[str] = []
    for pattern in WANTED:
        matches = [l for l in links
                   if l not in picked and l.rstrip("/") != exclude.rstrip("/")
                   and re.search(pattern, urlsplit(l).path, re.IGNORECASE)]
        if matches:
            picked.append(min(matches, key=lambda l: len(urlsplit(l).path)))
    return picked[: MAX_PAGES - 1]
