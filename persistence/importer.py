"""Import a full saved verification report into local or direct Neon PostgreSQL using psql."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile

from verification.engine import identity

DEFINITIVE = {"published", "not_found", "unlisted", "deadline_passed"}
OTHER = {"excluded", "unsupported", "invalid", "error", "not_checked"}
DECISIONS = {"recommended", "review", "filtered", "not_evaluated"}
REVIEW_CATEGORIES = {"stretch_only", "stretch_and_uncertain", "uncertain"}
DETAIL_KEYS = ("reasons", "matched_skills", "minimum_experience_years",
               "minimum_role_experience_years", "experience_evidence", "role_fit",
               "location_fit", "experience_fit", "experience_ambiguous")
MAX_FILE_BYTES = 100 * 1024 * 1024


def timestamp(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("missing verification or assessment timestamp")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ValueError
        return dt.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        raise ValueError("invalid timezone-aware timestamp") from None


def canonical(value: object) -> str:
    # ASCII JSON avoids local Windows code page issues. PostgreSQL JSONB
    # rejects NUL; reject before invoking psql rather than partially import.
    text = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if "\\u0000" in text:
        raise ValueError("report contains a NUL byte")
    return text


def prepare(report: object) -> dict:
    if (not isinstance(report, dict) or report.get("schema_version") != 1
            or report.get("mode") not in ("verification", "reassessment")
            or report.get("status") not in ("success", "partial")
            or not isinstance(report.get("jobs"), list) or len(report["jobs"]) > 10_000):
        raise ValueError("expected a full saved verification or reassessment report")
    checked = timestamp(report.get("checked_at"))
    assessed = timestamp(report.get("reassessed_at")) if report["mode"] == "reassessment" else checked
    if assessed < checked:
        raise ValueError("assessment precedes the original check")
    jobs = []
    seen = set()
    states, decisions = Counter(), Counter()
    for raw in report["jobs"]:
        if not isinstance(raw, dict):
            raise ValueError("invalid job object")
        state, decision = raw.get("verification_status"), raw.get("decision")
        if not isinstance(state, str) or state not in DEFINITIVE | OTHER:
            raise ValueError("invalid verification status")
        if not isinstance(decision, str) or decision not in DECISIONS:
            raise ValueError("invalid matching decision")
        if state != "published" and decision in ("recommended", "review"):
            raise ValueError("only published postings can be recommended or reviewed")
        states[state] += 1
        decisions[decision] += 1
        if state not in DEFINITIVE:
            continue
        candidate, error = identity(raw)
        if error or candidate.get("provider") == "web":
            raise ValueError("definitive record has an invalid ATS identity")
        key = (candidate["provider"], candidate["board"], candidate["external_job_id"])
        if key in seen:
            raise ValueError("duplicate definitive identity in report")
        seen.add(key)
        posting = raw.get("posting")
        if posting is not None:
            if (not isinstance(posting, dict) or not isinstance(posting.get("title"), str)
                    or not isinstance(posting.get("description"), str)
                    or len(posting["description"]) > 50_000
                    or any(not isinstance(posting.get(k), list) or not all(isinstance(v, str) for v in posting[k])
                           for k in ("locations", "countries"))):
                raise ValueError("malformed official posting data")
        elif state == "published":
            raise ValueError("published posting lacks official data")
        if state == "published":
            if decision not in ("recommended", "review", "filtered"):
                raise ValueError("published posting lacks matching decision")
        elif decision != "filtered":
            raise ValueError("unavailable posting must be filtered")
        reason, reasons = raw.get("verification_reason"), raw.get("reasons")
        if not isinstance(reason, str) or not isinstance(reasons, list) or not all(isinstance(v, str) for v in reasons):
            raise ValueError("invalid reason fields")
        category = raw.get("review_category")
        if category is not None and (not isinstance(category, str) or category not in REVIEW_CATEGORIES or decision != "review"):
            raise ValueError("invalid review category")
        jobs.append({
            "provider": key[0], "board": key[1], "external_job_id": key[2],
            "source_url": candidate["source_url"], "verification_status": state,
            "verification_reason": reason, "posting": posting, "decision": decision,
            "review_category": category or ("uncertain" if decision == "review" else None),
            "details": {k: raw[k] for k in DETAIL_KEYS if k in raw},
        })
    if (report.get("verification_counts") != dict(states) or report.get("decision_counts") != dict(decisions)
            or report.get("distinct_candidates") != len(report["jobs"])
            or report.get("recommended_count") != decisions.get("recommended", 0)):
        raise ValueError("report counters disagree with job records")
    jobs.sort(key=lambda x: (x["provider"], x["board"], x["external_job_id"]))
    payload = {
        "mode": report["mode"], "checked_at": checked, "assessed_at": assessed,
        "counts": {"input_records": len(report["jobs"]), "definitive_records": len(jobs),
                   "skipped_records": len(report["jobs"]) - len(jobs),
                   "verification_counts": dict(states), "decision_counts": dict(decisions)},
        "jobs": jobs,
    }
    payload["batch_id"] = hashlib.sha256(canonical(payload).encode("ascii")).hexdigest()
    return payload


def read_report(path: Path) -> dict:
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("report exceeds 100 MB")
    return prepare(json.loads(path.read_text(encoding="utf-8-sig")))


def render_script(payload: dict) -> str:
    """Render a transactional psql script. All untrusted values are JSON data.

    The delimiter is generated independently, and checked against the complete
    ASCII-encoded JSON. No report data is interpolated as an identifier, psql
    meta-command, or SQL expression.
    """
    data = canonical(payload)
    delimiter = "$payload_" + secrets.token_hex(16) + "$"
    while delimiter in data:
        delimiter = "$payload_" + secrets.token_hex(16) + "$"
    template = Path(__file__).with_name("import.sql").read_text(encoding="utf-8")
    if template.count("@@PAYLOAD@@") != 1:
        raise ValueError("invalid importer SQL template")
    return template.replace("@@PAYLOAD@@", delimiter + data + delimiter)


LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
NEON_HOST = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+neon\.tech")


def database_options(parser):
    parser.add_argument("--psql", default="psql", help="path to the existing psql executable")
    parser.add_argument("--non-interactive", action="store_true", help="use an explicit PGPASSFILE; never prompt")
    parser.add_argument("--database", help="target PostgreSQL database")
    parser.add_argument("--user", default="postgres")
    parser.add_argument("--port", type=int, default=5432)
    parser.add_argument("--host", default="localhost", help="loopback or direct Neon database hostname")
    parser.add_argument("--ssl-root-cert", help="Neon CA bundle path; default: system (libpq 16+ on Linux)")


def validate_database(opts, *, live=False):
    if (not opts.database or not re.fullmatch(r"[A-Za-z0-9_.-]+", opts.database)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+", opts.user) or not 1 <= opts.port <= 65535):
        raise ValueError("specify a simple database/user name and a valid port")
    if opts.host in LOCAL_HOSTS:
        if opts.ssl_root_cert is not None:
            raise ValueError("--ssl-root-cert is for direct Neon connections")
        return False
    if not NEON_HOST.fullmatch(opts.host) or "-pooler" in opts.host.split(".")[0]:
        raise ValueError("host must be loopback or a direct (non-pooled) Neon hostname")
    if opts.port != 5432:
        raise ValueError("Neon requires port 5432")
    if live and opts.ssl_root_cert not in (None, "system") and not Path(opts.ssl_root_cert).is_file():
        raise ValueError("Neon CA bundle does not exist")
    return True


def database_args(opts):
    args = ["--database", opts.database, "--user", opts.user, "--port", str(opts.port),
            "--psql", opts.psql, "--host", opts.host]
    if opts.ssl_root_cert is not None:
        args += ["--ssl-root-cert", opts.ssl_root_cert]
    if opts.non_interactive:
        args.append("--non-interactive")
    return args


def connection(opts):
    remote = validate_database(opts, live=True)
    psql = shutil.which(opts.psql)
    if psql is None:
        raise ValueError("psql not found; pass --psql with the full executable path")
    env = dict(os.environ)
    # Do not allow inherited alternative destinations or connection services.
    for key in list(env):
        if key.upper() in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS"):
            env.pop(key)
    if opts.non_interactive:
        if not env.get("PGPASSFILE") or not Path(env["PGPASSFILE"]).is_file():
            raise ValueError("--non-interactive requires an explicit existing PGPASSFILE")
        env.pop("PGPASSWORD", None)
    if remote:
        # These are forced for cloud imports: encryption, CA AND hostname
        # verification, and SCRAM channel binding. Never accept a URL/password
        # on argv and never silently fall back to weaker TLS.
        env.update(PGSSLMODE="verify-full", PGSSLROOTCERT=opts.ssl_root_cert or "system",
                   PGCHANNELBINDING="require", PGSSLSNI="1", PGCONNECT_TIMEOUT="20")
    args = [psql, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", opts.host, "-p", str(opts.port),
            "-U", opts.user, "-d", opts.database, "-w" if opts.non_interactive else "-W"]
    return args, env


# Check effective grants before the orchestrator uses any search credits.
# No application records are changed; all required relation privileges are
# checked individually (a comma-separated privilege list tests ANY, not ALL).
CHECK_SQL = """
DO $check$
BEGIN
    IF NOT has_database_privilege(current_database(), 'TEMPORARY')
        OR NOT has_schema_privilege('job_intel', 'USAGE')
        OR NOT has_column_privilege('job_intel.ats_jobs', 'first_seen_at', 'UPDATE')
        OR NOT has_table_privilege('job_intel.latest_jobs', 'SELECT')
        OR EXISTS (
            SELECT 1 FROM unnest(ARRAY['ats_jobs','posting_checks','job_assessments','import_batches']) AS t(name)
            WHERE NOT has_table_privilege('job_intel.' || name, 'SELECT')
               OR NOT has_table_privilege('job_intel.' || name, 'INSERT')
        )
    THEN
        RAISE EXCEPTION 'Missing required job_intel grants';
    END IF;
END;
$check$;
SELECT 'connected' AS connection_status, current_database(), current_user;
"""


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, nargs="?")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="validate and count records without psql")
    modes.add_argument("--check-connection", action="store_true", help="verify access and grants without importing records")
    database_options(parser)
    opts = parser.parse_args(args)
    try:
        if opts.check_connection:
            if opts.report is not None:
                raise ValueError("--check-connection does not accept a report")
            args, env = connection(opts)
            result = subprocess.run(args + ["-c", CHECK_SQL], env=env, check=False)
            return 0 if result.returncode == 0 else 1
        if opts.report is None:
            raise ValueError("specify a full saved verification report")
        payload = read_report(opts.report)
        print(json.dumps({k: v for k, v in payload.items() if k != "jobs"}, indent=2), flush=True)
        if opts.dry_run:
            return 0
        args, env = connection(opts)
        # File instead of stdin keeps the terminal available for psql's masked
        # manual password prompt. Password is never read or stored by Python.
        with tempfile.TemporaryDirectory(prefix="job-intel-") as directory:
            script = Path(directory) / "import.sql"
            script.write_text(render_script(payload), encoding="ascii")
            result = subprocess.run(args + ["-f", str(script)], env=env, check=False)
            return 0 if result.returncode == 0 else 1
    except (ValueError, OSError) as exc:
        print(f"Import error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
