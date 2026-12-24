"""Read-only adapters for documented public ATS endpoints.

Candidate URL identity must be validated by the caller. Requests are built only
from recognized hostnames and validated board tokens/IDs; result URLs are never
fetched. No credentials, application submission, redirect, or automatic retry.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

from discovery.engine import BOARD, UUID

MAX_RESPONSE_BYTES = 15_000_000
MAX_DESCRIPTION = 50_000
SUPPORTED = {"greenhouse", "lever", "lever_eu", "ashby"}


class FetchError(Exception):
    def __init__(self, reason: str, *, status: int | None = None):
        super().__init__(reason)
        self.status = status


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _TextParser(HTMLParser):
    blocks = {"p", "br", "li", "div", "section", "h1", "h2", "h3", "h4", "tr"}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.ignored = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.ignored += 1
        elif tag in self.blocks:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.ignored = max(0, self.ignored - 1)
        elif tag in self.blocks:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.ignored:
            self.parts.append(data)


def plain(value: object, *, markup: bool = False, limit: int = MAX_DESCRIPTION) -> str:
    if not isinstance(value, str):
        return ""
    if markup:
        # Greenhouse may encode HTML entities around the tags.
        decoded = unescape(unescape(value))
        if re.search(r"<[A-Za-z/][^>]*>", decoded):
            parser = _TextParser()
            parser.feed(decoded)
            value = "".join(parser.parts)
        else:
            value = decoded
    value = unescape(value)
    return "\n".join(" ".join(line.split()) for line in value.splitlines() if line.strip())[:limit]


def strings(*values: object) -> list[str]:
    result: list[str] = []
    for value in values:
        if isinstance(value, list):
            result.extend(strings(*value))
        elif isinstance(value, str) and value.strip():
            result.append(value.strip()[:300])
    return list(dict.fromkeys(result))


def obj(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def safe_https(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 4096 or any(ord(c) < 32 for c in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme == "https" and url.hostname and url.username is None and url.password is None and url.port in (None, 443):
            return value
    except ValueError:
        pass
    return None


@dataclass
class Posting:
    title: str
    company_name: str | None = None
    locations: list[str] = field(default_factory=list)
    countries: list[str] = field(default_factory=list)
    workplace_type: str | None = None
    employment_type: str | None = None
    description: str = ""
    published_at: str | None = None
    updated_at: str | None = None
    application_deadline: str | None = None
    application_url: str | None = None


@dataclass
class Verification:
    status: str
    reason: str
    posting: Posting | None = None


def _valid_identity(provider: str, board: str, job_id: str) -> bool:
    if not isinstance(provider, str) or provider not in SUPPORTED:
        return False
    if not isinstance(board, str) or len(board) > 150 or board in {".", ".."} or not re.fullmatch(BOARD, board):
        return False
    pattern = r"[0-9]{1,30}" if provider == "greenhouse" else UUID
    return isinstance(job_id, str) and re.fullmatch(pattern, job_id) is not None


def _optional(value: object) -> str | None:
    return plain(value, limit=300) or None


def _deadline_passed(value: str | None, now: datetime) -> bool:
    if not value:
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed < now


def _greenhouse(data: dict, job_id: str, now: datetime) -> Verification:
    if str(data.get("id")) != job_id or not _optional(data.get("title")):
        return Verification("error", "Greenhouse response did not contain the expected posting")
    location = obj(data.get("location"))
    post = Posting(title=plain(data["title"], limit=300),
                   company_name=_optional(data.get("company_name")),
                   locations=strings(location.get("name")),
                   description=plain(data.get("content"), markup=True),
                   published_at=_optional(data.get("first_published")),
                   updated_at=_optional(data.get("updated_at")),
                   application_deadline=_optional(data.get("application_deadline")),
                   application_url=safe_https(data.get("absolute_url")))
    if _deadline_passed(post.application_deadline, now):
        return Verification("deadline_passed", "Official application deadline has passed", post)
    # Some Greenhouse board entries are generic prospect forms, not vacancies.
    if "internal_job_id" in data and data["internal_job_id"] is None:
        return Verification("unlisted", "Greenhouse prospect post is not a specific vacancy", post)
    return Verification("published", "Exact posting returned by Greenhouse public API", post)


def _lever(data: dict, job_id: str) -> Verification:
    if str(data.get("id")).lower() != job_id.lower() or not _optional(data.get("text")):
        return Verification("error", "Lever response did not contain the expected posting")
    categories = obj(data.get("categories"))
    parts = [plain(data.get("descriptionPlain")) or plain(data.get("description"), markup=True)]
    if not parts[0]:
        parts = [plain(data.get("openingPlain")) or plain(data.get("opening"), markup=True),
                 plain(data.get("descriptionBodyPlain")) or plain(data.get("descriptionBody"), markup=True)]
    if isinstance(data.get("lists"), list):
        for entry in data["lists"]:
            if isinstance(entry, dict):
                parts.extend([plain(entry.get("text")), plain(entry.get("content"), markup=True)])
    description = "\n".join(p for p in parts if p)[:MAX_DESCRIPTION]
    return Verification("published", "Exact posting returned by Lever public API",
                        Posting(title=plain(data["text"], limit=300),
                                locations=strings(categories.get("location"), categories.get("allLocations")),
                                countries=strings(data.get("country")),
                                workplace_type=_optional(data.get("workplaceType")),
                                employment_type=_optional(categories.get("commitment")),
                                description=description,
                                application_url=safe_https(data.get("applyUrl")) or safe_https(data.get("hostedUrl"))))


def _address(data: object) -> tuple[list[str], list[str]]:
    addr = obj(data)
    addr = obj(addr.get("postalAddress")) or addr
    return strings(addr.get("addressLocality"), addr.get("addressRegion")), strings(addr.get("addressCountry"))


def _ashby_job_identity(data: dict) -> tuple[str, str] | None:
    # The public board schema identifies a listing by jobUrl (not necessarily a
    # separate ID field). Match board plus UUID, not the title or search snippet.
    for candidate in (data.get("jobUrl"), data.get("applyUrl")):
        url = safe_https(candidate)
        if not url:
            continue
        parsed = urlsplit(url)
        if parsed.hostname != "jobs.ashbyhq.com":
            continue
        match = re.fullmatch(fr"/({BOARD})/({UUID})(?:/apply)?/?", parsed.path)
        if match and _valid_identity("ashby", *match.groups()):
            return match.group(1), match.group(2).lower()
    return None


def _ashby(data: dict, board: str, job_id: str) -> Verification:
    jobs = data.get("jobs")
    if not isinstance(jobs, list):
        return Verification("error", "Ashby board response lacked a jobs list")
    incomplete = False
    for entry in jobs:
        if not isinstance(entry, dict):
            incomplete = True
            continue
        identity = _ashby_job_identity(entry)
        if not identity:
            incomplete = True
            continue
        if identity[0].casefold() != board.casefold() or identity[1] != job_id.lower():
            continue
        if not _optional(entry.get("title")):
            return Verification("error", "Ashby exact posting lacked a title")
        location = strings(entry.get("location"))
        cities, countries = _address(entry.get("address"))
        location = strings(location, cities)
        if isinstance(entry.get("secondaryLocations"), list):
            for secondary in entry["secondaryLocations"]:
                if isinstance(secondary, dict):
                    extra_cities, extra_countries = _address(secondary.get("address"))
                    location = strings(location, secondary.get("location"), extra_cities)
                    countries = strings(countries, extra_countries)
        post = Posting(title=plain(entry["title"], limit=300), locations=location, countries=countries,
                       workplace_type=_optional(entry.get("workplaceType")),
                       employment_type=_optional(entry.get("employmentType")),
                       description=plain(entry.get("descriptionPlain")) or plain(entry.get("descriptionHtml"), markup=True),
                       published_at=_optional(entry.get("publishedAt")),
                       application_url=safe_https(entry.get("applyUrl")) or safe_https(entry.get("jobUrl")))
        if entry.get("isListed") is False:
            return Verification("unlisted", "Ashby marks this direct-link posting unlisted", post)
        return Verification("published", "Exact posting present on Ashby public board", post)
    if incomplete:
        return Verification("error", "Ashby board contained unidentified entries; absence is inconclusive")
    return Verification("not_found", "Exact posting is absent from the current Ashby public board")


class ATSClient:
    def __init__(self, max_requests: int = 25, *, opener=None, now: datetime | None = None):
        if type(max_requests) is not int or not 1 <= max_requests <= 100:
            raise ValueError("max_requests must be an integer from 1 to 100")
        self.max_requests = max_requests
        self.requests = 0
        self.opener = opener or build_opener(_NoRedirect())
        self.now = now or datetime.now(timezone.utc)
        self.ashby_cache: dict[str, dict | FetchError] = {}
        self.rate_limited: set[str] = set()

    def _get(self, provider: str, url: str, *, allow_list: bool = False) -> dict | list:
        if provider in self.rate_limited:
            raise FetchError("ATS rate limit reached earlier in this run", status=429)
        if self.requests >= self.max_requests:
            raise FetchError("ATS request budget exhausted")
        self.requests += 1
        request = Request(url, headers={"Accept": "application/json", "User-Agent": "JobSearch-Discovery/2.0"})
        try:
            with self.opener.open(request, timeout=20) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise FetchError("ATS payload exceeded maximum response size")
            result = json.loads(raw)
        except HTTPError as exc:
            if exc.code == 429:
                self.rate_limited.add(provider)
            raise FetchError(f"ATS HTTP {exc.code}", status=exc.code) from None
        except (URLError, OSError, TimeoutError):
            raise FetchError("ATS network or timeout error") from None
        except (UnicodeError, ValueError):
            raise FetchError("ATS returned invalid JSON") from None
        if allow_list and isinstance(result, list):
            return result
        if not isinstance(result, dict) or result.get("error"):
            raise FetchError("ATS returned an unexpected response")
        return result

    def fetch_board_page(self, provider: str, board: str, *, offset: int = 0, limit: int = 100) -> tuple[list, bool]:
        """List published board entries; bool indicates possible next page.

        All destinations are fixed public ATS APIs. The list is discovery
        evidence only; the normal verifier rechecks selected posting IDs.
        """
        if not isinstance(provider, str) or provider not in SUPPORTED or not isinstance(board, str) or len(board) > 150 or board in {".", ".."} or not re.fullmatch(BOARD, board):
            raise ValueError("Invalid ATS board")
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid board page")
        token = quote(board, safe="")
        if provider in {"lever", "lever_eu"}:
            domain = "api.lever.co" if provider == "lever" else "api.eu.lever.co"
            payload = self._get(provider, f"https://{domain}/v0/postings/{token}?mode=json&skip={offset}&limit={limit}", allow_list=True)
            if not isinstance(payload, list):
                raise FetchError("Lever board response lacked the expected list")
            return payload, len(payload) >= limit
        if offset != 0:
            raise ValueError("This public board endpoint does not support pagination")
        if provider == "greenhouse":
            payload = self._get(provider, f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs")
        else:
            payload = self._get(provider, f"https://api.ashbyhq.com/posting-api/job-board/{token}")
        jobs = payload.get("jobs")
        if not isinstance(jobs, list):
            raise FetchError("ATS board response lacked a jobs list")
        total = obj(payload.get("meta")).get("total")
        return jobs, type(total) is int and total > len(jobs)

    def verify(self, provider: str, board: str, job_id: str) -> Verification:
        if not _valid_identity(provider, board, job_id):
            return Verification("invalid", "Invalid ATS identity")
        board_path, job_path = quote(board, safe=""), quote(job_id, safe="")
        try:
            if provider == "greenhouse":
                data = self._get(provider, f"https://boards-api.greenhouse.io/v1/boards/{board_path}/jobs/{job_path}")
                return _greenhouse(data, job_id, self.now)
            if provider in {"lever", "lever_eu"}:
                domain = "api.lever.co" if provider == "lever" else "api.eu.lever.co"
                data = self._get(provider, f"https://{domain}/v0/postings/{board_path}/{job_path}")
                return _lever(data, job_id)
            # Ashby has a public board-list endpoint, so reuse it for every
            # discovered candidate on the same board in this run.
            cache_key = board.casefold()
            if cache_key not in self.ashby_cache:
                try:
                    self.ashby_cache[cache_key] = self._get(provider, f"https://api.ashbyhq.com/posting-api/job-board/{board_path}")
                except FetchError as exc:
                    self.ashby_cache[cache_key] = exc
            cached = self.ashby_cache[cache_key]
            if isinstance(cached, FetchError):
                raise cached
            return _ashby(cached, board, job_id)
        except FetchError as exc:
            if exc.status in (404, 410):
                return Verification("not_found", str(exc) + "; public posting or board unavailable")
            if str(exc) == "ATS request budget exhausted":
                return Verification("not_checked", str(exc))
            return Verification("error", str(exc))
