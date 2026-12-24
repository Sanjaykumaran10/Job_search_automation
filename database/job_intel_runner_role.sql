-- Run once as a local administrator in the target job database.
-- Does not modify the original public tables or grant superuser privileges.
BEGIN;
CREATE ROLE job_intel_runner LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
GRANT CONNECT, TEMPORARY ON DATABASE :"DBNAME" TO job_intel_runner;
GRANT USAGE ON SCHEMA job_intel TO job_intel_runner;
GRANT SELECT, INSERT ON job_intel.ats_jobs, job_intel.posting_checks,
    job_intel.job_assessments, job_intel.import_batches TO job_intel_runner;
GRANT UPDATE (first_seen_at) ON job_intel.ats_jobs TO job_intel_runner;
GRANT SELECT ON job_intel.latest_jobs TO job_intel_runner;
COMMIT;
-- Set the password interactively from psql: \password job_intel_runner
