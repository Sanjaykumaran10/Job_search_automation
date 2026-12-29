"""Bounded, read-only scanning of reviewed employer careers pages.

Unknown search URLs are leads, never fetch targets. Only source-controlled
sites are fetched, with an explicit role-link pattern and robots check.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urljoin, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler
from urllib.robotparser import RobotFileParser

from discovery.engine import Candidate

USER_AGENT = "JobSearchMonitoringBot/1.0"
MAX_BYTES = 2_000_000
MAX_ROLES = 100
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,79}")
CLOSED = re.compile(r"\b(?:position (?:closed|filled)|no longer (?:accepting|available)|applications closed)\b", re.I)


@dataclass(frozen=True)
class Site:
    company: str
    careers_url: str
    apply_path: str
    role_parameter: str
    locations: tuple[str, ...]

    @property
    def host(self):
        return urlsplit(self.careers_url).hostname

    def application_url(self, slug):
        return f"https://{self.host}{self.apply_path}?{self.role_parameter}={slug}"


# Add sites only after reviewing employer ownership, robots, listing semantics
# and a role-specific application link. Never auto-promote a search result.
SITES = (Site("RedCloud Soft Solutions", "https://redcloudsolutions.in/careers",
              "/career-portal", "role", ("Chennai (OMR)",)),)
BY_HOST = {site.host: site for site in SITES}


def parse_application(value, site=None):
    """Canonical identity; accepts only a reviewed host, path and one role slug."""
    if not isinstance(value, str) or len(value) > 600 or any(c.isspace() for c in value):
        return None
    try:
        url = urlsplit(value)
        registered = BY_HOST.get(url.hostname)
        if (registered is None or (site is not None and site != registered)
                or url.scheme != "https" or url.netloc != registered.host
                or url.path != registered.apply_path or url.fragment):
            return None
        pairs = parse_qsl(url.query, keep_blank_values=True)
        if len(pairs) != 1 or pairs[0][0] != registered.role_parameter or not SLUG.fullmatch(pairs[0][1]):
            return None
        if registered.application_url(pairs[0][1]) != value:
            return None
        return registered, pairs[0][1]
    except ValueError:
        return None


@dataclass
class Node:
    tag: str
    attrs: dict
    parent: Node | None = field(repr=False)
    children: list = field(default_factory=list)

    def descendants(self, tag=None):
        for child in self.children:
            if isinstance(child, Node):
                if tag is None or child.tag == tag:
                    yield child
                yield from child.descendants(tag)

    def text(self):
        return " ".join(" ".join(child.text() if isinstance(child, Node) else child
                                for child in self.children).split())


class Page(HTMLParser):
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
            "meta", "param", "source", "track", "wbr"}
    IGNORE = {"script", "style", "template", "noscript"}

    def __init__(self, markup):
        super().__init__(convert_charrefs=True)
        self.root = Node("root", {}, None)
        self.stack = [self.root]
        self.count = 0
        self.feed(markup)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.count += 1
        if self.count > 30000 or len(self.stack) > 100:
            raise ValueError("Career page exceeded parser bounds")
        node = Node(tag, dict(attrs), self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if not any(n.tag in self.IGNORE or "hidden" in n.attrs
                   or n.attrs.get("aria-hidden") == "true" for n in self.stack):
            self.stack[-1].children.append(data)


@dataclass(frozen=True)
class Listing:
    slug: str
    title: str
    locations: tuple[str, ...]
    description: str
    employment_type: str | None
    application_url: str


def extract_listings(markup: str, site: Site) -> list[Listing]:
    """Extract one job per role-specific Apply link in its own heading/card.

    A generic careers/interest form, snippets, scripts, duplicate ambiguous
    cards, or markup with no recognizable jobs never establish an open role.
    """
    root = Page(markup).root
    found = {}
    ambiguous = set()
    for link in root.descendants("a"):
        if not re.search(r"\bapply\b", link.text(), re.I):
            continue
        href = link.attrs.get("href")
        if not isinstance(href, str) or not href:
            continue
        identity = parse_application(urljoin(site.careers_url, href), site)
        if identity is None:
            continue
        _, slug = identity
        card = link.parent
        while card and card.tag not in {"body", "html", "root"}:
            headings = [h for h in card.descendants() if h.tag in {"h2", "h3", "h4"}]
            links = {parsed[1] for a in card.descendants("a")
                     if (parsed := parse_application(urljoin(site.careers_url, a.attrs.get("href") or ""), site))}
            if len(headings) > 1 or len(links) > 1:
                break
            if len(headings) == 1 and links == {slug}:
                title, body = headings[0].text(), card.text()
                # Require structured role evidence rather than just a generic
                # link. A card can lack an experience minimum (manual review).
                experience = re.search(r"\bExperience\s*:\s*((?:fresher\s+to\s+)?\d{1,2}(?:\s*(?:to|[-–—])\s*\d{1,2}|\+)?\s*years?|fresher)\b", body, re.I)
                locations = tuple(loc for loc in site.locations if loc.casefold() in body.casefold())
                employment = re.search(r"\b(full[ -]?time|part[ -]?time|contract|internship)\b", body, re.I)
                if (0 < len(title) <= 150 and 20 <= len(body) <= 8000
                        and not CLOSED.search(body) and (locations or experience)):
                    # Preserve the experience field on its own line so the
                    # existing evidence extractor recognizes the exact range.
                    desc = (f"Experience: {experience.group(1)}\n" if experience else "") + body
                    listing = Listing(slug, title, locations, desc,
                                      employment.group(1) if employment else None, site.application_url(slug))
                    if slug in found and found[slug] != listing:
                        ambiguous.add(slug)
                    else:
                        found[slug] = listing
                    break
            card = card.parent
    if ambiguous or not found or len(found) > MAX_ROLES:
        raise ValueError("No unambiguous role cards found; page requires manual review")
    return sorted(found.values(), key=lambda x: x.slug)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(site: Site, *, opener=None) -> str:
    """One robots request and one HTML request; never sign in or follow links."""
    if site not in SITES:
        raise ValueError("Unknown career site")
    opener = opener or build_opener(ProxyHandler({}), NoRedirect())

    def read(url, kind):
        req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": kind})
        with opener.open(req, timeout=15) as response:
            if response.geturl() != url or response.status != 200:
                raise ValueError("Career site redirect or non-success response")
            data = response.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("Career site response too large")
            if kind == "text/plain" and response.headers.get_content_type() not in ("text/plain", "text/x-robots"):
                raise ValueError("Robots response is not plain text")
            if kind == "text/html" and response.headers.get_content_type() not in ("text/html", "application/xhtml+xml"):
                raise ValueError("Not a public HTML vacancy listing")
            return data.decode("utf-8", errors="replace")

    robots_url = f"https://{site.host}/robots.txt"
    try:
        robots = read(robots_url, "text/plain")
    except HTTPError as exc:
        if exc.code != 404:
            raise ValueError("Robots policy inaccessible; skip site") from None
        robots = ""
    policy = RobotFileParser()
    policy.parse(robots.splitlines())
    if not policy.can_fetch(USER_AGENT, site.careers_url):
        raise ValueError("Robots policy disallows careers scan")
    # Avoid a repeated scan that could violate site-specific pacing.
    if policy.crawl_delay(USER_AGENT) or policy.request_rate(USER_AGENT):
        raise ValueError("Site specifies crawl pacing; manual review required")
    return read(site.careers_url, "text/html")


def scan(fetcher=fetch) -> dict:
    candidates, sites = [], []
    for site in SITES:
        try:
            roles = extract_listings(fetcher(site), site)
        except (OSError, ValueError, HTTPError, URLError):
            sites.append({"company": site.company, "career_url": site.careers_url,
                          "status": "error", "reason": "Public listing/robots unavailable or markup not recognized"})
            continue
        sites.append({"company": site.company, "career_url": site.careers_url, "status": "success",
                      "candidate_count": len(roles)})
        for role in roles:
            candidates.append(asdict(Candidate(
                f"direct:{site.host}:{role.slug}", "direct", site.host, role.slug,
                role.application_url, role.title, "", [site.careers_url], [site.careers_url])))
    completed = sum(s["status"] == "success" for s in sites)
    return {"schema_version": 1, "mode": "live", "source": "direct_careers",
            "status": "success" if completed == len(sites) else "partial" if completed else "failed",
            "searched_at": datetime.now(timezone.utc).isoformat(), "sites_planned": len(sites),
            "sites_completed": completed, "candidate_count": len(candidates), "sites": sites,
            "candidates": candidates, "tavily_credits_used": 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = scan()
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "candidates"}, ensure_ascii=True))
    return {"success": 0, "partial": 2, "failed": 1}[report["status"]]


if __name__ == "__main__":
    sys.exit(main())
