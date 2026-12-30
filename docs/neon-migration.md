# Phase 6 — Cloud database connection

The local runner and scheduled task remain supported. A remote import is
explicitly opt-in using a direct Neon hostname (no pooler). Always use a
dedicated restricted writer role rather than the database owner. Cloud
connections force TLS certificate and hostname verification and channel
binding; no fallback to weaker SSL modes is supported.

## Migrate an existing local schema

Create an empty Neon PostgreSQL project on the free tier. Use a direct
connection, with SSL certificate and hostname verification. For Windows,
download the Mozilla CA bundle from https://curl.se/docs/caextract.html
as recommended by Neon, and point libpq at the downloaded file. On Linux
with libpq 16+, use the system certificate store.

Export only the local job_intel schema using pg_dump --schema=job_intel
--format=custom --no-privileges. Store the backup privately outside the
repository. Restore into an empty Neon target using pg_restore
--no-owner --no-privileges --single-transaction. Compare counts in
ats_jobs, import_batches, job_assessments and posting_checks. Do not remove
the local data. Any local runs after the snapshot may cause divergence;
coordinate cutover before enabling the cloud schedule.

## Create a restricted Neon writer role

As the Neon database owner, run database/job_intel_runner_role.sql with
psql -X -v ON_ERROR_STOP=1 and the target database connection options.
This role is new in the separate Neon database even if the local role has
the same name. Neon rejects pre-hashed passwords, including those from psql's `\password`.
For the first password, disable login and assign a freshly generated,
throwaway high-entropy password with `ALTER ROLE job_intel_runner NOLOGIN
PASSWORD '<temporary_password>';` as the owner. The temporary value may
be recorded by PostgreSQL, so never use it as an actual credential.
Reset the role password using the Neon Console's branch Roles page to
generate the final secret (reset preserves grants and NOLOGIN). Wait for
Neon to apply it, then run `ALTER ROLE job_intel_runner LOGIN;` as the
owner. Never put the final password in SQL or command arguments, and do
not use the owner password for automation. See https://neon.com/docs/manage/roles. This script is a one-time setup: if the role already exists,
inspect its grants before retrying.

## Test the connection only (no searches or imports)

PowerShell example, replacing the synthetic endpoint and CA path:

```powershell
py -m persistence.importer --check-connection --host ep-example.aws.neon.tech --database neondb --user job_intel_runner --ssl-root-cert "$env:LOCALAPPDATA\JobSearchAutomation\neon-ca.pem" --psql "C:\Program Files\PostgreSQL\17\bin\psql.exe"
```

Enter the restricted Neon role password. The check validates the required
schema/table/column privileges and returns the connected database and role.
It does not mutate application data.

To use the remote database with automation.runner, include the same
--host, --database, --user, --ssl-root-cert and --psql options. The
orchestrator checks access before search; interactive mode therefore
prompts once for preflight and again at import. For unattended use,
--non-interactive requires an explicit existing PGPASSFILE with a
matching host/port/database/role entry. Never commit this file. The default
--ssl-root-cert on Linux is system. Existing localhost commands need
no changes. The current Windows task remains local until cutover.

Cloud scheduling, secret provisioning and cross-run durable rotation are
separate follow-up steps; do not enable a second scheduled runner yet.

References:
- https://neon.com/docs/connect/connect-securely
- https://neon.com/docs/connect/connection-pooling
- https://www.postgresql.org/docs/17/libpq-pgpass.html
