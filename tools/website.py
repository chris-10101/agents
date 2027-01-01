"""Reads a few useful pages from a company's public website.

Follows robots.txt, stays on the company's own site and refuses private network
addresses, since both the domain and any redirects come from outside. If the homepage
has moved to a new domain, that becomes the company's site.
"""

import ipaddress
import json
import re
import socket
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

USER_AGENT = "Mozilla/5.0 (compatible; CompanyResearchBot/1.0)"
MAX_PAGES = 5
MAX_BYTES = 2_000_000
MAX_CHARS_PER_PAGE = 6000
MAX_CHARS_PER_JOB_PAGE = 2000
MAX_REDIRECTS = 5

# Most useful first.
CAREERS = r"careers?|jobs|vacanc|join-?(us|our-?team|the-?team)|work-?(with|for)-?us|recruit|/(our-)?people/?$"
VACANCIES = r"vacanc|job|opening|opportunit|positions?|roles?/|current"
WANTED = [
    r"(?<![a-z])franchis",
    CAREERS,
    r"(?<![a-z])locations?|branches|stores?|restaurants|our-?(sites|homes|clubs|nurseries|salons|gyms)|find-?(us|a|your)",
    r"about|our-?story|who-?we-?are",
]


@dataclass
class Page:
    url: str
    text: str
    links: list[str] = field(default_factory=list)  # everything it links to or loads, on any site
    jobs: list[dict] = field(default_factory=list)  # vacancies the page describes for search engines


class _Skip(Exception):
    pass


class _Moved(_Skip):
    """Redirected to another domain."""

    def __init__(self, url: str) -> None:
        self.url = url


def same_site(host: str | None, domain: str) -> bool:
    host = (host or "").lower()
    return host == domain or host.endswith("." + domain)


def is_public_host(host: str) -> bool:
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except (OSError, UnicodeError):
        return False
    return bool(addresses) and all(ipaddress.ip_address(a.split("%")[0]).is_global for a in addresses)


def read_company_site(domain: str, client: httpx.Client | None = None,
                      max_pages: int = MAX_PAGES) -> list[Page]:
    """The homepage plus the best matching inner pages. Empty if the site can't be read."""
    client = client or httpx.Client(timeout=httpx.Timeout(10, connect=5), headers={"User-Agent": USER_AGENT})
    starts = [f"https://{domain}/", f"https://www.{domain}/"]
    moved = False
    while starts:
        start = starts.pop(0)
        try:
            robots = _robots(client, start, domain)
            url, html = _get(client, start, domain, robots)
            break
        except _Moved as new:
            if moved:
                continue  # one move is a new address, more is something else
            moved, starts = True, [new.url]
            domain = (urlsplit(new.url).hostname or "").removeprefix("www.")
        except _Skip:
            continue
    else:
        return []

    page = _parse(html, url)
    links = page.links
    pages = [page] if page.text else []

    def add(link: str) -> bool:
        try:
            final_url, html = _get(client, link, domain, robots)
        except _Skip:
            return False
        page = _parse(html, final_url)
        if not page.text or final_url.rstrip("/") in {p.url.rstrip("/") for p in pages}:
            return False
        pages.append(page)
        return True

    for link in _pick(_on_site(links, domain), domain, exclude=url)[: max_pages - 1]:
        add(link)
    if max_pages > 1 and not any(_matches(CAREERS, page.url, domain) for page in pages):
        # Often only linked from an inner page, or from a menu we can't see.
        linked = [link for page in pages for link in _on_site(page.links, domain) if _matches(CAREERS, link, domain)]
        for link in dict.fromkeys([*linked[:1], urljoin(url, "careers"), urljoin(url, "/careers")]):
            if add(link):
                break
    # How people really apply is often only shown on the vacancy list, or on one job.
    careers = next((page for page in pages[1:] if _matches(CAREERS, page.url, domain)), None)
    for _ in range(2 if careers and max_pages > 1 else 0):
        read = {page.url.rstrip("/") for page in pages}
        deeper = [link for link in _on_site(careers.links, domain) if link.rstrip("/") not in read
                  and not re.search(r"\.\w{2,4}$|/(feed|tag|category|wp-)", urlsplit(link).path) and _deeper(link, careers.url)]
        # The list of vacancies before "life here" and the like.
        deeper.sort(key=lambda link: not re.search(VACANCIES, urlsplit(link).path.removeprefix(urlsplit(careers.url).path), re.IGNORECASE))
        if not any(add(link) for link in deeper[:2]):
            break
        careers = pages[-1]
        careers.text = careers.text[:MAX_CHARS_PER_JOB_PAGE]
    return pages


def read_page(url: str, client: httpx.Client | None = None) -> Page | None:
    """One public page from any site, or None if it can't or shouldn't be read."""
    client = client or httpx.Client(timeout=httpx.Timeout(10, connect=5), headers={"User-Agent": USER_AGENT})
    try:
        host = (urlsplit(url).hostname or "").removeprefix("www.")
    except ValueError:
        return None
    try:
        robots = _robots(client, url, host)
        final_url, html = _get(client, url, host, robots)
    except _Skip:
        return None
    return _parse(html, final_url)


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
        if parts.scheme not in ("http", "https"):
            raise _Skip
        if not same_site(parts.hostname, domain):
            raise _Moved(url)
        if robots and not robots.can_fetch(USER_AGENT, url):
            raise _Skip
        if not is_public_host(parts.hostname):
            raise _Skip
        try:
            with client.stream("GET", url, follow_redirects=False) as response:
                if response.is_redirect:
                    url = _join(url, response.headers["location"])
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


def _join(url: str, target: str) -> str:
    try:
        joined = urljoin(url, target)
        urlsplit(joined).hostname
        return joined
    except ValueError:  # a malformed address
        raise _Skip from None


def _on_site(links: list[str], domain: str) -> list[str]:
    return [link for link in links
            if link.startswith("http") and same_site(urlsplit(link).hostname, domain)]


def _parse(html: str, url: str) -> Page:
    soup = BeautifulSoup(html, "html.parser")
    links = []
    for tag in soup.find_all(["a", "iframe", "script", "link", "form"]):
        target = tag.get("href") or tag.get("src") or tag.get("action")
        if not target:
            continue
        try:
            link = urljoin(url, target).split("#")[0]
            urlsplit(link).hostname
            links.append(link)
        except ValueError:
            continue
    jobs = _jobs(soup)
    for tag in soup(["script", "style", "noscript", "svg", "template"]):
        tag.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" ")).strip()
    return Page(url, text[:MAX_CHARS_PER_PAGE], list(dict.fromkeys(links)), jobs)


def _jobs(soup: BeautifulSoup) -> list[dict]:
    """Vacancies in the page's JobPosting data, which most careers sites add for Google."""
    jobs = []

    def walk(item: object) -> None:
        if isinstance(item, list):
            for part in item:
                walk(part)
        elif isinstance(item, dict):
            if item.get("@type") == "JobPosting":
                place = item.get("jobLocation")
                place = place[0] if isinstance(place, list) and place else place
                address = place.get("address") if isinstance(place, dict) else None
                jobs.append({
                    "title": str(item.get("title", ""))[:150],
                    "location": str(address.get("addressLocality", "") if isinstance(address, dict)
                                    else address or "")[:100],
                    "posted": str(item.get("datePosted", ""))[:10],
                })
            else:
                for part in item.values():
                    if isinstance(part, (dict, list)):
                        walk(part)

    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            walk(json.loads(tag.string or ""))
        except (ValueError, RecursionError):
            continue
    return jobs[:50]


def _matches(pattern: str, link: str, domain: str) -> bool:
    """Whether the path or subdomain fits, so careers.company.com counts but jobs-r-us.com/menu doesn't."""
    parts = urlsplit(link)
    subdomain = (parts.hostname or "").removesuffix(domain)
    return (re.search(pattern, subdomain + parts.path, re.IGNORECASE) is not None
            and not re.search(r"privacy|policy|terms", parts.path, re.IGNORECASE))


def _deeper(link: str, careers: str) -> bool:
    """Whether this is a page of vacancies, or a page below the careers page."""
    path, above = urlsplit(link).path, urlsplit(careers).path.rstrip("/")
    return (re.search(VACANCIES, path, re.IGNORECASE) is not None or (len(above) > 1 and path.startswith(above + "/"))) and (
        not re.search(r"privacy|policy|terms|alert|login|register|category", path, re.IGNORECASE))


def _pick(links: list[str], domain: str, exclude: str) -> list[str]:
    """One page per topic, shortest path first, so /careers beats /careers/some-old-job."""
    picked: list[str] = []
    for pattern in WANTED:
        matches = [l for l in links if l not in picked and l.rstrip("/") != exclude.rstrip("/")
                   and _matches(pattern, l, domain)]
        if matches:
            picked.append(min(matches, key=lambda l: len(urlsplit(l).path)))
    return picked[: MAX_PAGES - 1]
