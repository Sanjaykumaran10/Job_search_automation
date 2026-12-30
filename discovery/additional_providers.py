"""Read-only Adzuna India, Remote OK and Remotive lead pilot; no vacancy verification."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import html
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

SOURCES = ("adzuna", "remoteok", "remotive")
ATTRIBUTION = {"adzuna": "Adzuna", "remoteok": "Remote OK", "remotive": "Remotive"}
HOSTS = {"adzuna": {"adzuna.in", "www.adzuna.in"},
         "remoteok": {"remoteok.com", "www.remoteok.com"},
         "remotive": {"remotive.com", "www.remotive.com"}}
ADZUNA_ENDPOINT = "https://api.adzuna.com/v1/api/jobs/in/search/1"
REMOTEOK_ENDPOINT = "https://remoteok.com/api?tag=dev"
REMOTIVE_ENDPOINT = "https://remotive.com/api/remote-jobs?category=software-dev&limit=100"
ROLES = ("software engineer", "software developer", "backend developer", "java developer", "pl/sql developer", "oracle developer")
CITIES = ("Bengaluru", "Chennai", "Coimbatore")
MAX_BODY = 8 * 1024 * 1024
MAX_ROWS = 500
MAX_ADZUNA_QUERIES = 3
MAX_LEADS = 100
KEYS = ("ADZUNA_APP_ID", "ADZUNA_APP_KEY")
TARGET = re.compile(r"\b(?:software|back[ -]?end|java|python|oracle|pl\s*/?\s*sql|sql|full[ -]?stack|application)\b.*\b(?:engineer|developer|programmer)\b|\bsde\b", re.I)
SENIOR = re.compile(r"\b(?:senior|sr\.?|staff|principal|lead|manager|architect|director|head|intern(?:ship)?|fresher)\b|\b(?:engineer|developer|sde)\s*(?:iii|iv|3|4)\b", re.I)
CITY = re.compile(r"\b(?:bengaluru|bangalore|chennai|coimbatore)\b", re.I)
INDIA = re.compile(r"\bIndia\b", re.I)
WORLDWIDE = {"worldwide", "global", "anywhere", "anywhere in the world", "world wide", "remote worldwide", "worldwide remote", "remote anywhere"}
RESTRICTION = re.compile(r"\b(?:except|excluding|not|outside|only|must|restricted)\b", re.I)

class PilotError(Exception):
    pass

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def get_json(url, opener=None):
    """One bounded GET; no redirects, retries, URL logging or response-body logging."""
    opener = opener or build_opener(NoRedirect())
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "PersonalJobSearchPilot/1.0"})
    try:
        with opener.open(request, timeout=20) as response:
            data = response.read(MAX_BODY + 1)
        if len(data) > MAX_BODY:
            raise PilotError("response exceeds byte limit")
        return json.loads(data)
    except HTTPError as exc:
        raise PilotError(f"HTTP {exc.code}") from None
    except (URLError, OSError, ValueError, UnicodeError):
        raise PilotError("network or invalid JSON response") from None


def clean(value, limit=250):
    if not isinstance(value, str):
        return ""
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", value[:limit * 4])).split())[:limit]


def portal_url(source, value):
    if not isinstance(value, str) or len(value) > 4096 or any(c.isspace() or ord(c) < 32 for c in value):
        return None
    try:
        url = urlsplit(value)
        # Only upgrade documented provider URLs; never dereference a lead.
        if url.scheme not in ({"http", "https"} if source == "adzuna" else {"https"}):
            return None
        if url.hostname not in HOSTS[source] or url.username is not None or url.password is not None or url.port not in (None, 443):
            return None
        if not url.path.strip("/"):
            return None
        if re.search(r"(?:^|&)(?:app_key|api_key|token|password)=", url.query, re.I):
            return None
        return urlunsplit(("https", url.netloc, url.path, url.query, ""))
    except ValueError:
        return None


def source_rows(source, payload):
    if source == "adzuna":
        rows = payload.get("results") if isinstance(payload, dict) else None
    elif source == "remotive":
        rows = payload.get("jobs") if isinstance(payload, dict) else None
    else:
        rows = payload if isinstance(payload, list) else None
    if not isinstance(rows, list):
        raise PilotError("unexpected response shape")
    # Remote OK's first item is a legal metadata record, not a job.
    return [r for r in rows if not (source == "remoteok" and isinstance(r, dict) and "legal" in r and "id" not in r)]


def nested(row, key, member):
    value = row.get(key)
    return value.get(member) if isinstance(value, dict) else None


def normalize(source, row):
    if not isinstance(row, dict):
        return None, "malformed"
    raw_id = row.get("id")
    if type(raw_id) not in (str, int) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(raw_id)):
        return None, "malformed"
    title = clean(row.get("position" if source == "remoteok" else "title"))
    if not title:
        return None, "malformed"
    if not TARGET.search(title) or SENIOR.search(title):
        return None, "role_filtered"
    if source == "adzuna":
        company = clean(nested(row, "company", "display_name"))
        location = clean(nested(row, "location", "display_name"))
        link = portal_url(source, row.get("redirect_url"))
        posted = clean(row.get("created"), 80)
        location_hint = "target_city_reported" if CITY.search(location) else "location_needs_review"
        if location and not CITY.search(location):
            return None, "location_filtered"
    elif source == "remoteok":
        company = clean(row.get("company"))
        location = clean(row.get("location"))
        link = portal_url(source, row.get("url"))
        posted = clean(row.get("date"), 80)
        location_hint = remote_location(location)
    else:
        company = clean(row.get("company_name"))
        location = clean(row.get("candidate_required_location"))
        link = portal_url(source, row.get("url"))
        posted = clean(row.get("publication_date"), 80)
        location_hint = remote_location(location)
    if not link or not company:
        return None, "malformed"
    if location_hint == "location_filtered":
        return None, location_hint
    return {"source": source, "attribution": ATTRIBUTION[source], "id": str(raw_id),
            "title": title, "company": company, "location": location,
            "location_hint": location_hint, "portal_url": link, "posted_hint": posted,
            "status": "unverified", "experience_hint": "not assessed"}, None


def remote_location(location):
    value = location.casefold().strip(" .")
    if re.search(r"\b(?:except|excluding|outside|not(?: in)?)\s+india\b", value):
        return "location_filtered"
    if value in WORLDWIDE or (INDIA.search(location) and not RESTRICTION.search(location)):
        return "india_or_worldwide_reported"
    if not value or value in {"remote", "asia", "apac", "asia pacific", "flexible"} or INDIA.search(location):
        return "location_needs_review"
    return "location_filtered"


def fingerprint(company, title):
    def key(x):
        return re.sub(r"[^a-z0-9]+", " ", clean(x).casefold()).strip()
    return (key(company), key(title))


def collect_source(source, urls, fetch):
    leads, seen_ids, seen_urls, counts, errors = [], set(), set(), Counter(), []
    completed = attempted = 0
    for url in urls:
        attempted += 1
        try:
            rows = source_rows(source, fetch(url))
        except PilotError as exc:
            errors.append(str(exc))
            break  # no retry, including quota and transient errors
        completed += 1
        if len(rows) > MAX_ROWS:
            counts["rows_omitted"] += len(rows) - MAX_ROWS
        for row in rows[:MAX_ROWS]:
            counts["rows_examined"] += 1
            lead, reason = normalize(source, row)
            if reason:
                counts[reason] += 1
                continue
            parsed = urlsplit(lead["portal_url"])
            url_key = (parsed.hostname, parsed.path.rstrip("/"))
            if lead["id"] in seen_ids or url_key in seen_urls:
                counts["duplicates_removed"] += 1
                continue
            seen_ids.add(lead["id"])
            seen_urls.add(url_key)
            if len(leads) >= MAX_LEADS:
                counts["leads_omitted"] += 1
                continue
            leads.append(lead)
    incomplete = bool(errors or counts["rows_omitted"] or counts["leads_omitted"])
    return {"status": ("failed" if not completed and errors else "partial" if incomplete else "success"),
            "requests_planned": len(urls), "requests_attempted": attempted, "requests_completed": completed,
            "counts": dict(counts), "lead_count": len(leads), "leads": leads, "errors": errors}


def adzuna_urls(app_id, app_key, role, cities):
    if not all(isinstance(k, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", k) for k in (app_id, app_key)):
        raise PilotError("Adzuna credentials missing or invalid")
    return [ADZUNA_ENDPOINT + "?" + urlencode({"app_id": app_id, "app_key": app_key,
            "results_per_page": 20, "what": role, "where": city, "sort_by": "date", "content-type": "application/json"})
            for city in cities[:MAX_ADZUNA_QUERIES]]


def compare(reports, baseline=None):
    # A company/title collision is only a possible overlap; never discard it.
    groups = {}
    baseline_keys = set()
    if baseline is not None:
        if not isinstance(baseline, dict) or not isinstance(baseline.get("shortlist"), list):
            raise PilotError("baseline must be an existing summary with a shortlist list")
        for row in baseline["shortlist"]:
            if isinstance(row, dict):
                key = fingerprint(row.get("company"), row.get("title"))
                if all(key):
                    baseline_keys.add(key)
    for report in reports.values():
        for lead in report.get("leads", []):
            key = fingerprint(lead["company"], lead["title"])
            groups.setdefault(key, []).append(lead)
    overlaps = 0
    for key, leads in groups.items():
        providers = {lead["source"] for lead in leads}
        if len(providers) > 1:
            overlaps += 1
        for lead in leads:
            lead["possible_cross_source_overlap"] = len(providers) > 1
            lead["baseline_hint"] = ("not_compared" if baseline is None else "possible_overlap" if key in baseline_keys else "no_company_title_match")
    return overlaps


def run(sources, *, credentials=None, role="software engineer", cities=("Bengaluru",), baseline=None, fetch=get_json):
    sources = tuple(dict.fromkeys(sources))
    if not sources or any(source not in SOURCES for source in sources):
        raise PilotError("unknown or missing source")
    if role not in ROLES or not cities or any(city not in CITIES for city in cities):
        raise PilotError("unsupported pilot role or city")
    if baseline is not None:
        compare({}, baseline)
    reports = {}
    credentials = credentials or {}
    for source in sources:
        if source == "adzuna":
            app_id, app_key = (credentials.get(k, "") for k in KEYS)
            if not app_id or not app_key:
                reports[source] = {"status": "skipped", "reason": "Adzuna requires both private credentials", "requests_planned": 0, "requests_attempted": 0, "requests_completed": 0, "lead_count": 0, "leads": []}
                continue
            try:
                urls = adzuna_urls(app_id, app_key, role, cities)
            except PilotError:
                reports[source] = {"status": "failed", "reason": "Adzuna credentials invalid", "requests_planned": 0, "requests_attempted": 0, "requests_completed": 0, "lead_count": 0, "leads": []}
                continue
        else:
            urls = [REMOTEOK_ENDPOINT if source == "remoteok" else REMOTIVE_ENDPOINT]
        reports[source] = collect_source(source, urls, fetch)
    overlaps = compare(reports, baseline)
    for report in reports.values():
        leads = report["leads"]
        report["location_reported_count"] = sum(lead["location_hint"] != "location_needs_review" for lead in leads)
        report["location_review_count"] = len(leads) - report["location_reported_count"]
        report["baseline_no_company_title_match_count"] = (None if baseline is None else sum(lead["baseline_hint"] == "no_company_title_match" for lead in leads))
    # No source is independently verified; don't call these unique vacancies.
    statuses = {r["status"] for r in reports.values()}
    status = "success" if statuses == {"success"} else "partial" if statuses & {"success", "partial"} else "failed"
    return {"schema_version": 1, "mode": "lead_pilot", "status": status,
            "observed_at": datetime.now(timezone.utc).isoformat(), "tavily_credits_used": 0,
            "baseline_compared": baseline is not None, "possible_cross_source_overlap_groups": overlaps,
            "sources": reports}


def main(args=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=(*SOURCES, "all", "remote"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--role", choices=ROLES, default=ROLES[0])
    parser.add_argument("--city", choices=CITIES, action="append")
    parser.add_argument("--baseline", type=Path, help="Optional existing private runner summary JSON; compare hints only")
    opts = parser.parse_args(args)
    cities = tuple(dict.fromkeys(opts.city or [CITIES[0]]))
    sources = SOURCES if opts.source == "all" else ("remoteok", "remotive") if opts.source == "remote" else (opts.source,)
    try:
        baseline = json.loads(opts.baseline.read_text(encoding="utf-8-sig")) if opts.baseline else None
        # Validate before any real requests.
        if opts.baseline:
            compare({}, baseline)
        report = run(sources, credentials={k: os.environ.get(k, "") for k in KEYS}, role=opts.role, cities=cities, baseline=baseline)
        opts.output.parent.mkdir(parents=True, exist_ok=True)
        opts.output.write_text(json.dumps(report, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
        # Never print raw portal data or credential-bearing URLs.
        for source, stats in report["sources"].items():
            print(f"{source}: {stats['status']}, {stats['requests_attempted']} requests, {stats['lead_count']} unverified leads")
        return {"success": 0, "partial": 2, "failed": 1}[report["status"]]
    except (OSError, ValueError, PilotError):
        print("Pilot could not start or save its report; check baseline and output.", file=sys.stderr)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
