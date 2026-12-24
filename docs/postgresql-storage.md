# Phase 3 — Local multi-ATS PostgreSQL storage

The migration `database/job_intel_v1.sql` creates a separate `job_intel`
schema. It does not change, migrate, delete or backfill the legacy public.jobs,
public.companies or the other existing public tables. Run it only in the
intended local job automation database, using an account authorized to create
the schema. Review the SQL and keep a database backup before modifying an
existing installation.

## Apply the migration in psql

From the project root, connect with the psql client and enter your password
privately. Replace the example database name and executable path if necessary.

```powershell
& "C:\Program Files\PostgreSQL\17\bin\psql.exe" -h localhost -p 5432 -U postgres -d job_database -W -X -v ON_ERROR_STOP=1 -f database/job_intel_v1.sql
```

The SQL is transactional and additive. It creates four tables and one view.
The schema creation is repeatable for this version, but is not a replacement
for future versioned migrations. On error, psql exits and the uncommitted
transaction rolls back.

## Validate and import an existing full report

No Python database package or new search/API credential is required.
The CLI uses your existing psql executable and limits connections to loopback.
It does not read or write your password; psql prompts privately.

```powershell
py -m persistence.importer verification-results-reassessed.json --dry-run
py -m persistence.importer verification-results-reassessed.json --database job_database --psql "C:\Program Files\PostgreSQL\17\bin\psql.exe"
```

Use the actual full output file, not the terminal summary. The dry run verifies
the report, identities, timestamps, decisions and counters; it prints how many
records would be imported and makes no database or network connection. Actual
import writes a temporary SQL script containing the report payload, invokes
psql with ON_ERROR_STOP, and removes the script after execution. No password
is part of its command line. Use a trusted local report; matching data and
descriptions are stored in the database and should remain private.

Run the same command twice to test idempotency: the second import should show
`already_imported`, with the same numbers of jobs, live checks and assessments.
To store multiple runs, import each full report separately.

## Storage model

- **ats_jobs:** unique composite identity (provider, board, external_job_id).
  Numeric and UUID identifiers use text; board is the ATS identity, not
  guaranteed to be the employer name.
- **posting_checks:** one conclusive observation per identity and original
  checked_at. Status is published, not_found, unlisted or deadline_passed.
  Excluded, unsupported, errored and unchecked rows are not stored as status
  changes; their counts are retained in the batch record. A missing posting
  is not proof the job was filled. Not appearing in a later search does not
  update or close a job.
- **job_assessments:** one decision per observation and assessment timestamp.
  Offline reassessment creates a decision record, not a new live check.
- **import_batches:** normalized content hash, check and assessment timestamp,
  imported_at and counts. Exact reimports do not duplicate data.
- **latest_jobs:** view of latest conclusive check and its latest assessment,
  sorted by actual observation timestamps rather than import order.

An offline reassessment can seed the database from saved live evidence, but
does not refresh the checked_at timestamp or imply current availability.
A newly missing posting has no official title in its current observation;
earlier official descriptions remain accessible in posting_checks. No
automatic expiry or background refresh is enabled yet.

All writes execute in a single database transaction. Unexpected conflicting
observations/assessments for the same timestamps abort the entire import.
This schema is intended for one local matching profile. A later multi-user
version must add profile identity/version isolation to the assessment key.
Do not run automated imports as a PostgreSQL superuser in production; provision
a role with only the needed permissions before scheduling.

## Query the data

In the target database's psql shell:

```sql
\dt job_intel.*
SELECT verification_status, count(*)
FROM job_intel.latest_jobs GROUP BY verification_status ORDER BY verification_status;

SELECT company_name, title, locations, decision, review_category,
       minimum_experience_years, checked_at, source_url
FROM job_intel.latest_jobs
WHERE verification_status = 'published' AND decision IN ('recommended', 'review')
ORDER BY decision, review_category, company_name;
```

## Validation status

Offline Python tests cover report validation, content identity, mode/timestamp
preservation, SQL literal isolation and local psql invocation. The user also
validated the migration on PostgreSQL 17, a successful import, exact repeat
import idempotency, and importing an older matching assessment without adding
new live checks or changing the latest-jobs decision counts. Scheduling and
new live observation refreshes remain separate future work.
