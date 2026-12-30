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
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

from discovery.engine import BOARD, UUID, TENANT, WORKABLE_ID, SMART_ID, SearchQuery, parse_candidate

MAX_RESPONSE_BYTES = 15_000_000
MAX_DESCRIPTION = 50_000
SUPPORTED = {"greenhouse", "lever", "lever_eu", "ashby", "smartrecruiters", "pinpoint", "workable"}
CACHED_BOARD_PROVIDERS = {"ashby", "pinpoint", "workable"}
PAGINATED_PROVIDERS = {"lever", "lever_eu", "smartrecruiters"}
MAX_REQUESTS = 200
MAX_CANDIDATES = 200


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
    if provider in {"pinpoint", "workable"} and not re.fullmatch(TENANT, board):
        return False
    if provider in {"pinpoint", "workable", "smartrecruiters"} and board != board.lower():
        return False
    pattern = SMART_ID if provider in {"greenhouse", "smartrecruiters"} else WORKABLE_ID if provider == "workable" else UUID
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

def _new_posting(provider: str, board: str, entry: dict) -> tuple[str, Posting] | None:
    """Normalize official public API metadata; URL identities remain strict.

    Used for listing hints and independently fetched verification details.
    Descriptions may be absent in SmartRecruiters list responses.
    """
    if not isinstance(entry, dict):
        return None
    locations, countries = [], []
    company_name = workplace = employment = published = deadline = None
    descriptions = []
    if provider == "smartrecruiters":
        company, location = obj(entry.get("company")), obj(entry.get("location"))
        if str(company.get("identifier", "")).casefold() != board.casefold():
            return None
        job_id = entry.get("id")
        if not isinstance(job_id, str) or not _valid_identity(provider, board, job_id):
            return None
        title = entry.get("name")
        url = f"https://jobs.smartrecruiters.com/{board}/{job_id}"
        locations = strings(location.get("city"), location.get("region"))
        countries = strings(location.get("country"))
        company_name = _optional(company.get("name"))
        workplace = "remote" if location.get("remote") is True else None
        employment = _optional(obj(entry.get("typeOfEmployment")).get("label"))
        published = _optional(entry.get("releasedDate"))
        sections = obj(obj(entry.get("jobAd")).get("sections"))
        descriptions = [obj(sections.get(k)).get("text") for k in ("jobDescription", "qualifications", "additionalInformation")]
    elif provider == "pinpoint":
        title, url = entry.get("title"), entry.get("url")
        locations = strings(obj(entry.get("location")).get("name"))
        workplace = _optional(entry.get("workplace_type"))
        employment = _optional(entry.get("employment_type_text")) or _optional(entry.get("employment_type"))
        deadline = _optional(entry.get("deadline_at"))
        descriptions = [entry.get(k) for k in ("description", "key_responsibilities", "skills_knowledge_expertise")]
    elif provider == "workable":
        if not isinstance(entry.get("shortcode"), str):
            return None
        job_id = entry["shortcode"].upper()
        if not _valid_identity(provider, board, job_id):
            return None
        title = entry.get("title")
        url = f"https://apply.workable.com/{board}/j/{job_id}"
        locations = strings(entry.get("city"), entry.get("state"))
        countries = strings(entry.get("country"))
        address = obj(entry.get("location"))
        locations = strings(locations, address.get("city"), address.get("region"), address.get("location_str"))
        countries = strings(countries, address.get("country"), address.get("country_code"))
        if isinstance(entry.get("locations"), list):
            for address in entry["locations"]:
                address = obj(address)
                locations = strings(locations, address.get("city"), address.get("region"))
                countries = strings(countries, address.get("country_name"), address.get("country_code"))
        workplace = _optional(entry.get("workplace_type"))
        if workplace is None and entry.get("telecommuting") is True:
            workplace = "remote"
        employment = _optional(entry.get("employment_type"))
        published = _optional(entry.get("published_on"))
        descriptions = [entry.get("description")]
    else:
        return None
    candidate = parse_candidate({"url": url, "title": title}, SearchQuery("", "", "web", "official public API"))
    if not candidate or candidate.provider != provider or candidate.board != board:
        return None
    description = "\n".join(p for value in descriptions if (p := plain(value, markup=True)))[:MAX_DESCRIPTION]
    return candidate.source_url, Posting(title=candidate.title_hint, company_name=company_name,
        locations=locations, countries=countries, workplace_type=workplace, employment_type=employment,
        description=description, published_at=published, application_deadline=deadline,
        application_url=candidate.source_url)


def _new_board_entries(provider: str, payload: dict) -> list:
    entries = payload.get("data" if provider == "pinpoint" else "jobs")
    if not isinstance(entries, list):
        raise FetchError("Public board response lacked an expected posting list")
    return entries


def _new_exact(provider: str, board: str, job_id: str, data: dict, now: datetime) -> Verification:
    entries = [data] if provider == "smartrecruiters" else _new_board_entries(provider, data)
    incomplete = False
    found = []
    for entry in entries:
        normalized = _new_posting(provider, board, entry)
        if not normalized:
            incomplete = True
            continue
        url, post = normalized
        candidate = parse_candidate({"url": url, "title": post.title}, SearchQuery("", "", "web", "exact"))
        if candidate.external_job_id == job_id:
            found.append(post)
    if len(found) != 1:
        if not found and not incomplete and provider != "smartrecruiters":
            # The public feed contains all published posts for this board.
            # If an entry could not be identified, absence is inconclusive.
            return Verification("not_found", "Exact posting absent from current public board")
        return Verification("error", "Expected unique official posting identity not established")
    post = found[0]
    if _deadline_passed(post.application_deadline, now):
        return Verification("deadline_passed", "Official application deadline has passed", post)
    if not post.description:
        return Verification("error", "Exact posting lacked a readable official description")
    return Verification("published", "Exact posting returned by the documented public posting API", post)


class ATSClient:
    def __init__(self, max_requests: int = 25, *, opener=None, now: datetime | None = None):
        if type(max_requests) is not int or not 1 <= max_requests <= MAX_REQUESTS:
            raise ValueError(f"max_requests must be an integer from 1 to {MAX_REQUESTS}")
        self.max_requests = max_requests
        self.requests = 0
        self.opener = opener or build_opener(_NoRedirect())
        self.now = now or datetime.now(timezone.utc)
        self.ashby_cache: dict[str, dict | FetchError] = {}
        self.rate_limited: set[str] = set()
        self.new_board_cache: dict[tuple[str, str], dict | FetchError] = {}
        self.last_request: dict[str, float] = {}
        self.sr_country_mode: dict[tuple[str, str], bool] = {}
        self.pace = opener is None

    def _get(self, provider: str, url: str, *, allow_list: bool = False) -> dict | list:
        if provider in self.rate_limited:
            raise FetchError("ATS rate limit reached earlier in this run", status=429)
        if self.requests >= self.max_requests:
            raise FetchError("ATS request budget exhausted")
        if self.pace and provider in {"smartrecruiters", "pinpoint", "workable"}:
            delay = 2.0 if provider == "workable" else 1.0
            if provider in self.last_request:
                time.sleep(max(0, delay - (time.monotonic() - self.last_request[provider])))
            self.last_request[provider] = time.monotonic()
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
            # Workable's documented public URL redirects to its widget feed.
            # Only permit the exact same account, HTTPS, identical query, and
            # one fixed public destination. Never follow a response URL freely.
            if provider == "workable" and exc.code in (301, 302, 303, 307, 308):
                source = urlsplit(url)
                match = re.fullmatch(fr"/api/accounts/({TENANT})", source.path)
                if (source.netloc == "www.workable.com" and source.query == "details=true"
                        and match and exc.headers):
                    expected = f"https://apply.workable.com/api/v1/widget/accounts/{match.group(1)}?details=true"
                    if urljoin(url, exc.headers.get("Location", "")) == expected:
                        return self._get(provider, expected)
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

    def fetch_board_page(self, provider: str, board: str, *, offset: int = 0, limit: int = 100, country: str | None = None) -> tuple[list, bool]:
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
        if provider == "smartrecruiters":
            if country is not None and not re.fullmatch(r"[A-Z]{2}", country):
                raise ValueError("Invalid country filter")
            # Use the lowercase country code. If the first filtered page
            # is empty or does not honor the country, cross-check unfiltered
            # and keep the same pagination mode for later pages.
            mode_key = (board.casefold(), country or "")
            filtered = country is not None and self.sr_country_mode.get(mode_key, True)
            base = f"https://api.smartrecruiters.com/v1/companies/{token}/postings?limit={limit}&offset={offset}"
            data = self._get(provider, base + (f"&country={country.lower()}" if filtered else ""))
            if filtered and offset == 0:
                items = data.get("content")
                if isinstance(items, list) and (not items or any(
                        str(obj(obj(item).get("location")).get("country", "")).upper() != country for item in items)):
                    self.sr_country_mode[mode_key] = False
                    data = self._get(provider, base)
                else:
                    self.sr_country_mode[mode_key] = True
            entries, total = data.get("content"), data.get("totalFound")
            if (not isinstance(entries, list) or type(total) is not int or total < 0 or len(entries) > limit
                    or (entries and offset + len(entries) > total)):
                raise FetchError("SmartRecruiters returned invalid pagination metadata")
            if not entries and total > offset:
                raise FetchError("SmartRecruiters returned an unexpectedly empty page")
            return entries, offset + len(entries) < total
        if provider in {"pinpoint", "workable"}:
            if offset != 0 or not _valid_identity(provider, board, "A123456789" if provider == "workable" else "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"):
                raise ValueError("Invalid public board page")
            payload = self._read_new_board(provider, board)
            return _new_board_entries(provider, payload), False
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

    def _read_new_board(self, provider: str, board: str) -> dict:
        if provider == "pinpoint":
            url = f"https://{board}.pinpointhq.com/postings.json"
        elif provider == "workable":
            url = f"https://www.workable.com/api/accounts/{quote(board, safe='')}?details=true"
        else:
            raise ValueError("Unsupported new cached board")
        return self._get(provider, url)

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
            if provider == "smartrecruiters":
                data = self._get(provider, f"https://api.smartrecruiters.com/v1/companies/{board_path}/postings/{job_path}")
                return _new_exact(provider, board, job_id, data, self.now)
            if provider in {"pinpoint", "workable"}:
                key = provider, board
                if key not in self.new_board_cache:
                    try:
                        self.new_board_cache[key] = self._read_new_board(provider, board)
                    except FetchError as exc:
                        self.new_board_cache[key] = exc
                cached = self.new_board_cache[key]
                if isinstance(cached, FetchError):
                    raise cached
                return _new_exact(provider, board, job_id, cached, self.now)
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
            if exc.status in (404, 410) and provider not in {"pinpoint", "workable"}:
                return Verification("not_found", str(exc) + "; public posting or board unavailable")
            if str(exc) == "ATS request budget exhausted":
                return Verification("not_checked", str(exc))
            return Verification("error", str(exc))
