-- Run once as the database owner BEFORE enabling direct-career live imports.
-- Preserve existing jobs, identities, grants and history.
BEGIN;
SET LOCAL lock_timeout = '10s';
ALTER TABLE job_intel.ats_jobs DROP CONSTRAINT ats_jobs_provider_check;
ALTER TABLE job_intel.ats_jobs ADD CONSTRAINT ats_jobs_provider_check
    CHECK (provider IN ('greenhouse', 'lever', 'lever_eu', 'ashby',
                       'smartrecruiters', 'pinpoint', 'workable', 'direct'));
COMMIT;
