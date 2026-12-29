"""Bounded India Jooble API discovery. Portal listings are unverified leads."""
from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import quote, urlsplit

from .engine import Candidate, SearchQuery, clean_text, parse_candidate
from .direct_careers import parse_application
from .providers import JsonSearchProvider, SearchFailure

KEY_ENV = "JOOBLE_API_KEY"
ENDPOINT = "https://in.jooble.org/api/"
MAX_QUERIES = 12
RESULTS_PER_QUERY = 15
MAX_OFFICIAL_CANDIDATES = 20
# The India profile has six roles, rotated in two three-role groups.
ROLES = (("Software Engineer I", "Java Developer", "PL/SQL Developer"),
         ("Software Developer", "Backend Developer", "Oracle Developer"))
LOCATIONS = ("Bengaluru", "Chennai", "Coimbatore", "India")


def query_plan(day=None):
    day = day or datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    return [SearchQuery(role, location, "web", f"Jooble: {role} | {location if location != 'India' else 'Remote India'}")
            for role in ROLES[day.toordinal() % 2] for location in LOCATIONS]


def parameters(query):
    return {"keywords": query.role + (" remote" if query.location == "India" else ""),
            "location": query.location, "page": 1, "ResultOnPage": RESULTS_PER_QUERY}


class JoobleSearch(JsonSearchProvider):
    NAME = "jooble"
    KEY_ENV = KEY_ENV

    def __init__(self, key, *, opener=None):
        # Key is embedded in a path per the official API contract. Reject
        # whitespace and control characters; percent-encode it; never log URLs.
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._~-]{1,256}", key.strip()) or key.strip() in (".", ".."):
            raise ValueError("JOOBLE_API_KEY has an invalid format")
        super().__init__(key, None, opener=opener)
        self.ENDPOINT = ENDPOINT + quote(self.api_key, safe="")

    def __call__(self, query):
        data = self._post(parameters(query), {})
        jobs = data.get("jobs")
        if not isinstance(jobs, list):
            raise SearchFailure("jooble search API returned an invalid jobs payload")
        # Enforce our local result cap even if the service ignores ResultOnPage.
        return jobs[:RESULTS_PER_QUERY]


def safe_link(value):
    if not isinstance(value, str) or len(value) > 4096 or any(c.isspace() or ord(c) < 32 for c in value):
        return None
    try:
        url = urlsplit(value)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.password is not None or url.port not in (None, 443)):
            return None
    except ValueError:
        return None
    return value


def official_candidate(row, query):
    url = safe_link(row.get("link"))
    title = clean_text(row.get("title"), 300)
    if not url or not title:
        return None
    snippet = clean_text(row.get("snippet"), 2000)
    direct = parse_application(url)
    if direct:
        site, slug = direct
        return Candidate(f"direct:{site.host}:{slug}", "direct", site.host, slug, url,
                         title, snippet, [query.text], [url])
    candidate = parse_candidate({"url": url, "title": title, "description": snippet}, query)
    return candidate if candidate and candidate.provider != "web" else None


def portal_lead(row, query):
    url = safe_link(row.get("link"))
    title = clean_text(row.get("title"), 300)
    job_id = row.get("id")
    if (not url or not title or type(job_id) is not int or job_id <= 0
            or len(str(job_id)) > 30):
        return None
    # Retain only Jooble's India portal links in the manual lead queue.
    # No redirects, result-page extraction, or untrusted host fetches.
    host = urlsplit(url).hostname
    if host != "in.jooble.org":
        return None
    return {"id": str(job_id), "title": title, "company": clean_text(row.get("company"), 200),
            "location": clean_text(row.get("location"), 200), "url": url,
            "snippet": clean_text(row.get("snippet"), 2000),
            "source_hint": clean_text(row.get("source"), 200),
            "salary_hint": clean_text(row.get("salary"), 100),
            "updated_hint": clean_text(row.get("updated"), 100),
            "matched_queries": [query.text], "status": "unverified"}


def collect(search, queries):
    queries = list(queries)[:MAX_QUERIES]
    candidates, leads, lead_urls, errors = {}, {}, set(), []
    attempted = completed = duplicates = rejected = omitted = 0
    for query in queries:
        attempted += 1
        try:
            rows = search(query)
        except SearchFailure as exc:
            errors.append({"query": query.text, "error": str(exc)})
            if exc.halt:
                break
            continue
        completed += 1
        for row in rows:
            if not isinstance(row, dict):
                rejected += 1
                continue
            candidate = official_candidate(row, query)
            if candidate:
                if candidate.key in candidates:
                    duplicates += 1
                elif len(candidates) >= MAX_OFFICIAL_CANDIDATES:
                    omitted += 1
                else:
                    candidates[candidate.key] = asdict(candidate)
                continue
            lead = portal_lead(row, query)
            if not lead:
                rejected += 1
                continue
            # Canonical portal ID is preferred; strip query/fragment tracking
            # from URLs for within-run duplicate detection only.
            parsed = urlsplit(lead["url"])
            url_key = (parsed.hostname, parsed.path.rstrip("/"))
            if lead["id"] in leads or url_key in lead_urls:
                duplicates += 1
                if lead["id"] in leads and query.text not in leads[lead["id"]]["matched_queries"]:
                    leads[lead["id"]]["matched_queries"].append(query.text)
                continue
            leads[lead["id"]] = lead
            lead_urls.add(url_key)
    status = "success" if not errors and not omitted else "partial" if completed else "failed"
    return {"schema_version": 1, "mode": "live", "source": "jooble", "status": status,
            "queries_planned": len(queries), "queries_attempted": attempted, "queries_completed": completed,
            "candidate_count": len(candidates), "candidates": list(candidates.values()),
            "lead_count": len(leads), "unverified_leads": list(leads.values()),
            "duplicates_removed": duplicates, "rejected_results": rejected,
            "official_candidates_omitted": omitted, "tavily_credits_used": 0, "errors": errors}


def main(args=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-queries", type=int, default=MAX_QUERIES)
    opts = parser.parse_args(args)
    if not 1 <= opts.max_queries <= MAX_QUERIES:
        parser.error("max-queries must be between 1 and 12")
    try:
        client = JoobleSearch(os.environ.get(KEY_ENV, ""))
        report = collect(client, query_plan()[:opts.max_queries])
        opts.output.write_text(json.dumps(report, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
        return {"success": 0, "partial": 2, "failed": 1}[report["status"]]
    except (ValueError, OSError):
        print("Jooble discovery could not start or save its report; check key and output.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
