"""Run discovery, ATS verification and optional PostgreSQL import once."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys

from discovery.engine import Profile, generate_queries, select_queries
from discovery.direct_careers import SITES, BY_HOST
from discovery import jooble
from urllib.parse import urlsplit
from discovery.company_monitor import (DEFAULT_REGISTRY, MAX_DAILY_BOARDS, DEFAULT_DAILY_BOARD_REQUESTS,
                                       choose_boards, load_registry)
from discovery.providers import PROVIDERS, TAVILY_COUNTRIES
from persistence.importer import (read_report, database_options, database_args, validate_database,
                                  read_lifecycle, job_identity)
from verification.ats import MAX_REQUESTS, MAX_CANDIDATES
from verification.matching import MatchProfile
from notifications import telegram

SECRET_NAMES = {adapter.KEY_ENV for adapter in PROVIDERS.values()} | {jooble.KEY_ENV}
DEFAULT_ROOT = Path("reports/automation")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, value: dict) -> None:
    """Atomically replace a local JSON checkpoint."""
    temp = path.with_name(path.name + "." + secrets.token_hex(6) + ".tmp")
    try:
        temp.write_text(json.dumps(value, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def read_json(path: Path) -> dict:
    result = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(result, dict):
        raise ValueError("expected a JSON report object")
    return result


def fingerprint(profile: Profile) -> str:
    data = asdict(profile)
    if not data["balanced_web"]:
        del data["balanced_web"]  # preserve existing checkpoint fingerprint
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def include_remote(profile: Profile, match_profile: MatchProfile) -> Profile:
    """Add an explicit remote query location without replacing local locations."""
    if profile.country != match_profile.country or not match_profile.allow_remote_in_country:
        raise ValueError("Remote discovery requires matching search/verification countries and remote-enabled verification")
    country = TAVILY_COUNTRIES[profile.country].title() if profile.country in TAVILY_COUNTRIES else profile.country
    label = f"Remote {country} or worldwide"
    if any(location.casefold() == label.casefold() for location in profile.locations):
        return profile
    if len(profile.locations) >= 20:
        raise ValueError("Remote discovery needs room for one additional search location")
    # Opting in deliberately expands the configured cap; --max-queries still
    # bounds the actual run. The effective profile has its own rotation hash.
    return replace(profile, locations=(*profile.locations, label),
                   max_queries=min(100, 2 * profile.max_queries))



def expand_direct_profile(profile: Profile, match_profile: MatchProfile):
    """Opt-in target expansion for the personal India job-search workflow."""
    if profile.country != "IN" or match_profile.country != "IN":
        raise ValueError("The direct-career pilot targets the configured India profile")
    def unique(values):
        return tuple(dict.fromkeys(values))
    roles = unique((*profile.roles, "Software Developer", "Backend Developer", "Java Developer",
                    "PL/SQL Developer", "Oracle Developer"))
    locations = unique((*profile.locations, "Bengaluru India", "Chennai India", "Coimbatore India"))
    if len(roles) > 20 or len(locations) > 20:
        raise ValueError("Expanded discovery profile exceeds role or location cap")
    scopes = unique((*profile.scopes, "web"))
    if len(scopes) == 1:
        raise ValueError("Direct careers requires at least one ATS scope")
    profile = replace(profile, roles=roles, locations=locations, scopes=scopes, balanced_web=True)
    match_profile = replace(match_profile, locations=unique((*match_profile.locations,
                            "Bengaluru", "Bangalore", "Chennai", "Coimbatore")))
    return profile, match_profile


def site_leads(report):
    """Keep unknown public career URLs as unverified research leads only."""
    leads = []
    seen = set()
    for c in report.get("candidates", []):
        if not isinstance(c, dict) or c.get("provider") != "web":
            continue
        url = c.get("source_url")
        if not isinstance(url, str):
            continue
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme != "https" or not parsed.hostname or parsed.hostname in BY_HOST or url in seen:
            continue
        seen.add(url)
        leads.append({"url": url, "title_hint": c.get("title_hint"), "matched_queries": c.get("matched_queries"),
                      "status": "unverified", "next_step": "Review official employer ownership and public listing before registering"})
    return leads


def direct_report(path, code):
    report = read_json(path)
    candidates, sites = report.get("candidates"), report.get("sites")
    if (report.get("schema_version") != 1 or report.get("mode") != "live"
            or report.get("source") != "direct_careers"
            or report.get("status") != {0: "success", 1: "failed", 2: "partial"}.get(code)
            or report.get("sites_planned") != len(SITES)
            or not isinstance(sites, list) or len(sites) != len(SITES)
            or not all(isinstance(site, dict) and site.get("status") in {"success", "error"} for site in sites)
            or report.get("sites_completed") != sum(s.get("status") == "success" for s in sites)
            or not isinstance(candidates, list) or report.get("candidate_count") != len(candidates)
            or report.get("tavily_credits_used") != 0
            or not all(isinstance(c, dict) and c.get("provider") == "direct" for c in candidates)
            or (code == 0 and report["sites_completed"] != len(SITES))
            or (code == 1 and (candidates or report["sites_completed"]))):
        raise ValueError("Direct careers child returned inconsistent report")
    return report

def offset_for(root: Path, profile: Profile) -> int:
    path = root / "rotation.json"
    if not path.exists():
        return 0
    data = read_json(path)
    if (data.get("schema_version") != 1 or not isinstance(data.get("profile_hash"), str)
            or type(data.get("next_query_offset")) is not int or data["next_query_offset"] < 0):
        raise ValueError("invalid local rotation state; inspect rotation.json")
    if data["profile_hash"] != fingerprint(profile):
        return 0
    return data["next_query_offset"] % len(generate_queries(profile))


def acquire_lock(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    lock = root / "run.lock"
    try:
        with lock.open("x", encoding="utf-8") as handle:
            handle.write(json.dumps({"pid": os.getpid(), "started_at": now()}) + "\n")
    except FileExistsError:
        raise ValueError("another run or stale run.lock exists; inspect it before removing it") from None
    return lock


def run_module(module: str, args: list[str], *, search_key: str | None = None) -> int:
    # Keep only the selected search key in the discovery child. Verification
    # and import never receive a search-provider key. Only import needs local
    # PostgreSQL authentication context.
    env = {k: v for k, v in os.environ.items()
           if (k.upper() not in SECRET_NAMES or k.upper() == search_key)
           and k.upper() not in {telegram.TOKEN_ENV, telegram.CHAT_ENV}}
    if module != "persistence.importer":
        env = {k: v for k, v in env.items() if not k.upper().startswith("PG")}
    # Use the current interpreter, no shell, and the original console streams;
    # interactive psql can prompt directly for the database password.
    return subprocess.run([sys.executable, "-m", module, *args],
                          env=env, check=False).returncode


def discovery_report(path: Path, *, provider: str, planned: int, offset: int, total: int, code: int) -> dict:
    report = read_json(path)
    statuses = {0: "success", 1: "failed", 2: "partial"}
    attempted, completed = report.get("queries_attempted"), report.get("queries_completed")
    if (report.get("schema_version") != 1 or report.get("mode") != "live"
            or report.get("search_provider") != provider or report.get("status") != statuses.get(code)
            or report.get("queries_planned") != planned
            or type(attempted) is not int or type(completed) is not int
            or not 0 <= completed <= attempted <= planned
            or not isinstance(report.get("candidates"), list)
            or report.get("candidate_count") != len(report["candidates"])
            or report.get("next_query_offset") != (offset + attempted) % total):
        raise ValueError("discovery child returned an inconsistent report")
    if code == 0 and (attempted != planned or completed != planned):
        raise ValueError("successful discovery did not complete the planned work")
    return report


def company_report(path: Path, planned: dict, code: int) -> dict:
    report = read_json(path)
    statuses = {0: "success", 1: "failed", 2: "partial"}
    completed, attempted = report.get("boards_completed"), report.get("board_requests_attempted")
    eligible, count = report.get("eligible_candidates"), report.get("candidate_count")
    boards = report.get("boards")
    if (report.get("schema_version") != 1 or report.get("mode") != "live"
            or report.get("source") != "company_registry" or report.get("status") != statuses.get(code)
            or report.get("registry_companies") != planned["registry_companies"]
            or report.get("boards_planned") != planned["boards_planned"]
            or report.get("eligible_boards") != planned["eligible_boards"]
            or report.get("connector_pending") != planned["connector_pending"]
            or report.get("board_offset") != 0 or report.get("planned_next_board_offset") != 0
            or report.get("board_request_limit") != planned["board_request_limit"]
            or report.get("candidate_limit") != planned["candidate_limit"]
            or report.get("tavily_credits_used") != 0
            or type(completed) is not int or not 0 <= completed <= planned["boards_planned"]
            or type(attempted) is not int or not 0 <= attempted <= planned["board_request_limit"]
            or type(eligible) is not int or type(count) is not int
            or not 0 <= count <= min(eligible, planned["candidate_limit"])
            or not isinstance(report.get("candidates"), list) or len(report["candidates"]) != count
            or not isinstance(boards, list) or len(boards) != planned["boards_planned"]
            or not all(isinstance(b, dict) for b in boards)
            or [(b.get("provider"), b.get("board")) for b in boards] !=
               [(b["provider"], b["board"]) for b in planned["boards"]]
            or any(b.get("status") not in {"success", "partial", "failed"} for b in boards)
            or sum(b.get("status") == "success" for b in boards) != completed
            or (code == 0 and completed != planned["boards_planned"])
            or (code == 2 and completed == planned["boards_planned"])
            or (code == 1 and (count != 0 or completed != 0))):
        raise ValueError("company monitor returned an inconsistent report")
    return report


def plan(opts, profile: Profile, root: Path, offset: int, match_profile=None, registry=None) -> dict:
    effective = replace(profile, max_queries=min(profile.max_queries, opts.max_queries)) if opts.max_queries else profile
    queries, next_offset = select_queries(effective, offset)
    adapter = PROVIDERS[profile.search_provider]
    result = {
        "search_provider": profile.search_provider,
        "query_offset": offset,
        "query_plan_size": len(generate_queries(profile)),
        "queries_planned": len(queries),
        "planned_next_query_offset": next_offset,
        "queries": [{"role": q.role, "location": q.location, "scope": q.scope,
                     "provider_parameters": adapter.parameters(effective, q)} for q in queries],
        "max_ats_requests": opts.max_requests,
        "database_import": not opts.no_import,
        "non_interactive": opts.non_interactive,
        "telegram_notification": opts.telegram,
        "database": opts.database if not opts.no_import else None,
        "database_target": ("local" if opts.host in ("localhost", "127.0.0.1", "::1") else "neon") if not opts.no_import else None,
        "reports_directory": str(root),
    }
    if opts.direct_careers:
        result["direct_careers"] = {"sites": [site.careers_url for site in SITES],
                                    "additional_tavily_credits": 0,
                                    "unknown_sites": "unverified leads only"}
    if opts.jooble:
        if profile.country != "IN":
            raise ValueError("Jooble discovery requires the India search profile")
        result["jooble"] = {"queries_planned": opts.jooble_max_queries,
                            "queries": [jooble.parameters(q) for q in jooble.query_plan()[:opts.jooble_max_queries]],
                            "tavily_credits_used": 0, "portal_links": "unverified review queue only"}
    if registry is not None:
        selected, _, eligible = choose_boards(registry, 0, MAX_DAILY_BOARDS, match_profile)
        if len(selected) != eligible:
            raise ValueError(f"Daily company monitoring supports at most {MAX_DAILY_BOARDS} eligible boards; split the registry before running")
        result["company_monitor"] = {
            "registry_companies": len(registry), "eligible_boards": eligible,
            "connector_pending": sum(c.status == "connector_pending" for c in registry),
            "boards_planned": len(selected), "boards": [asdict(c) for c in selected],
            "board_request_limit": opts.company_max_requests, "candidate_limit": opts.company_max_candidates,
            "tavily_credits_used": 0,
        }
    return result


def execute(opts, profile: Profile, match_profile: MatchProfile, root: Path, offset: int, planned: dict, registry=None) -> int:
    lock = acquire_lock(root)
    run_dir = None
    result = None
    code = 1
    try:
        # Check offset again AFTER acquiring lock: another completed run might
        # have updated it since the preflight.
        offset = offset_for(root, profile)
        planned = plan(opts, profile, root, offset, match_profile, registry)
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "Z-" + secrets.token_hex(4)
        run_dir = root / run_id
        run_dir.mkdir()
        dpath = run_dir / "discovery.json"
        vpath = run_dir / "verification.json"
        summary_path = run_dir / "run-summary.json"
        # Private snapshots make each run reproducible even if a local profile
        # is edited while the subprocesses execute.
        discovery_config = run_dir / "discovery-profile.json"
        verification_config = run_dir / "verification-profile.json"
        write_json(discovery_config, asdict(profile))
        write_json(verification_config, asdict(match_profile))
        result = {
            "schema_version": 1, "run_id": run_id, "started_at": now(),
            "status": "running", "search_provider": profile.search_provider,
            "query_offset": offset, "queries_planned": planned["queries_planned"],
            "max_ats_requests": opts.max_requests,
            "stages": {"discovery": "pending", "verification": "pending", "import": "pending"},
            "reports": {"discovery": str(dpath), "verification": str(vpath)},
        }
        inputs = []
        input_count = 0
        company_incomplete = False
        direct_incomplete = False
        jooble_incomplete = False
        if registry is not None:
            cpath = run_dir / "company-discovery.json"
            registry_config = run_dir / "company-registry.json"
            write_json(registry_config, {"schema_version": 1, "companies": [asdict(c) for c in registry]})
            result["reports"]["company_discovery"] = str(cpath)
            result["stages"]["company_discovery"] = "running"
        write_json(summary_path, result)
        if registry is not None:
            cp = planned["company_monitor"]
            ccode = run_module("discovery.company_monitor", [
                "--registry", str(registry_config), "--profile", str(verification_config),
                "--max-boards", str(cp["boards_planned"]), "--max-requests", str(cp["board_request_limit"]),
                "--max-candidates", str(cp["candidate_limit"]), "--max-pages", "3", "--output", str(cpath)])
            if ccode == 1 and not cpath.exists():
                result["stages"]["company_discovery"] = "failed"
                result["company_discovery"] = {"boards_planned": cp["boards_planned"], "boards_completed": 0,
                                               "connector_pending": cp["connector_pending"], "candidate_count": 0}
                company_incomplete = True
            else:
                creport = company_report(cpath, cp, ccode)
                result["stages"]["company_discovery"] = creport["status"]
                result["company_discovery"] = {k: creport[k] for k in (
                    "registry_companies", "eligible_boards", "connector_pending", "boards_planned", "boards_completed",
                    "board_requests_attempted", "board_request_limit", "eligible_candidates", "candidate_count",
                    "candidate_limit", "tavily_credits_used")}
                company_incomplete = ccode != 0 or creport["eligible_candidates"] > creport["candidate_count"]
                if creport["eligible_candidates"] > creport["candidate_count"]:
                    result["company_discovery"]["candidate_limit_reached"] = True
                    result["stages"]["company_discovery"] = "partial"
                if ccode in (0, 2):
                    inputs.append(str(cpath))
                    input_count += creport["candidate_count"]
        if opts.direct_careers:
            direct_path = run_dir / "direct-discovery.json"
            result["stages"]["direct_discovery"] = "running"
            result["reports"]["direct_discovery"] = str(direct_path)
            write_json(summary_path, result)
            direct_code = run_module("discovery.direct_careers", ["--output", str(direct_path)])
            if direct_code == 1 and not direct_path.exists():
                direct_incomplete = True
                result["stages"]["direct_discovery"] = "failed"
                result["direct_discovery"] = {"sites_planned": len(SITES), "sites_completed": 0, "candidate_count": 0}
            else:
                direct = direct_report(direct_path, direct_code)
                result["stages"]["direct_discovery"] = direct["status"]
                result["direct_discovery"] = {k: direct[k] for k in (
                    "sites_planned", "sites_completed", "candidate_count", "tavily_credits_used")}
                direct_incomplete = direct_code != 0
                if direct_code in (0, 2):
                    inputs.append(str(direct_path))
                    input_count += direct["candidate_count"]
        result["stages"]["discovery"] = "running"
        write_json(summary_path, result)
        discovery_args = ["--profile", str(discovery_config), "--query-offset", str(offset),
                          "--max-queries", str(planned["queries_planned"]), "--output", str(dpath)]
        dcode = run_module("discovery.engine", discovery_args, search_key=PROVIDERS[profile.search_provider].KEY_ENV)
        if dcode == 1 and registry is None and not opts.direct_careers:
            raise ValueError("discovery failed; no ATS or database stage was run")
        if dcode == 1 and not dpath.exists():
            result["stages"]["discovery"] = "failed"
            result["discovery"] = {"candidate_count": 0}
        else:
            report = discovery_report(dpath, provider=profile.search_provider, planned=planned["queries_planned"],
                                      offset=offset, total=planned["query_plan_size"], code=dcode)
            result["stages"]["discovery"] = report["status"]
            result["discovery"] = {k: report.get(k) for k in (
                "queries_attempted", "queries_completed", "candidate_count", "duplicates_removed",
                "estimated_search_credits", "provider_reported_credits")}
            if opts.direct_careers:
                leads_path = run_dir / "career-site-leads.json"
                leads = site_leads(report)
                write_json(leads_path, {"schema_version": 1, "status": "unverified", "leads": leads})
                result["reports"]["career_site_leads"] = str(leads_path)
                result["career_site_lead_count"] = len(leads)
            if dcode in (0, 2):
                if opts.direct_careers:
                    # Unsupported general-web leads belong in the manual queue,
                    # not in the official vacancy verification coverage metric.
                    eligible = [c for c in report["candidates"] if c.get("provider") != "web"]
                    eligible_path = run_dir / "verification-discovery.json"
                    write_json(eligible_path, {**report, "candidates": eligible, "candidate_count": len(eligible)})
                    result["reports"]["verification_discovery"] = str(eligible_path)
                    inputs.append(str(eligible_path))
                    input_count += len(eligible)
                else:
                    inputs.append(str(dpath))
                    input_count += report["candidate_count"]
        if opts.jooble:
            jp = run_dir / "jooble-discovery.json"
            planned_count = planned["jooble"]["queries_planned"]
            if not os.environ.get(jooble.KEY_ENV, "").strip():
                result["stages"]["jooble"] = "skipped"
                result["jooble"] = {"status": "skipped", "reason": "JOOBLE_API_KEY not configured",
                                    "queries_attempted": 0, "queries_planned": planned_count,
                                    "candidate_count": 0, "lead_count": 0}
            else:
                result["stages"]["jooble"] = "running"
                write_json(summary_path, result)
                jcode = run_module("discovery.jooble", ["--max-queries", str(planned_count), "--output", str(jp)],
                                   search_key=jooble.KEY_ENV)
                try:
                    jr = read_json(jp)
                    if (jr.get("schema_version") != 1 or jr.get("mode") != "live"
                            or jr.get("source") != "jooble"
                            or jr.get("status") != {0: "success", 1: "failed", 2: "partial"}.get(jcode)
                            or jr.get("queries_planned") != planned_count
                            or type(jr.get("queries_attempted")) is not int
                            or type(jr.get("queries_completed")) is not int
                            or not 0 <= jr["queries_completed"] <= jr["queries_attempted"] <= planned_count
                            or (jcode == 0 and jr["queries_completed"] != planned_count)
                            or not isinstance(jr.get("candidates"), list)
                            or jr.get("candidate_count") != len(jr["candidates"])
                            or len(jr["candidates"]) > jooble.MAX_OFFICIAL_CANDIDATES
                            or not all(isinstance(c, dict) and c.get("provider") in
                                       {"greenhouse", "lever", "lever_eu", "ashby", "smartrecruiters", "pinpoint", "workable", "direct"}
                                       for c in jr["candidates"])
                            or not isinstance(jr.get("unverified_leads"), list)
                            or jr.get("lead_count") != len(jr["unverified_leads"])
                            or jr["lead_count"] > planned_count * jooble.RESULTS_PER_QUERY
                            or jr.get("tavily_credits_used") != 0
                            or (jcode == 1 and (jr["candidates"] or jr["unverified_leads"]))):
                        raise ValueError("Inconsistent Jooble report")
                    result["reports"]["jooble_discovery"] = str(jp)
                    result["stages"]["jooble"] = jr["status"]
                    result["jooble"] = {k: jr[k] for k in
                        ("status", "queries_planned", "queries_attempted", "queries_completed",
                         "candidate_count", "lead_count", "duplicates_removed", "tavily_credits_used")}
                    jooble_incomplete = jcode != 0
                    if jcode in (0, 2) and jr["candidate_count"]:
                        # ATS and reviewed direct URLs are independently verified.
                        # Portal-only links never enter the vacancy import.
                        inputs.append(str(jp))
                        input_count += jr["candidate_count"]
                except (OSError, ValueError, KeyError, TypeError):
                    jooble_incomplete = True
                    result["stages"]["jooble"] = "failed"
                    result["jooble"] = {"status": "failed", "reason": "Jooble report missing or invalid",
                                        "queries_planned": planned_count, "candidate_count": 0, "lead_count": 0}
        if not inputs:
            raise ValueError("No usable discovery report; neither source completed usable work")
        if dcode == 0:
            # Advance only once a successful discovery report is on disk.
            # A later failure can be recovered from that saved report, without
            # spending the same search credits again.
            write_json(root / "rotation.json", {"schema_version": 1, "profile_hash": fingerprint(profile),
                                                  "next_query_offset": report["next_query_offset"]})
            result["next_query_offset"] = report["next_query_offset"]
        else:
            result["next_query_offset"] = offset
            result["notice"] = "Incomplete web discovery: original query offset retained."
        result["stages"]["verification"] = "running"
        write_json(summary_path, result)
        vcode = run_module("verification.engine", [*inputs, "--profile", str(verification_config),
                            "--max-requests", str(opts.max_requests), "--output", str(vpath)])
        if vcode not in (0, 2):
            raise ValueError("verification failed; no database stage was run")
        verified = read_json(vpath)
        if (verified.get("mode") != "verification" or verified.get("status") != ("success" if vcode == 0 else "partial")
                or verified.get("input_candidates") != input_count
                or type(verified.get("duplicates_removed")) is not int
                or type(verified.get("distinct_candidates")) is not int
                or verified["duplicates_removed"] < 0
                or verified["distinct_candidates"] + verified["duplicates_removed"] != input_count
                or type(verified.get("ats_requests_attempted")) is not int
                or not 0 <= verified["ats_requests_attempted"] <= opts.max_requests):
            raise ValueError("verification child returned an inconsistent report")
        # Validate the full file using the same rules as persistence, even
        # when --no-import is selected.
        payload = read_report(vpath)
        result["stages"]["verification"] = verified["status"]
        result["verification"] = {"ats_requests_attempted": verified["ats_requests_attempted"],
                                  "duplicates_removed": verified.get("duplicates_removed", 0),
                                  **payload["counts"]}
        company_names = {(c.provider, c.board.casefold()): c.company
                         for c in (registry or []) if c.status == "configured"}
        result["shortlist"] = [
            {"provider": r["provider"], "board": r["board"], "external_job_id": r["external_job_id"],
             "company": (r["posting"].get("company_name") or
                         company_names.get((r["provider"], r["board"].casefold()), r["board"])),
             "title": r["posting"]["title"], "locations": r["posting"]["locations"],
             "decision": r["decision"], "review_category": r.get("review_category"), "tag": "unknown",
             "minimum_experience_years": r["details"].get("minimum_experience_years"),
             "matched_skills": r["details"].get("matched_skills", []),
             "source_url": r["source_url"], "reasons": r["details"]["reasons"]}
            for r in payload["jobs"] if r["decision"] in ("recommended", "review")
        ]
        result["lifecycle"] = {"status": "not_checked", "notice": "No historical comparison completed."}
        history_incomplete = False
        if opts.no_import:
            result["stages"]["import"] = "skipped"
        else:
            result["stages"]["import"] = "running"
            write_json(summary_path, result)
            lifecycle_path = run_dir / "job-lifecycle.json"
            import_args = [str(vpath), *database_args(opts), "--lifecycle-output", str(lifecycle_path)]
            icode = run_module("persistence.importer", import_args)
            if icode not in (0, 2):
                raise ValueError("database import failed; saved verification can be imported separately")
            result["stages"]["import"] = "completed"
            try:
                if icode == 2:
                    raise ValueError("Lifecycle export failed after import")
                history = read_lifecycle(lifecycle_path, payload)
                tags = {job_identity(j): j["tag"] for j in history["jobs"]}
                for entry in result["shortlist"]:
                    entry["tag"] = tags[job_identity(entry)]
                counts = Counter(j["tag"] for j in result["shortlist"])
                result["lifecycle"] = {"status": "complete",
                    "shortlist_counts": {tag: counts[tag] for tag in ("new", "updated", "existing")},
                    "newly_closed": sum(j["tag"] == "closed" for j in history["jobs"])}
                result["reports"]["lifecycle"] = str(lifecycle_path)
            except (OSError, ValueError, KeyError):
                # Import already committed. Keep the CSV/digest but do not
                # guess that unavailable historical comparisons mean new jobs.
                history_incomplete = True
                result["lifecycle"] = {"status": "unavailable", "notice": "History tags could not be verified."}
        code = 2 if dcode != 0 or vcode == 2 or company_incomplete or direct_incomplete or jooble_incomplete or history_incomplete else 0
        result["status"] = "partial" if code == 2 else "success"
    except KeyboardInterrupt:
        if result is not None:
            result["status"] = "interrupted"
            result["error"] = "Interrupted; inspect saved reports before retrying."
        code = 1
    except (ValueError, OSError) as exc:
        if result is None:
            raise
        result["status"] = "failed"
        result["error"] = str(exc)
        code = 1
    finally:
        try:
            if result is not None:
                for stage, status in result["stages"].items():
                    if status == "running":
                        result["stages"][stage] = "interrupted" if result["status"] == "interrupted" else "failed"
                    elif status == "pending":
                        result["stages"][stage] = "not_run"
                result["finished_at"] = now()
                result["summary_file"] = str(run_dir / "run-summary.json")
                # Persist the pipeline outcome before a side-effecting send.
                # No automatic resend on timeout or uncertain acknowledgement.
                result["pipeline_status"] = result["status"]
                csv_path = None
                if "shortlist" in result:
                    # Keep the complete audit shortlist in the JSON summary, but
                    # export only new/updated jobs after a successful history check.
                    # Zero-change runs get a header-only CSV.
                    try:
                        filename = "Job_Search_" + result["started_at"][:10] + ".csv"
                        target = run_dir / filename
                        target.write_bytes(telegram.format_csv(result))
                        csv_path = target
                        result["reports"]["shortlist_csv"] = str(target)
                        result["csv_export"] = {"status": "saved", "rows": len(telegram.daily_shortlist_entries(result))}
                    except (OSError, ValueError, telegram.TelegramError):
                        result["csv_export"] = {"status": "failed", "error": "CSV report could not be saved"}
                        if code == 0:
                            code = 2
                            result["status"] = "partial"
                result["notification"] = {"channel": "telegram", "status": "sending"} if opts.telegram else {"status": "disabled"}
                write_json(run_dir / "run-summary.json", result)
                if opts.telegram:
                    try:
                        message_id = telegram.send_digest(result)
                        result["notification"] = {"channel": "telegram", "status": "accepted", "message_id": message_id}
                    except telegram.TelegramError as exc:
                        result["notification"] = {"channel": "telegram", "status": exc.outcome, "error": str(exc)}
                        if code == 0:
                            code = 2
                            result["status"] = "partial"
                    except (ValueError, OSError):
                        result["notification"] = {"channel": "telegram", "status": "delivery_unknown", "error": "Notification did not complete"}
                        if code == 0:
                            code = 2
                            result["status"] = "partial"
                    if csv_path is not None:
                        notification = result["notification"]
                        if notification["status"] == "accepted":
                            # Persist the confirmed digest before the separately
                            # acknowledged document send; never resend on error.
                            notification["status"] = "sending"
                            notification["attachment"] = {"status": "sending", "filename": csv_path.name}
                            write_json(run_dir / "run-summary.json", result)
                            try:
                                document_id = telegram.send_csv(csv_path)
                                notification["attachment"].update(status="accepted", message_id=document_id)
                                notification["status"] = "accepted"
                            except telegram.TelegramError as exc:
                                notification["attachment"].update(status=exc.outcome, error=str(exc))
                                notification["status"] = "partial"
                            except (ValueError, OSError):
                                notification["attachment"].update(status="failed", error="CSV attachment could not be read or sent")
                                notification["status"] = "partial"
                            if notification["status"] == "partial" and code == 0:
                                code = 2
                                result["status"] = "partial"
                        else:
                            notification["attachment"] = {"status": "not_attempted", "filename": csv_path.name}
                    write_json(run_dir / "run-summary.json", result)
                print(json.dumps(result, ensure_ascii=True, indent=2), flush=True)
        finally:
            lock.unlink(missing_ok=True)
    return code


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--discovery-profile", type=Path, default=Path("discovery/profile.local.json"))
    parser.add_argument("--verification-profile", type=Path, default=Path("verification/profile.local.json"))
    parser.add_argument("--reports-dir", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--max-queries", type=int, help="reduce configured discovery budget")
    parser.add_argument("--include-remote", action="store_true",
                        help="add remote-in-country or worldwide discovery and allow up to twice the configured query cap")
    parser.add_argument("--max-requests", type=int, default=25)
    parser.add_argument("--jooble", action="store_true", help="optional India Jooble discovery; portal results are review leads only")
    parser.add_argument("--jooble-max-queries", type=int, default=jooble.MAX_QUERIES)
    parser.add_argument("--direct-careers", action="store_true", help="opt in to reviewed official careers pages and balanced open-web search")
    parser.add_argument("--company-monitor", action="store_true", help="also scan all configured company boards before web search")
    parser.add_argument("--company-registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--company-max-requests", type=int, default=DEFAULT_DAILY_BOARD_REQUESTS)
    parser.add_argument("--company-max-candidates", type=int, default=60)
    database_options(parser)
    parser.add_argument("--no-import", action="store_true", help="save verified reports without database writes")
    parser.add_argument("--telegram", action="store_true", help="send digest and verified shortlist CSV to the paired private Telegram chat")
    parser.add_argument("--dry-run", action="store_true", help="preview chosen queries and stages, no network or state writes")
    opts = parser.parse_args(args)
    try:
        if ((opts.max_queries is not None and not 1 <= opts.max_queries <= 100)
                or not 1 <= opts.jooble_max_queries <= jooble.MAX_QUERIES
                or not 1 <= opts.max_requests <= MAX_REQUESTS or not 1 <= opts.company_max_requests <= MAX_REQUESTS
                or not 1 <= opts.company_max_candidates <= MAX_CANDIDATES):
            raise ValueError("invalid query, ATS request or company candidate budget")
        remote = False if opts.no_import else validate_database(opts)
        profile = Profile.load(opts.discovery_profile)
        match_profile = MatchProfile.load(opts.verification_profile)
        if opts.include_remote:
            profile = include_remote(profile, match_profile)
        if opts.direct_careers:
            profile, match_profile = expand_direct_profile(profile, match_profile)
        root = opts.reports_dir.resolve()
        offset = offset_for(root, profile)
        registry = load_registry(opts.company_registry) if opts.company_monitor else None
        planned = plan(opts, profile, root, offset, match_profile, registry)
        if opts.dry_run:
            print(json.dumps({"status": "dry_run", **planned}, ensure_ascii=True, indent=2))
            return 0
        if opts.telegram:
            telegram.credentials()
        if not opts.no_import and shutil.which(opts.psql) is None:
            raise ValueError("psql not found; pass --psql with its full executable path")
        if not opts.no_import and opts.non_interactive:
            passfile = os.environ.get("PGPASSFILE")
            if not passfile or not Path(passfile).is_file():
                raise ValueError("--non-interactive requires an existing PGPASSFILE; no search was run")
        key = PROVIDERS[profile.search_provider].KEY_ENV
        if not os.environ.get(key, "").strip() and registry is None:
            raise ValueError(f"{key} is not set in this terminal; no search was run")
        if remote or (opts.direct_careers and not opts.no_import):
            validate_database(opts, live=True)
            check_args = ["--check-connection", *database_args(opts)]
            if opts.direct_careers:
                check_args.append("--require-direct")
            if run_module("persistence.importer", check_args) != 0:
                raise ValueError("Database connection, grants or provider migration check failed; no search was run")
        return execute(opts, profile, match_profile, root, offset, planned, registry)
    except (ValueError, OSError, telegram.TelegramError) as exc:
        print(f"Automation error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
