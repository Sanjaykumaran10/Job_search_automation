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

A run may spend search credits even if verification or import subsequently
fails; check provider usage and disable paid overage on your search account.
The runner limits each execution, not monthly totals.

## Local state and results

Each run creates a unique directory inside Git-ignored `reports/automation/`:

- discovery.json: complete search report.
- verification.json: complete verification report.
- run-summary.json: stage statuses, counts, manual-review/recommended shortlist,
  error/notice if applicable, original file paths and timestamps.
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

If discovery fails, the later stages are not run. If verification fails,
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
