"""Verify and conservatively filter one or more live discovery JSON reports."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

from discovery.engine import SearchQuery, parse_candidate
from .ats import ATSClient, SUPPORTED, Verification, safe_https
from .matching import DEFAULT_PROFILE, MatchProfile, assess


def read_reports(paths: list[Path]) -> list[dict]:
    candidates = []
    for path in paths:
        report = json.loads(path.read_text(encoding="utf-8-sig"))
        if (not isinstance(report, dict) or report.get("schema_version") != 1
                or report.get("mode") != "live" or not isinstance(report.get("candidates"), list)):
            raise ValueError(f"{path.name}: expected a live discovery schema_version 1 report; demo/dry-run data is not eligible")
        if len(report["candidates"]) > 10_000:
            raise ValueError(f"{path.name}: too many candidates")
        candidates.extend(report["candidates"])
    return candidates


def identity(raw: object) -> tuple[dict, str | None]:
    if not isinstance(raw, dict):
        return {}, "Invalid candidate object"
    provider = raw.get("provider")
    title = raw.get("title_hint")
    record = {
        "key": raw.get("key") if isinstance(raw.get("key"), str) else None,
        "provider": provider if isinstance(provider, str) else None,
        "board": raw.get("board") if isinstance(raw.get("board"), str) else None,
        "external_job_id": raw.get("external_job_id") if isinstance(raw.get("external_job_id"), str) else None,
        "source_url": safe_https(raw.get("source_url")),
        "title_hint": title[:300] if isinstance(title, str) else None,
    }
    if provider == "web":
        if not record["source_url"] or record["key"] != "web:" + record["source_url"]:
            return record, "Invalid web candidate identity"
        return record, None
    if not isinstance(provider, str) or provider not in SUPPORTED:
        return record, "Unsupported or invalid provider identity"
    parsed = parse_candidate({"url": record["source_url"], "title": title}, SearchQuery("", "", "web", "verification"))
    if not parsed or parsed.provider not in SUPPORTED:
        return record, "Source URL does not identify a supported posting"
    if (parsed.key, parsed.provider, parsed.board, parsed.external_job_id) != (
        record["key"], record["provider"], record["board"], record["external_job_id"]
    ):
        return record, "Source URL identity did not match candidate fields"
    return record, None


def verify_candidates(raw_candidates: list[dict], profile: MatchProfile, client: ATSClient,
                      *, dry_run: bool = False) -> dict:
    records = []
    seen = set()
    request_keys = set()
    duplicates = 0
    blocked = {b.casefold() for b in profile.excluded_boards}
    boards: dict[tuple[str, str], dict] = {}
    for raw in raw_candidates:
        candidate, error = identity(raw)
        key = candidate.get("key")
        # Do not let malformed records suppress a valid record with the same key.
        if not error and key in seen:
            duplicates += 1
            continue
        if not error:
            seen.add(key)
        provider, board = candidate.get("provider"), candidate.get("board")
        board_info = None
        if not error and provider in SUPPORTED:
            board_info = boards.setdefault((provider, board), {"provider": provider, "board": board,
                "discovered_candidates": 0, "published_candidates": 0, "excluded": board.casefold() in blocked})
            board_info["discovered_candidates"] += 1
        if error:
            result = Verification("invalid", error)
        elif provider == "web":
            result = Verification("unsupported", "General web page is not yet supported for official vacancy verification")
        elif board.casefold() in blocked:
            result = Verification("excluded", "Company/aggregator board excluded by profile")
        elif dry_run:
            request_keys.add((provider, board.casefold() if provider == "ashby" else board,
                              None if provider == "ashby" else candidate["external_job_id"]))
            result = Verification("not_checked", "Dry run; eligible for read-only ATS request")
        else:
            result = client.verify(provider, board, candidate["external_job_id"])
        record = {**candidate, "verification_status": result.status,
                  "verification_reason": result.reason,
                  "posting": asdict(result.posting) if result.posting else None}
        if result.status == "published" and result.posting:
            board_info["published_candidates"] += 1
            record.update(assess(result.posting, profile))
        else:
            decision = "filtered" if result.status in {"excluded", "not_found", "unlisted", "deadline_passed"} else "not_evaluated"
            record.update({"decision": decision, "reasons": [result.reason]})
        records.append(record)

    verifications = dict(sorted(Counter(r["verification_status"] for r in records).items()))
    decisions = dict(sorted(Counter(r["decision"] for r in records).items()))
    partial = any(verifications.get(s, 0) for s in ("error", "invalid", "not_checked"))
    report = {
        "schema_version": 1,
        "mode": "dry_run" if dry_run else "verification",
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "status": "dry_run" if dry_run else "partial" if partial else "success",
        "input_candidates": len(raw_candidates),
        "duplicates_removed": duplicates,
        "distinct_candidates": len(records),
        "ats_requests_attempted": client.requests,
        "ats_request_limit": client.max_requests,
        "verification_counts": verifications,
        "decision_counts": decisions,
        "discovered_boards": list(boards.values()),
        "recommended_count": decisions.get("recommended", 0),
        "jobs": records,
    }
    if dry_run:
        report["estimated_ats_requests"] = len(request_keys)
        report["estimated_requests_within_limit"] = min(len(request_keys), client.max_requests)
    return report


def summary(report: dict) -> dict:
    info = {k: v for k, v in report.items() if k not in ("jobs", "discovered_boards")}
    info["recommended"] = [
        {"title": r["posting"]["title"], "board": r["board"], "company_name": r["posting"]["company_name"],
         "locations": r["posting"]["locations"], "minimum_experience_years": r["minimum_experience_years"],
         "matched_skills": r["matched_skills"], "source_url": r["source_url"]}
        for r in report["jobs"] if r["decision"] == "recommended"
    ]
    return info


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path, help="one or more saved live discovery JSON reports")
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument("--max-requests", type=int, default=25, help="maximum public ATS requests, 1 to 100")
    parser.add_argument("--dry-run", action="store_true", help="classify input and estimate requests without calling ATS APIs")
    parser.add_argument("--output", type=Path, help="write full report to JSON, then print compact summary")
    opts = parser.parse_args(args)
    try:
        if opts.output and any(opts.output.resolve() == path.resolve() for path in opts.inputs):
            raise ValueError("output must not overwrite a discovery input")
        profile = MatchProfile.load(opts.profile)
        candidates = read_reports(opts.inputs)
        client = ATSClient(opts.max_requests)
        report = verify_candidates(candidates, profile, client, dry_run=opts.dry_run)
        if opts.output:
            opts.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(summary(report), ensure_ascii=True, indent=2))
        else:
            print(json.dumps(report, ensure_ascii=True, indent=2))
        return 2 if report["status"] == "partial" else 0
    except (ValueError, OSError) as exc:
        print(f"Verification error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
