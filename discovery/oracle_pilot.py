"""Bounded, read-only probe of Honeywell's public Oracle career-site pages.

This is NOT a production ATS adapter: no closure claims, matching, persistence,
Tavily, Oracle internal REST APIs, browser stealth or authentication.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, build_opener
from urllib.robotparser import RobotFileParser
from xml.etree import ElementTree as ET

from verification.ats import _NoRedirect, plain

HOST = "careers.honeywell.com"
ROOT = f"https://{HOST}"
# Independently identified Honeywell public Oracle Candidate Experience host.
# This is permitted ONLY as a robots.txt redirect destination, not a fallback
# crawler origin or internal API host.
POLICY_HOSTS = {HOST, "ibqbjb.fa.ocs.oraclecloud.com"}
POLICY_REDIRECT_LIMIT = 5
POLICY_NOT_FOUND = ROOT + "/errors/404"
LISTING = ROOT + "/en/sites/Honeywell/jobs?location=India&locationLevel=country"
AGENT = "JobSearchDiscovery"
JOB_PATH = re.compile(r"/en/sites/Honeywell/job/([0-9]{1,30})/?")
MAX_BYTES = 5_000_000


class ProbeError(Exception):
    pass


class RedirectError(ProbeError):
    def __init__(self, status, location):
        super().__init__(f"HTTP {status}")
        self.location = location


def policy_redirect(location, base):
    """Follow approved robots files or the observed same-origin 404 handler."""
    if not isinstance(location, str) or len(location) > 2048 or any(ord(c) < 32 for c in location):
        return None
    try:
        url = urlsplit(urljoin(base, location))
        # Honeywell's observed robots redirect. The caller must verify the
        # actual HTTP status; a soft-404 HTML response is not permission.
        if url.geturl() == POLICY_NOT_FOUND and urlsplit(base).netloc == HOST:
            return POLICY_NOT_FOUND
        if (url.scheme == "https" and url.netloc in POLICY_HOSTS
                and not url.query and not url.fragment
                and re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)*robots\.txt", url.path, re.I)
                and not any(p.lower() in {"hcmrestapi", "api", "admin", "login"} for p in url.path.split("/"))):
            return f"https://{url.netloc}{url.path}"
    except ValueError:
        pass
    return None


def redirect_summary(location, base):
    # Do not print query parameters, fragments or credential-bearing URLs.
    if isinstance(location, str) and len(location) <= 2048:
        try:
            url = urlsplit(urljoin(base, location))
            host = url.hostname or "(unknown host)"
            path = url.path[:200]
            if re.fullmatch(r"[A-Za-z0-9.-]+", host) and re.fullmatch(r"/[A-Za-z0-9_./-]*", path):
                return host + path
            if re.fullmatch(r"[A-Za-z0-9.-]+", host):
                return host + " (path omitted)"
        except ValueError:
            pass
    return "(unavailable)"


def allowed_url(value, base=ROOT):
    """Only public HTTPS pages on the configured exact host, never APIs."""
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 32 for c in value):
        return None
    try:
        url = urlsplit(urljoin(base, value))
        if (url.scheme != "https" or url.netloc != HOST or url.fragment
                or url.username is not None or "%" in url.path):
            return None
        if JOB_PATH.fullmatch(url.path):
            return ROOT + url.path.rstrip("/")
        if url.path == "/en/sites/Honeywell/jobs" and ROOT + url.path + "?" + url.query == LISTING:
            return LISTING
        if (not url.query and not any(p in {".", ".."} for p in url.path.split("/"))
                and not url.path.startswith(("/hcmRestApi/", "/api/"))
                and re.search(r"(?:sitemap|jobpostings|careersitepages)", url.path, re.I)
                and re.fullmatch(r"/[A-Za-z0-9_./-]+", url.path)):
            return ROOT + url.path
    except ValueError:
        pass
    return None


class PublicPage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.scripts = []
        self.capture = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"a", "link"} and attrs.get("href"):
            self.links.append(attrs["href"])
        if tag == "script" and attrs.get("type", "").lower() == "application/ld+json":
            self.capture, self.parts = True, []

    def handle_data(self, data):
        if self.capture:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.capture:
            self.scripts.append("".join(self.parts))
            self.capture = False


def parse_page(body):
    page = PublicPage()
    page.feed(body)
    page.close()
    return page


def parse_sitemap(body):
    if re.search(r"<!\s*(DOCTYPE|ENTITY)", body, re.I):
        raise ProbeError("Unsafe XML declarations")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise ProbeError("Not a readable XML sitemap") from exc
    kind = root.tag.rsplit("}", 1)[-1]
    if kind not in {"urlset", "sitemapindex"}:
        raise ProbeError("Unexpected sitemap format")
    return [e.text.strip() for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "loc" and e.text]


def job_objects(value):
    if isinstance(value, list):
        for item in value:
            yield from job_objects(item)
    elif isinstance(value, dict):
        types = value.get("@type", [])
        if types == "JobPosting" or (isinstance(types, list) and "JobPosting" in types):
            yield value
        if "@graph" in value:
            yield from job_objects(value["@graph"])


def job_summary(page, url):
    found = []
    for script in page.scripts:
        try:
            found.extend(job_objects(json.loads(script)))
        except (ValueError, RecursionError):
            continue
    if len(found) != 1:
        return {"url": url, "status": "structured_data_unconfirmed"}
    job = found[0]
    # A public page may be an error page, redirect or unrelated job. Do not
    # accept mismatched explicit identity, or incomplete structured data.
    if "url" in job and allowed_url(job["url"], url) != url:
        return {"url": url, "status": "identity_mismatch"}
    title = plain(job.get("title"), limit=300)
    description = plain(job.get("description"), markup=True)
    if not title or not description:
        return {"url": url, "status": "structured_data_incomplete"}
    loc = job.get("jobLocation", [])
    if isinstance(loc, dict):
        loc = [loc]
    locations = []
    for item in loc if isinstance(loc, list) else []:
        address = item.get("address") if isinstance(item, dict) else None
        if isinstance(address, dict):
            parts = [plain(address.get(k), limit=100) for k in ("addressLocality", "addressRegion", "addressCountry")]
            if any(parts):
                locations.append(", ".join(p for p in parts if p))
    return {"url": url, "status": "structured_data_found", "title": title,
            "locations": list(dict.fromkeys(locations)), "description_chars": len(description),
            "date_posted": plain(job.get("datePosted"), limit=100),
            "valid_through": plain(job.get("validThrough"), limit=100)}
    

class Client:
    def __init__(self, limit):
        self.limit = limit
        self.attempts = 0
        self.last = None
        self.delay = 1.0
        self.robots = None
        self.policy_status = "unconfirmed"
        self.wildcard_denials = []
        self.halted = False
        self.opener = build_opener(_NoRedirect())

    def _request(self, url):
        if self.halted or self.attempts >= self.limit:
            raise ProbeError("Request cap or site-wide stop reached")
        if self.last is not None:
            time.sleep(max(0, self.delay - (time.monotonic() - self.last)))
        self.attempts += 1
        try:
            with self.opener.open(Request(url, headers={"User-Agent": AGENT + "/1.0",
                                                       "Accept": "text/html, application/xml, text/plain, */*"}),
                                  timeout=15) as response:
                data = response.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise ProbeError("Response exceeds size cap")
                return data.decode("utf-8-sig", errors="strict")
        except HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                raise RedirectError(exc.code, exc.headers.get("Location") if exc.headers else None) from None
            if exc.code in (401, 403, 429, 503) or 300 <= exc.code < 400:
                self.halted = True
            raise ProbeError(f"HTTP {exc.code}") from None
        except (URLError, TimeoutError, OSError, UnicodeError):
            self.halted = True
            raise ProbeError("Network, TLS, timeout or text decoding error") from None
        finally:
            self.last = time.monotonic()

    def policy(self):
        target = ROOT + "/robots.txt"
        visited = {target}
        while True:
            try:
                body = self._request(target)
                if target == POLICY_NOT_FOUND:
                    self.halted = True
                    raise ProbeError("robots.txt redirected to an error handler without a confirmed HTTP 404")
                self.policy_status = "text_policy"
                break
            except RedirectError as exc:
                if target == POLICY_NOT_FOUND:
                    self.halted = True
                    raise ProbeError("robots.txt error handler redirected again; policy remains unconfirmed") from None
                next_url = policy_redirect(exc.location, target)
                if not next_url:
                    self.halted = True
                    raise ProbeError(f"{exc}; unapproved robots redirect to {redirect_summary(exc.location, target)}") from None
                if next_url in visited or len(visited) > POLICY_REDIRECT_LIMIT:
                    self.halted = True
                    raise ProbeError("robots.txt redirect loop or redirect cap") from None
                visited.add(next_url)
                target = next_url
            except ProbeError as exc:
                # Only a direct 404 or the observed same-origin 404 handler
                # returning an actual HTTP 404 establishes a missing policy.
                # Other redirects, auth errors, rate limits and server/network
                # failures do not establish that the resource is unavailable.
                if str(exc) != "HTTP 404" or (len(visited) != 1 and target != POLICY_NOT_FOUND):
                    raise
                self.policy_status = "missing_http_404"
                body = ""
                break
        if re.search(r"<\s*(html|!doctype)", body, re.I):
            raise ProbeError("robots.txt did not contain a text policy")
        meaningful = [line.split("#", 1)[0].strip() for line in body.splitlines()]
        if any(meaningful) and not any(re.match(r"(?i)^(?:user-agent|sitemap)\s*:", line)
                                      for line in meaningful):
            raise ProbeError("robots.txt response lacks recognizable policy directives")
        # urllib.robotparser does not implement wildcard path rules. Enforce
        # matching wildcard disallows conservatively, even from other groups;
        # do not use an Allow exception to override them.
        for term in re.findall(r"(?im)^\s*disallow\s*:\s*([^#\r\n]+)", body):
            term = term.strip()
            if "*" in term or "$" in term:
                anchored = term.endswith("$")
                expr = re.escape(term.removesuffix("$")).replace(r"\*", ".*")
                self.wildcard_denials.append(re.compile("^" + expr + ("$" if anchored else "")))
        self.robots = RobotFileParser()
        self.robots.parse(body.splitlines())
        for agent in (AGENT, "*"):
            delay = self.robots.crawl_delay(agent)
            rate = self.robots.request_rate(agent)
            if delay is not None:
                self.delay = max(self.delay, delay)
            if rate is not None and rate.requests > 0:
                self.delay = max(self.delay, rate.seconds / rate.requests)
        if self.delay > 15:
            raise ProbeError("Site requests a crawl delay beyond the pilot limit")
        return self.robots.site_maps() or []

    def get(self, url):
        if allowed_url(url) != url or self.robots is None:
            raise ProbeError("Unapproved public URL or unavailable robots policy")
        path = urlsplit(url).path
        query = urlsplit(url).query
        target = path + ("?" + query if query else "")
        if (not self.robots.can_fetch(AGENT, url)
                or any(rule.search(target) for rule in self.wildcard_denials)):
            raise ProbeError("robots.txt disallows this page")
        try:
            return self._request(url)
        except RedirectError as exc:
            self.halted = True
            raise ProbeError(f"{exc}; public page redirect to {redirect_summary(exc.location, url)}") from None


def probe(client, max_jobs=5):
    report = {"schema_version": 1, "mode": "oracle_public_pilot", "company": "Honeywell",
              "checked_at": datetime.now(timezone.utc).isoformat(), "listing_url": LISTING,
              "status": "inconclusive", "tavily_credits_used": 0, "job_links_found": 0,
              "sampled_jobs": [], "structured_jobs_found": 0, "advertised_sitemaps_found": 0,
              "errors": [], "coverage": "sample only; not a complete job inventory"}
    jobs, maps = {}, {}
    def collect(links, base):
        for link in links:
            target = allowed_url(link, base)
            if target and target != LISTING:
                if JOB_PATH.fullmatch(urlsplit(target).path):
                    jobs.setdefault(target, None)
                else:
                    maps.setdefault(target, None)

    try:
        collect(client.policy(), ROOT)
        report["robots_policy_status"] = getattr(client, "policy_status", "unconfirmed")
    except ProbeError as exc:
        report["robots_policy_status"] = "unconfirmed"
        report["errors"].append(f"robots: {exc}")
        report["requests_attempted"] = client.attempts
        return report
    try:
        collect(parse_page(client.get(LISTING)).links, LISTING)
    except ProbeError as exc:
        report["errors"].append(f"listing: {exc}")
    # Use only public sitemap URLs actually advertised by the site. Prefer
    # jobPosting sitemaps when available. Never guess internal routes.
    visited = set()
    while not jobs and len(visited) < 3 and not client.halted and client.attempts < client.limit:
        pending = sorted(set(maps) - visited, key=lambda u: ("jobpostings" not in u.lower(), u))
        if not pending:
            break
        target = pending[0]
        visited.add(target)
        try:
            collect(parse_sitemap(client.get(target)), target)
        except ProbeError as exc:
            report["errors"].append(f"sitemap: {exc}")
    report["job_links_found"] = len(jobs)
    for target in list(jobs)[:max_jobs]:
        if client.halted or client.attempts >= client.limit:
            break
        try:
            report["sampled_jobs"].append(job_summary(parse_page(client.get(target)), target))
        except ProbeError as exc:
            report["sampled_jobs"].append({"url": target, "status": "inconclusive", "reason": str(exc)})
    report["structured_jobs_found"] = sum(j["status"] == "structured_data_found" for j in report["sampled_jobs"])
    report["advertised_sitemaps_found"] = len(maps)
    report["requests_attempted"] = client.attempts
    if report["structured_jobs_found"]:
        report["status"] = "sample_confirmed"
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-requests", type=int, choices=range(2, 13), default=10)
    parser.add_argument("--max-jobs", type=int, choices=range(1, 6), default=5)
    args = parser.parse_args()
    report = probe(Client(args.max_requests), args.max_jobs)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, ensure_ascii=False)
    print(json.dumps(report, indent=2, ensure_ascii=True))
    # An inconclusive result is intentionally nonzero: never pass it off as
    # a successful connector just because Python executed correctly.
    return 0 if report["status"] == "sample_confirmed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
