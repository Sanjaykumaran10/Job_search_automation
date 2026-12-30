-- Add the three new public ATS providers to an existing job_intel schema.
-- Run ONCE as the Neon database owner, never as job_intel_runner.
-- Re-running is safe: existing rows, primary keys, grants and history stay intact.
BEGIN;
SET LOCAL lock_timeout = '10s';
ALTER TABLE job_intel.ats_jobs DROP CONSTRAINT ats_jobs_provider_check;
ALTER TABLE job_intel.ats_jobs ADD CONSTRAINT ats_jobs_provider_check
    CHECK (provider IN ('greenhouse', 'lever', 'lever_eu', 'ashby',
                        'smartrecruiters', 'pinpoint', 'workable'));
COMMIT;
