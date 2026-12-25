"""Bounded, read-only company board discovery; independent of Tavily."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

from discovery.engine import BOARD, UUID, TENANT, SearchQuery, parse_candidate
from verification.ats import ATSClient, FetchError, Posting, obj, strings, _new_posting, MAX_REQUESTS, MAX_CANDIDATES, PAGINATED_PROVIDERS
from verification.matching import MatchProfile, role_fit, location_fit

DEFAULT_REGISTRY = Path(__file__).with_name("company_registry.json")
MAX_DAILY_BOARDS = 100
DEFAULT_DAILY_BOARD_REQUESTS = 140
BOARD_HOSTS = {"greenhouse": "job-boards.greenhouse.io", "lever": "jobs.lever.co",
               "lever_eu": "jobs.eu.lever.co", "ashby": "jobs.ashbyhq.com",
               "smartrecruiters": "jobs.smartrecruiters.com", "workable": "apply.workable.com",
               "pinpoint": "pinpointhq.com"}
SOFTWARE_TITLE = re.compile(r"\b(?:software|back[ -]?end|full[ -]?stack|java|sde[12]?|application\s+(?:developer|engineer)|product\s+engineer|programmer|developer)\b", re.I)


@dataclass(frozen=True)
class Company:
    company: str
    status: str
    career_url: str
    provider: str | None = None
    board: str | None = None


def load_registry(path: Path) -> list[Company]:
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if (not isinstance(raw, dict) or raw.get("schema_version") != 1
            or not isinstance(raw.get("companies"), list) or not 1 <= len(raw["companies"]) <= 200):
        raise ValueError("Expected a schema_version 1 company registry (1–200 companies)")
    companies, names, boards = [], set(), set()
    for item in raw["companies"]:
        if not isinstance(item, dict):
            raise ValueError("Invalid company record")
        name, status, url = item.get("company"), item.get("status"), item.get("career_url")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 150 or name.casefold() in names:
            raise ValueError("Missing or duplicate company name")
        if not isinstance(url, str) or len(url) > 500:
            raise ValueError("Invalid career URL")
        try:
            u = urlsplit(url)
            if u.scheme != "https" or not u.hostname or u.username or u.password or u.port not in (None, 443):
                raise ValueError("Invalid HTTPS career URL")
        except ValueError:
            raise ValueError("Invalid HTTPS career URL") from None
        names.add(name.casefold())
        provider, board = item.get("provider"), item.get("board")
        if status == "configured":
            if (not isinstance(provider, str) or provider not in BOARD_HOSTS
                    or not isinstance(board, str) or len(board) > 150 or board in {".", ".."} or not re.fullmatch(BOARD, board)):
                raise ValueError("Configured company lacks a supported board identity")
            if provider in {"pinpoint", "workable"} and not re.fullmatch(TENANT, board):
                raise ValueError("Invalid hosted career-site tenant")
            if provider in {"pinpoint", "workable", "smartrecruiters"} and board != board.lower():
                raise ValueError("New provider board names must be canonical lowercase")
            expected = f"https://{board}.pinpointhq.com" if provider == "pinpoint" else f"https://{BOARD_HOSTS[provider]}/{board}"
            if url != expected or (provider, board.casefold()) in boards:
                raise ValueError("Company board URL mismatch or duplicate board identity")
            boards.add((provider, board.casefold()))
        elif status == "connector_pending":
            if provider is not None or board is not None:
                raise ValueError("Pending company must not claim an active board")
        else:
            raise ValueError("Unknown company status")
        companies.append(Company(name.strip(), status, url, provider, board))
    return companies


def choose_boards(registry, offset, count, profile):
    blocked = {board.casefold() for board in profile.excluded_boards}
    enabled = [c for c in registry if c.status == "configured" and c.board.casefold() not in blocked]
    if not enabled:
        raise ValueError("No eligible configured company boards")
    offset %= len(enabled)
    count = min(count, len(enabled))
    return [enabled[(offset + i) % len(enabled)] for i in range(count)], (offset + count) % len(enabled), len(enabled)


def entry_candidate(company, entry):
    """Create only exact board/ID candidates; listing metadata is a hint."""
    if not isinstance(entry, dict):
        return None
    provider, board = company.provider, company.board
    title, url, locations, countries = None, None, [], []
    query = SearchQuery("", "", "web", "Official company board: " + company.company)
    if provider in {"smartrecruiters", "pinpoint", "workable"}:
        parsed = _new_posting(provider, board, entry)
        if not parsed:
            return None
        source_url, hint = parsed
        candidate = parse_candidate({"url": source_url, "title": hint.title}, query)
        if not candidate or candidate.provider != provider or candidate.board != board:
            return None
        return candidate, hint
    if provider == "greenhouse":
        job = entry.get("id")
        if type(job) is not int or not 0 < job < 10**30:
            return None
        if "internal_job_id" in entry and entry["internal_job_id"] is None:
            return "unlisted"
        title = entry.get("title")
        url = f"https://{BOARD_HOSTS[provider]}/{board}/jobs/{job}"
        locations = strings(obj(entry.get("location")).get("name"))
    elif provider in {"lever", "lever_eu"}:
        job = entry.get("id")
        if not isinstance(job, str) or not re.fullmatch(UUID, job):
            return None
        title = entry.get("text")
        url = f"https://{BOARD_HOSTS[provider]}/{board}/{job.lower()}"
        categories = obj(entry.get("categories"))
        locations = strings(categories.get("location"), categories.get("allLocations"))
        countries = strings(entry.get("country"))
    else:
        if entry.get("isListed") is False:
            return "unlisted"
        title, url = entry.get("title"), entry.get("jobUrl")
        locations = strings(entry.get("location"))
        address = obj(obj(entry.get("address")).get("postalAddress")) or obj(entry.get("address"))
        locations = strings(locations, address.get("addressLocality"), address.get("addressRegion"))
        countries = strings(address.get("addressCountry"))
        if isinstance(entry.get("secondaryLocations"), list):
            for secondary in entry["secondaryLocations"]:
                secondary = obj(secondary)
                addr = obj(obj(secondary.get("address")).get("postalAddress")) or obj(secondary.get("address"))
                locations = strings(locations, secondary.get("location"), addr.get("addressLocality"), addr.get("addressRegion"))
                countries = strings(countries, addr.get("addressCountry"))
    query = SearchQuery("", "", "web", "Official company board: " + company.company)
    candidate = parse_candidate({"url": url, "title": title}, query)
    if not candidate or candidate.provider != provider or candidate.board.casefold() != board.casefold():
        return None
    hint = Posting(title=candidate.title_hint, locations=locations, countries=countries,
                   workplace_type=entry.get("workplaceType") if isinstance(entry.get("workplaceType"), str) else None)
    return candidate, hint


def monitor(registry, profile, client, *, max_boards=6, offset=0, max_pages=2, max_candidates=30):
    selected, next_offset, eligible = choose_boards(registry, offset, max_boards, profile)
    board_results, queues, seen = [], [], set()
    offsets = [0] * len(selected)
    active = [True] * len(selected)
    for company in selected:
        board_results.append({"company": company.company, "provider": company.provider, "board": company.board,
                "status": "success", "pages": 0, "listed_entries": 0, "unlisted_entries": 0,
                "invalid_entries": 0, "screened_role": 0, "screened_location": 0,
                "duplicate_entries": 0, "eligible_candidates": 0, "selected_candidates": 0})
        queues.append([])
    for page in range(max_pages):
        for index, company in enumerate(selected):
            if not active[index]:
                continue
            info, queue = board_results[index], queues[index]
            try:
                kwargs = {"country": profile.country} if company.provider == "smartrecruiters" else {}
                entries, more = client.fetch_board_page(company.provider, company.board, offset=offsets[index], **kwargs)
            except FetchError as exc:
                info["status"] = "partial" if info["pages"] else "failed"
                info["error"] = str(exc)
                active[index] = False
                continue
            info["pages"] += 1
            info["listed_entries"] += len(entries)
            for entry in entries:
                parsed = entry_candidate(company, entry)
                if parsed == "unlisted":
                    info["unlisted_entries"] += 1
                    continue
                if parsed is None:
                    info["invalid_entries"] += 1
                    continue
                candidate, hint = parsed
                role, location = role_fit(hint.title), location_fit(hint, profile)
                if role == "mismatch" or (role == "unknown" and not SOFTWARE_TITLE.search(hint.title)):
                    info["screened_role"] += 1
                    continue
                if location == "mismatch":
                    info["screened_location"] += 1
                    continue
                if candidate.key in seen:
                    info["duplicate_entries"] += 1
                    continue
                seen.add(candidate.key)
                data = asdict(candidate)
                data["company_hint"] = company.company
                data["locations_hint"] = hint.locations
                queue.append(((location != "match", role != "match"), data))
            if not more:
                active[index] = False
            elif company.provider not in PAGINATED_PROVIDERS or page + 1 == max_pages:
                info["status"] = "partial"
                info["notice"] = "Board listing may be incomplete within page budget"
                active[index] = False
            else:
                offsets[index] += len(entries)
        if not any(active):
            break
    for info, queue in zip(board_results, queues):
        if info["invalid_entries"] and info["status"] == "success":
            info["status"] = "partial"
        queue.sort(key=lambda row: row[0])
        info["eligible_candidates"] = len(queue)
    queues = [[row[1] for row in queue] for queue in queues]
    # Fair round robin among boards, with stronger title/location evidence
    # first inside each board. A large employer cannot take the entire budget.
    result = []
    for index in range(max_candidates):
        for info, queue in zip(board_results, queues):
            if index < len(queue) and len(result) < max_candidates:
                result.append(queue[index])
                info["selected_candidates"] += 1
        if len(result) >= max_candidates:
            break
        if not any(index + 1 < len(queue) for queue in queues):
            break
    successes = sum(info["status"] == "success" for info in board_results)
    status = "success" if successes == len(selected) else ("partial" if any(i["pages"] for i in board_results) else "failed")
    return {"schema_version": 1, "mode": "live", "source": "company_registry",
            "checked_at": datetime.now(timezone.utc).isoformat(), "status": status,
            "registry_companies": len(registry), "eligible_boards": eligible,
            "connector_pending": sum(c.status == "connector_pending" for c in registry),
            "board_offset": offset % eligible, "planned_next_board_offset": next_offset,
            "boards_planned": len(selected), "boards_completed": successes,
            "board_requests_attempted": client.requests, "board_request_limit": client.max_requests,
            "tavily_credits_used": 0, "eligible_candidates": sum(i["eligible_candidates"] for i in board_results),
            "candidate_count": len(result), "candidate_limit": max_candidates,
            "notice": "Shortlisted candidates are not verified; use verification.engine. Unseen entries are not treated as closed.",
            "boards": board_results, "candidates": result}


def main(args=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--profile", type=Path, default=Path("verification/profile.local.json"))
    parser.add_argument("--max-boards", type=int, default=6)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--max-pages", type=int, default=2)
    parser.add_argument("--max-requests", type=int, default=12)
    parser.add_argument("--max-candidates", type=int, default=30)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--output", type=Path)
    opts = parser.parse_args(args)
    try:
        if not (1 <= opts.max_boards <= MAX_DAILY_BOARDS and 0 <= opts.offset and 1 <= opts.max_pages <= 5
                and 1 <= opts.max_requests <= MAX_REQUESTS and 1 <= opts.max_candidates <= MAX_CANDIDATES):
            raise ValueError("Invalid board, page, request or candidate budget")
        registry, profile = load_registry(opts.registry), MatchProfile.load(opts.profile)
        if opts.output and opts.output.exists():
            raise ValueError("Output already exists; use a fresh report filename")
        if opts.dry_run:
            selected, next_offset, eligible = choose_boards(registry, opts.offset, opts.max_boards, profile)
            report = {"status": "dry_run", "registry_companies": len(registry), "eligible_boards": eligible,
                      "connector_pending": [asdict(c) for c in registry if c.status == "connector_pending"],
                      "boards": [asdict(c) for c in selected], "boards_planned": len(selected),
                      "planned_next_board_offset": next_offset, "board_request_limit": opts.max_requests,
                      "candidate_limit": opts.max_candidates, "tavily_credits_used": 0}
        else:
            report = monitor(registry, profile, ATSClient(opts.max_requests), max_boards=opts.max_boards,
                             offset=opts.offset, max_pages=opts.max_pages, max_candidates=opts.max_candidates)
        if opts.output:
            with opts.output.open("x", encoding="utf-8") as f:
                json.dump(report, f, ensure_ascii=False, indent=2)
                f.write("\n")
            print(json.dumps({k: v for k, v in report.items() if k != "candidates"}, ensure_ascii=True, indent=2))
        else:
            print(json.dumps(report, ensure_ascii=True, indent=2))
        return {"failed": 1, "partial": 2}.get(report["status"], 0)
    except (ValueError, OSError) as e:
        print(f"Company monitor error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
