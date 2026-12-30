# Phase 4 — Windows Task Scheduler

Use the same Windows account and computer for credential initialization, the
manual test, and the task. Do not elevate the task, run it as SYSTEM, bypass
PowerShell execution policy or install it until the manual wrapper test succeeds.
The following commands assume a local PostgreSQL 17 job database and an already
applied job_intel schema. Replace example names and paths where necessary.

## 1. Create the restricted database login

In PowerShell at the repository root, run the role script once as an authorized
PostgreSQL administrator and set its password through psql's masked prompt:

```powershell
& "C:\Program Files\PostgreSQL\17\bin\psql.exe" -h localhost -p 5432 -U postgres -d job_database -W -X -v ON_ERROR_STOP=1 -f database/job_intel_runner_role.sql -c '\password job_intel_runner'
```

The first password is for the existing administrator. The next two prompts ask
for a new password for job_intel_runner. Choose a strong unique password; do not
paste it into SQL or chat. The new login receives CONNECT/TEMP, USAGE on job_intel,
SELECT/INSERT on its persistence tables, UPDATE only on ats_jobs.first_seen_at,
and SELECT on the latest view. It is not a superuser and gets no new grants on
legacy tables. Existing database-wide PUBLIC grants, if any, are not changed.
The role creation is deliberately non-repeatable: inspect an existing role
before reusing it. The password prompt is outside the role-creation transaction.

## 2. Initialize Windows-protected credentials

```powershell
.\scripts\windows\initialize-credentials.ps1 -Provider tavily
```

Enter the API key and restricted database password at the two masked prompts.
The script stores Windows DPAPI-encrypted PSCredential XML files in an ACL-
restricted directory under LocalAppData, outside Git. They are tied to the
same Windows user and machine; do not copy them or use the administrator's
password. Use -Replace only when intentional credential rotation is needed.
Other same-user processes are within the local trust boundary.

## 3. Run the unattended-style wrapper manually

```powershell
.\scripts\windows\run-job-search.ps1 -Database job_database -PsqlPath "C:\Program Files\PostgreSQL\17\bin\psql.exe" -MaxQueries 1 -MaxRequests 25
```

The wrapper decrypts credentials in memory, creates a per-run temporary libpq
password file in the protected directory, checks database authentication and
permissions before any search, then runs automation.runner with
--non-interactive. psql uses -w and an explicit PGPASSFILE. The task does not
receive passwords through its arguments. The file is removed in finally.
If a process is forcibly terminated or the laptop loses power, a stale
pgpass-*.tmp file can remain: after verifying there is no running job, remove
only these stale temporary files in the protected LocalAppData directory.
Do not print, upload, share or commit the credential files or temporary file.
Credentials are not a protection against malicious code running as your user.

The wrapper prints an exit code and paths to local stdout/stderr logs under
reports/automation/task-logs; the pipeline summary is in its per-run directory.
0 = full success, 2 = partial, 1 = failure. Fix failures before scheduling.
Use a noninteractive SQL connection only with the explicit passfile. The normal
manual Python importer still prompts for a password by default.

## 4. Preview and register the daily task

The example uses 09:00 Windows local time, at most three configured search
requests and up to 30 ATS requests. Choose the desired time and budgets.
Disable paid provider overage and monitor usage. A running task can use credits
even if the later workflow fails.

```powershell
.\scripts\windows\register-task.ps1 -Database job_database -PsqlPath "C:\Program Files\PostgreSQL\17\bin\psql.exe" -At "09:00" -MaxQueries 3 -MaxRequests 30 -WhatIf
```

After the preview and successful manual test, remove -WhatIf to register.
The task is named JobSearchAutomation-Daily. Its initial start boundary is the
next future occurrence of the specified local time, so registration after
that day's time does not target an already missed occurrence. It runs under the current
interactive standard user, only while signed in; locking the workstation
is fine but being signed out, powered off or asleep can prevent a run.
StartWhenAvailable allows missed-run catch-up when permitted. No wake timer,
automatic retry, elevated privilege or logon password is configured. The
task avoids overlapping instances and by default does not start/continue
on battery; use -AllowBattery only if desired. Use -Replace only when
intentionally changing an existing task.

Check task status without running it:

```powershell
Get-ScheduledTask -TaskName JobSearchAutomation-Daily
Get-ScheduledTaskInfo -TaskName JobSearchAutomation-Daily
```

A manual Start-ScheduledTask triggers a real search and may consume credits.
To pause, use Disable-ScheduledTask -TaskName JobSearchAutomation-Daily.
To delete the task, use Unregister-ScheduledTask -TaskName JobSearchAutomation-Daily;
this does not delete the database, files or credentials.

## Validation and references

The Python noninteractive flags and credential isolation have offline tests.
The user validated the restricted database login and successful no-prompt
wrapper execution on Windows, after a DACL-only permission fix. Task registration
and the first automatic scheduled execution still need validation. No schedule
is installed by installing or pulling this repository. The new importer uses
a transaction-scoped advisory lock, so the role does not need update/delete
rights on history tables; do not concurrently run an older importer version.

- [Microsoft Export-Clixml](https://learn.microsoft.com/powershell/module/microsoft.powershell.utility/export-clixml)
- [Task Scheduler principal](https://learn.microsoft.com/powershell/module/scheduledtasks/new-scheduledtaskprincipal)
- [Task Scheduler settings](https://learn.microsoft.com/powershell/module/scheduledtasks/new-scheduledtasksettingsset)
- [PostgreSQL password file](https://www.postgresql.org/docs/17/libpq-pgpass.html)

## Optional Telegram digest

After registering the task, enable private Telegram notifications using
[Phase 5 — Telegram notifications](telegram-notifications.md). No task
re-registration is needed; the wrapper automatically uses the paired
credential if present. Pairing sends a test message without searching jobs.
