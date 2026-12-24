"""Search for prospective job postings without needing a company list.

Only the configured search provider is contacted. No result URLs are fetched,
and no vacancy is asserted to be open based on search snippets.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
import html
import json
from pathlib import Path
import os
import re
import sys
from typing import Callable, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

DEFAULT_PROFILE = Path(__file__).with_name("profile.example.json")
SCOPES = {
    "greenhouse": "site:greenhouse.io",
    "lever": "site:lever.co",
    "ashby": "site:jobs.ashbyhq.com",
    "web": "careers jobs",
}
ATS_HOSTS = {
    "job-boards.greenhouse.io": "greenhouse",
    "boards.greenhouse.io": "greenhouse",
    "jobs.lever.co": "lever",
    "jobs.eu.lever.co": "lever_eu",
    "jobs.ashbyhq.com": "ashby",
}
UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
BOARD = r"[A-Za-z0-9_.-]+"
TRACKING = {"gclid", "fbclid", "msclkid"}
MAX_RESPONSE_BYTES = 5_000_000


@dataclass(frozen=True)
class Profile:
    roles: tuple[str, ...]
    locations: tuple[str, ...]
    scopes: tuple[str, ...]
    country: str = "IN"
    search_lang: str = "en"
    result_count: int = 10
    max_queries: int = 12
    freshness: str | None = None

    @classmethod
    def load(cls, path: Path) -> "Profile":
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("profile must be a JSON object")

        def items(name: str) -> tuple[str, ...]:
            value = raw.get(name)
            if not isinstance(value, list) or not value or len(value) > 20:
                raise ValueError(f"{name} must be a list of 1–20 strings")
            if not all(isinstance(x, str) and 0 < len(x.strip()) <= 100 for x in value):
                raise ValueError(f"invalid {name} value")
            return tuple(dict.fromkeys(x.strip() for x in value))

        scopes = items("scopes")
        if any(x not in SCOPES for x in scopes):
            raise ValueError(f"scopes must be selected from {', '.join(SCOPES)}")
        country, lang = raw.get("country", "IN"), raw.get("search_lang", "en")
        if not isinstance(country, str) or not re.fullmatch(r"[A-Z]{2}", country):
            raise ValueError("country must be a two-letter uppercase country code")
        if not isinstance(lang, str) or not re.fullmatch(r"[a-z]{2}", lang):
            raise ValueError("search_lang must be a two-letter lowercase language code")
        count, budget = raw.get("result_count", 10), raw.get("max_queries", 12)
        if type(count) is not int or not 1 <= count <= 20:
            raise ValueError("result_count must be an integer between 1 and 20")
        if type(budget) is not int or not 1 <= budget <= 100:
            raise ValueError("max_queries must be an integer between 1 and 100")
        freshness = raw.get("freshness")
        if freshness not in (None, "pd", "pw", "pm", "py"):
            raise ValueError("freshness must be null, pd, pw, pm or py")
        return cls(items("roles"), items("locations"), scopes, country, lang, count, budget, freshness)


@dataclass(frozen=True)
class SearchQuery:
    role: str
    location: str
    scope: str
    text: str


def generate_queries(profile: Profile) -> list[SearchQuery]:
    """Balanced deterministic order; one query per role/location/scope combination."""
    pairs = [(role, profile.locations[(offset + i) % len(profile.locations)])
             for offset in range(len(profile.locations))
             for i, role in enumerate(profile.roles)]
    queries = []
    for scope_offset in range(len(profile.scopes)):
        for i, (role, location) in enumerate(pairs):
            scope = profile.scopes[(i + i // len(profile.roles) + scope_offset) % len(profile.scopes)]
            # Stick to documented phrase and site: search syntax.
            phrase = '"' + role.replace('"', ' ') + '"'
            queries.append(SearchQuery(role, location, scope, f"{phrase} {location} {SCOPES[scope]}"))
    return queries


def select_queries(profile: Profile, offset: int) -> tuple[list[SearchQuery], int]:
    all_queries = generate_queries(profile)
    offset %= len(all_queries)
    n = min(profile.max_queries, len(all_queries))
    return [all_queries[(offset + i) % len(all_queries)] for i in range(n)], (offset + n) % len(all_queries)


def clean_text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    # Brave snippets can contain simple emphasis tags; keep them as plain text.
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", value)).split())[:limit]


@dataclass
class Candidate:
    key: str
    provider: str
    board: str | None
    external_job_id: str | None
    source_url: str
    title_hint: str
    snippet_hint: str
    matched_queries: list[str]
    observed_urls: list[str]
    verification_status: str = "unverified"


def parse_candidate(result: dict, query: SearchQuery) -> Candidate | None:
    raw = result.get("url")
    if not isinstance(raw, str) or len(raw) > 4096 or any(ord(c) < 32 for c in raw):
        return None
    try:
        url = urlsplit(raw)
        host = (url.hostname or "").lower()
        if (url.scheme.lower() not in {"http", "https"} or not host
                or url.username is not None or url.password is not None
                or url.port not in (None, 80 if url.scheme.lower() == "http" else 443)):
            return None
    except ValueError:
        return None
    title = clean_text(result.get("title"), 300)
    if not title:
        return None
    snippet = clean_text(result.get("description"), 2000)
    provider = ATS_HOSTS.get(host)
    board = job = None
    path = url.path.rstrip("/")
    if provider:
        if provider == "greenhouse":
            match = re.fullmatch(fr"/({BOARD})/jobs/(\d+)(?:/apply)?", path)
        else:
            match = re.fullmatch(fr"/({BOARD})/({UUID})(?:/apply)?", path)
        if not match or match.group(1) in {".", ".."}:
            return None  # avoid ATS board home pages and arbitrary paths
        board, job = match.groups()
        if provider != "greenhouse":
            job = job.lower()
        canonical_host = "job-boards.greenhouse.io" if provider == "greenhouse" else host
        job_path = f"/{board}/jobs/{job}" if provider == "greenhouse" else f"/{board}/{job}"
        canonical = urlunsplit(("https", canonical_host, job_path, "", ""))
        key = f"{provider}:{board}:{job}"
    else:
        # General web search can find proprietary career sites. Keep only
        # job/career-like URLs and label as unverified; do not infer employer or ID.
        if query.scope != "web":
            return None
        if not re.search(r"(?:^|[./_-])(careers?|jobs?|vacanc(?:y|ies)|positions?|requisitions?)(?:$|[./_?=-])",
                         host + "/" + path.lstrip("/"), re.I):
            return None
        if not re.search(r"\b(engineer|developer|sde|software|backend|programmer)\b", title, re.I):
            # Also support configurable roles outside the default software profile.
            words = re.findall(r"\w+", query.role.lower())
            if not words or not all(re.search(r"\b" + re.escape(w) + r"\b", title.lower()) for w in words):
                return None
        filtered = [(k, v) for k, v in parse_qsl(url.query, keep_blank_values=True)
                    if not k.lower().startswith("utm_") and k.lower() not in TRACKING]
        canonical = urlunsplit((url.scheme.lower(), host, url.path or "/", urlencode(filtered), ""))
        key = f"web:{canonical}"
        provider = "web"

    return Candidate(key, provider, board, job, canonical, title, snippet, [query.text], [raw])


class SearchFailure(Exception):
    def __init__(self, message: str, *, halt: bool = False):
        super().__init__(message)
        self.halt = halt


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class BraveSearch:
    ENDPOINT = "https://api.search.brave.com/res/v1/web/search"

    def __init__(self, api_key: str, profile: Profile, *, opener=None):
        if not api_key.strip() or any(c in api_key for c in "\r\n"):
            raise ValueError("BRAVE_SEARCH_API_KEY must be set")
        self.api_key = api_key.strip()
        self.profile = profile
        self.opener = opener or build_opener(_NoRedirect())

    def __call__(self, query: SearchQuery) -> list[dict]:
        params = {"q": query.text, "count": self.profile.result_count,
                  "country": self.profile.country, "search_lang": self.profile.search_lang}
        if self.profile.freshness:
            params["freshness"] = self.profile.freshness
        request = Request(self.ENDPOINT + "?" + urlencode(params),
                          headers={"Accept": "application/json", "X-Subscription-Token": self.api_key})
        try:
            with self.opener.open(request, timeout=20) as response:
                data = response.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise SearchFailure("search response exceeded size limit")
            doc = json.loads(data)
        except HTTPError as exc:
            raise SearchFailure(f"search API HTTP {exc.code}", halt=exc.code in (400, 401, 403, 429)) from None
        except (URLError, TimeoutError, OSError):
            raise SearchFailure("search API network or timeout error") from None
        except (ValueError, UnicodeError):
            raise SearchFailure("search API returned invalid JSON") from None
        if not isinstance(doc, dict) or doc.get("error"):
            raise SearchFailure("search API returned an unexpected payload")
        web = doc.get("web")
        if web is None:
            return []  # Brave can omit web results when no web matches are returned.
        if not isinstance(web, dict) or not isinstance(web.get("results"), list):
            raise SearchFailure("search API returned an invalid web.results payload")
        return [x for x in web["results"] if isinstance(x, dict)]


def discover(queries: Iterable[SearchQuery], search: Callable[[SearchQuery], list[dict]]) -> dict:
    queries = list(queries)
    seen: dict[str, Candidate] = {}
    errors = []
    completed = attempted = raw_count = duplicates = rejected = 0
    for q in queries:
        attempted += 1
        try:
            results = search(q)
        except SearchFailure as exc:
            errors.append({"query": q.text, "error": str(exc)})
            if exc.halt:
                break
            continue
        completed += 1
        for result in results:
            raw_count += 1
            candidate = parse_candidate(result, q)
            if candidate is None:
                rejected += 1
            elif candidate.key in seen:
                duplicates += 1
                existing = seen[candidate.key]
                if q.text not in existing.matched_queries:
                    existing.matched_queries.append(q.text)
                for observed in candidate.observed_urls:
                    if observed not in existing.observed_urls:
                        existing.observed_urls.append(observed)
                if not existing.snippet_hint and candidate.snippet_hint:
                    existing.snippet_hint = candidate.snippet_hint
            else:
                seen[candidate.key] = candidate
    status = "success" if not errors else "partial" if completed else "failed"
    return {
        "schema_version": 1,
        "searched_at": datetime.now(timezone.utc).isoformat(),
        "status": status,
        "queries_planned": len(queries),
        "queries_attempted": attempted,
        "queries_completed": completed,
        "raw_results": raw_count,
        "duplicates_removed": duplicates,
        "rejected_results": rejected,
        "candidate_count": len(seen),
        "errors": errors,
        "candidates": [asdict(c) for c in seen.values()],
    }


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument("--query-offset", type=int, default=0, help="cycle through the query plan between runs")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="show queries; no network or API key required")
    modes.add_argument("--demo", action="store_true", help="run with synthetic results; no network or API key required")
    parser.add_argument("--output", type=Path, help="write report to a JSON file instead of stdout")
    opts = parser.parse_args(args)
    if opts.query_offset < 0:
        parser.error("--query-offset must be non-negative")
    try:
        profile = Profile.load(opts.profile)
        queries, next_offset = select_queries(profile, opts.query_offset)
        if opts.dry_run:
            report = {"status": "dry_run", "queries": [asdict(q) for q in queries],
                      "queries_planned": len(queries), "next_query_offset": next_offset}
            exit_code = 0
        else:
            if opts.demo:
                from .demo import demo_search
                client = demo_search
            else:
                client = BraveSearch(os.environ.get("BRAVE_SEARCH_API_KEY", ""), profile)
            report = discover(queries, client)
            report["mode"] = "demo" if opts.demo else "live"
            if opts.demo:
                report["notice"] = "Synthetic test data only; not real job listings."
            report["next_query_offset"] = (opts.query_offset + report["queries_attempted"]) % len(generate_queries(profile))
            exit_code = {"success": 0, "partial": 2, "failed": 1}[report["status"]]
        serialized = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if opts.output:
            opts.output.write_text(serialized, encoding="utf-8")
        else:
            # Escaped output keeps Windows console code pages from corrupting JSON.
            print(json.dumps(report, ensure_ascii=True, indent=2))
        return exit_code
    except (ValueError, OSError) as exc:
        print(f"Discovery error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
