"""Run discovery, ATS verification and optional local PostgreSQL import once."""
from __future__ import annotations

import argparse
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys

from discovery.engine import Profile, generate_queries, select_queries
from discovery.providers import PROVIDERS
from persistence.importer import read_report
from verification.matching import MatchProfile
from notifications import telegram

SECRET_NAMES = {adapter.KEY_ENV for adapter in PROVIDERS.values()}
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
    return hashlib.sha256(json.dumps(asdict(profile), sort_keys=True).encode()).hexdigest()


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
        env = {k: v for k, v in env.items() if k.upper() not in {"PGPASSWORD", "PGPASSFILE"}}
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


def plan(opts, profile: Profile, root: Path, offset: int) -> dict:
    effective = replace(profile, max_queries=min(profile.max_queries, opts.max_queries)) if opts.max_queries else profile
    queries, next_offset = select_queries(effective, offset)
    adapter = PROVIDERS[profile.search_provider]
    return {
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
        "reports_directory": str(root),
    }


def execute(opts, profile: Profile, match_profile: MatchProfile, root: Path, offset: int, planned: dict) -> int:
    lock = acquire_lock(root)
    run_dir = None
    result = None
    code = 1
    try:
        # Check offset again AFTER acquiring lock: another completed run might
        # have updated it since the preflight.
        offset = offset_for(root, profile)
        planned = plan(opts, profile, root, offset)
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
        write_json(summary_path, result)
        result["stages"]["discovery"] = "running"
        write_json(summary_path, result)
        discovery_args = ["--profile", str(discovery_config), "--query-offset", str(offset),
                          "--max-queries", str(planned["queries_planned"]), "--output", str(dpath)]
        dcode = run_module("discovery.engine", discovery_args, search_key=PROVIDERS[profile.search_provider].KEY_ENV)
        report = discovery_report(dpath, provider=profile.search_provider, planned=planned["queries_planned"],
                                  offset=offset, total=planned["query_plan_size"], code=dcode)
        result["stages"]["discovery"] = report["status"]
        result["discovery"] = {k: report.get(k) for k in (
            "queries_attempted", "queries_completed", "candidate_count", "duplicates_removed",
            "estimated_search_credits", "provider_reported_credits")}
        if dcode == 1:
            raise ValueError("discovery failed; no ATS or database stage was run")
        if dcode == 0:
            # Advance only once a successful discovery report is on disk.
            # A later failure can be recovered from that saved report, without
            # spending the same search credits again.
            write_json(root / "rotation.json", {"schema_version": 1, "profile_hash": fingerprint(profile),
                                                  "next_query_offset": report["next_query_offset"]})
            result["next_query_offset"] = report["next_query_offset"]
        else:
            result["next_query_offset"] = offset
            result["notice"] = "Partial discovery: original query offset retained."
        result["stages"]["verification"] = "running"
        write_json(summary_path, result)
        vcode = run_module("verification.engine", [str(dpath), "--profile", str(verification_config),
                            "--max-requests", str(opts.max_requests), "--output", str(vpath)])
        if vcode not in (0, 2):
            raise ValueError("verification failed; no database stage was run")
        verified = read_json(vpath)
        if (verified.get("mode") != "verification" or verified.get("status") != ("success" if vcode == 0 else "partial")
                or verified.get("input_candidates") != report["candidate_count"]
                or type(verified.get("ats_requests_attempted")) is not int
                or not 0 <= verified["ats_requests_attempted"] <= opts.max_requests):
            raise ValueError("verification child returned an inconsistent report")
        # Validate the full file using the same rules as persistence, even
        # when --no-import is selected.
        payload = read_report(vpath)
        result["stages"]["verification"] = verified["status"]
        result["verification"] = {"ats_requests_attempted": verified["ats_requests_attempted"],
                                  **payload["counts"]}
        result["shortlist"] = [
            {"board": r["board"], "title": r["posting"]["title"], "locations": r["posting"]["locations"],
             "decision": r["decision"], "review_category": r.get("review_category"),
             "source_url": r["source_url"], "reasons": r["details"]["reasons"]}
            for r in payload["jobs"] if r["decision"] in ("recommended", "review")
        ]
        if opts.no_import:
            result["stages"]["import"] = "skipped"
        else:
            result["stages"]["import"] = "running"
            write_json(summary_path, result)
            import_args = [str(vpath), "--database", opts.database, "--user", opts.user,
                           "--port", str(opts.port), "--psql", opts.psql]
            if opts.non_interactive:
                import_args.append("--non-interactive")
            icode = run_module("persistence.importer", import_args)
            if icode != 0:
                raise ValueError("database import failed; saved verification can be imported separately")
            result["stages"]["import"] = "completed"
        code = 2 if dcode == 2 or vcode == 2 else 0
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
    parser.add_argument("--max-requests", type=int, default=25)
    parser.add_argument("--database")
    parser.add_argument("--psql", default="psql")
    parser.add_argument("--user", default="postgres")
    parser.add_argument("--port", type=int, default=5432)
    parser.add_argument("--no-import", action="store_true", help="save verified reports without database writes")
    parser.add_argument("--telegram", action="store_true", help="send one digest to the paired private Telegram chat")
    parser.add_argument("--non-interactive", action="store_true", help="import using existing PGPASSFILE without a password prompt")
    parser.add_argument("--dry-run", action="store_true", help="preview chosen queries and stages, no network or state writes")
    opts = parser.parse_args(args)
    try:
        if (opts.max_queries is not None and not 1 <= opts.max_queries <= 100) or not 1 <= opts.max_requests <= 100:
            raise ValueError("request budgets must be integers from 1 to 100")
        if not opts.no_import and (not opts.database or not re.fullmatch(r"[A-Za-z0-9_.-]+", opts.database)
                                   or not re.fullmatch(r"[A-Za-z0-9_.-]+", opts.user) or not 1 <= opts.port <= 65535):
            raise ValueError("specify a simple --database name (or --no-import), local username and valid port")
        profile = Profile.load(opts.discovery_profile)
        match_profile = MatchProfile.load(opts.verification_profile)
        root = opts.reports_dir.resolve()
        offset = offset_for(root, profile)
        planned = plan(opts, profile, root, offset)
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
        if not os.environ.get(key, "").strip():
            raise ValueError(f"{key} is not set in this terminal; no search was run")
        return execute(opts, profile, match_profile, root, offset, planned)
    except (ValueError, OSError, telegram.TelegramError) as exc:
        print(f"Automation error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
