# Phase 4 — Manual end-to-end runner

The runner connects the existing modules in a single bounded local execution:
discovery, official ATS verification, and optional PostgreSQL persistence.
It does not add a scheduled task, send notifications, auto-submit applications
or turn on paid search. Use your privately configured local discovery and
verification profiles. Apply the PostgreSQL migration and test the importer
first.

## Preview the next run

From the project root in PowerShell:

```powershell
py -m automation.runner --database job_database --psql "C:\Program Files\PostgreSQL\17\bin\psql.exe" --max-queries 1 --max-requests 25 --dry-run
```

Replace the example database name and psql path with your own values. No
network requests, database connections, report files, query-state writes,
or API keys are needed for a dry run. Both local profiles are validated.
The preview prints the chosen provider, exact query parameters, query offset,
and requested ATS limit. Only the configured search provider is called;
the command-line query cap can reduce, but never increase, the profile cap.

## Run manually

After confirming the preview, configure your provider's key in the current
PowerShell session using the private entry method in dynamic-discovery.md.
Ensure the database is running and its migration is complete.

```powershell
py -m automation.runner --database job_database --psql "C:\Program Files\PostgreSQL\17\bin\psql.exe" --max-queries 1 --max-requests 25
```

psql prompts for the database password at the import step. The runner does
not save it, pass it as a command argument, or log it. It passes the selected
search key only to the discovery process, not verification/import. Do not
put API keys or passwords in profiles, Git, command history or reports.
Add `--no-import` to test discovery and verification without database writes;
in this mode no database name or psql executable is required.

## Hybrid company monitoring

Company monitoring is opt-in; existing search-only commands still behave as
before. Preview the combined run with:

```powershell
py -m automation.runner --company-monitor --max-queries 3 --max-requests 90 --no-import --dry-run
```

Remove `--dry-run` for a real, read-only pilot (no database import or Telegram).
The runner scans every configured, non-excluded official ATS board first
(up to 100; larger registries require a separate rotation design). The default
registry currently has 79 configured boards and 3 pending connectors.
The company scanner defaults to 140 public board requests and 60 candidates,
adjustable with `--company-max-requests` and
`--company-max-candidates`. It consumes no Tavily credits. The separate web
search still follows the configured provider, profile and query offset.
The 90-request verification budget in this example covers up to 60 company
candidates plus 30 web results at 10 results per query; duplicates and ATS
caching can reduce actual requests. Explicit caps apply even when more jobs exist.

The two live discovery files pass through a single official verification and
deduplication stage (company candidates first), a single optional import,
and an optional Telegram digest plus a daily new/updated shortlist CSV. A validated report with usable results
still proceeds if the other source fails; the overall run is partial and exits
2. If neither source produces usable work, or a report is inconsistent, the
run fails. A truncated company candidate list is also marked partial.
Missing or unvisited listings are never interpreted as closed jobs. A pending
connector is not scanned. Existing deployments must apply the additive
`database/job_intel_v2_providers.sql` migration before importing new provider
records. Source profiles and the search rotation checkpoint format are unchanged.

Additional private reports: `company-discovery.json` and
`company-registry.json` (the registry snapshot). The summary and digest expose
company-board coverage, candidate counts, pending connectors and verification
duplicates. The digest still describes the current run, not necessarily new jobs.

### Add remote discovery without replacing city queries

For a profile that allows remote work in its own country, use:

```powershell
py -m automation.runner --company-monitor --include-remote --max-queries 6 --max-requests 100 --no-import --dry-run
```

The opt-in flag adds one temporary search location, e.g. "Remote India or
worldwide", keeps the existing city queries, and permits up to twice the
original profile query cap (never above 100). The explicit command-line
query cap still applies. Both profiles must select the same country and
verification must allow remote work. For the current one-role,
one-city/three-ATS-scope profile, the six-query plan covers three original
city queries and three remote queries. The original profile file/secret is
not edited; the effective profile is saved privately per run and changes the
rotation fingerprint. Search hints do not establish remote eligibility:
official posting locations and explicit residence requirements decide it.

Daily remote-enabled cloud runs can use six basic Tavily queries and up to
200 verification requests. The expanded 140 board-list request budget
covers all 79 initial board pages, bounded pagination and approved Workable
redirects; the cloud company candidate cap is 140. A very large combined candidate batch can
exhaust the verification budget; the unverified entries are reported as
not-checked and the run is partial, not silently treated as successful.

A run may spend search credits even if verification or import subsequently
fails; check provider usage and disable paid overage on your search account.
The runner limits each execution, not monthly totals.

## Local state and results

Each run creates a unique directory inside Git-ignored `reports/automation/`:

- discovery.json: complete search report.
- verification.json: complete verification report.
- run-summary.json: stage statuses, counts, manual-review/recommended shortlist,
  error/notice if applicable, original file paths and timestamps.
- Job_Search_YYYY-MM-DD.csv: only New or Updated recommended/review jobs from
  the validated current run (UTC run-start date, UTF-8 BOM); attached to Telegram
  if enabled. Existing jobs remain in the full JSON shortlist and database.
  A zero-change day produces a header-only CSV. A no-import pilot saves its full
  diagnostic shortlist with Unknown tags, without a production notification.
  No CSV is produced before verification has been validated.
- job-lifecycle.json: for a successful tagged import, exact ATS identities
  and tags for definitive observations, including newly confirmed closed
  or previously unavailable jobs. Classification checks only earlier
  observations, ignores changing provider timestamps and location list order,
  and does not treat missing candidates as closed. The import transaction
  reads the existing history with existing grants; no schema migration.
  The preflight exercises the comparison on synthetic and stored observations
  without changing the database. If the lifecycle file cannot be verified
  after import, the runner preserves the import and full Unknown-tagged JSON
  shortlist, withholds daily rows (header-only CSV), and reports partial status.
  No-import pilots label tags Unknown.
- discovery-profile.json and verification-profile.json: private snapshots of
  the non-secret matching/search settings used in the run.

The local root also contains rotation.json, recording the next query offset
for the current discovery profile. Changed profile content resets the offset.
The offset advances once a complete successful discovery report has been
saved, even if a later stage fails. Partial discovery retains the starting
offset and continues with the candidates that were successfully found.
Re-selecting a partial query batch can consume credits again. A successful
empty search advances normally and creates an empty import batch.

run.lock prevents simultaneous live runs sharing the same reports root.
If the process crashes and leaves a lock, confirm that the recorded process
is no longer running before manually removing the lock. Dry runs are read-only.
Keep reports on your local computer; they contain preferences and job data.

## Failure and recovery

- Exit 0: required stages completed (or import intentionally skipped).
- Exit 2: discovery or verification partially succeeded; any conclusive
  observations were imported if import was enabled and succeeded.
- Exit 1: a preflight/stage failed or the run was interrupted. Inspect saved
  reports and run-summary.json. Nothing is silently retried or paid for again.

If search-only discovery fails, the later stages are not run. In hybrid
mode one valid source can continue as described above. If verification fails,
the import is not run. Inconclusive checks remain unverified; they are not
closure evidence. If a verified report exists after a database failure,
rerun `persistence.importer` on that exact file (see postgresql-storage.md).
If only discovery.json exists, rerun `verification.engine` on that file and
then import it; both steps avoid repeating the original search. Reports are
not deleted or overwritten when another run begins.

## Scheduling comes next

The normal manual command retains the interactive database password prompt.
For Windows Task Scheduler, follow [Windows scheduler setup](windows-scheduler.md)
for the restricted database role, DPAPI-protected credentials and no-prompt
wrapper. Test the wrapper before registering a task. The local computer and
database must be available at execution time.
