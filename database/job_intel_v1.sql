-- Additive multi-ATS storage. Existing public.* tables are not changed.
BEGIN;
CREATE SCHEMA IF NOT EXISTS job_intel;

CREATE TABLE IF NOT EXISTS job_intel.import_batches (
    batch_id text PRIMARY KEY CHECK (batch_id ~ '^[0-9a-f]{64}$'),
    mode text NOT NULL CHECK (mode IN ('verification', 'reassessment')),
    checked_at timestamptz NOT NULL,
    assessed_at timestamptz NOT NULL CHECK (assessed_at >= checked_at),
    imported_at timestamptz NOT NULL DEFAULT current_timestamp,
    counts jsonb NOT NULL CHECK (jsonb_typeof(counts) = 'object')
);

CREATE TABLE IF NOT EXISTS job_intel.ats_jobs (
    provider text NOT NULL CHECK (provider IN ('greenhouse', 'lever', 'lever_eu', 'ashby', 'smartrecruiters', 'pinpoint', 'workable', 'direct')),
    board text NOT NULL,
    external_job_id text NOT NULL,
    first_seen_at timestamptz NOT NULL,
    PRIMARY KEY (provider, board, external_job_id)
);

CREATE TABLE IF NOT EXISTS job_intel.posting_checks (
    provider text NOT NULL,
    board text NOT NULL,
    external_job_id text NOT NULL,
    checked_at timestamptz NOT NULL,
    verification_status text NOT NULL CHECK (verification_status IN ('published', 'not_found', 'unlisted', 'deadline_passed')),
    source_url text NOT NULL,
    verification_reason text NOT NULL,
    posting jsonb CHECK (posting IS NULL OR jsonb_typeof(posting) = 'object'),
    PRIMARY KEY (provider, board, external_job_id, checked_at),
    FOREIGN KEY (provider, board, external_job_id)
        REFERENCES job_intel.ats_jobs (provider, board, external_job_id),
    CHECK (verification_status <> 'published' OR posting IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS job_intel.job_assessments (
    provider text NOT NULL,
    board text NOT NULL,
    external_job_id text NOT NULL,
    checked_at timestamptz NOT NULL,
    assessed_at timestamptz NOT NULL CHECK (assessed_at >= checked_at),
    decision text NOT NULL CHECK (decision IN ('recommended', 'review', 'filtered')),
    review_category text CHECK (review_category IN ('stretch_only', 'stretch_and_uncertain', 'uncertain')),
    details jsonb NOT NULL CHECK (jsonb_typeof(details) = 'object'),
    batch_id text NOT NULL REFERENCES job_intel.import_batches (batch_id),
    PRIMARY KEY (provider, board, external_job_id, checked_at, assessed_at),
    FOREIGN KEY (provider, board, external_job_id, checked_at)
        REFERENCES job_intel.posting_checks (provider, board, external_job_id, checked_at)
);

-- Current = latest observation time, not most recent import time.
-- Latest assessment is selected ONLY for the latest live check.
CREATE OR REPLACE VIEW job_intel.latest_jobs AS
SELECT j.provider, j.board, j.external_job_id, j.first_seen_at,
       c.checked_at, c.verification_status, c.source_url,
       c.posting ->> 'company_name' AS company_name,
       c.posting ->> 'title' AS title,
       c.posting -> 'locations' AS locations,
       a.assessed_at, a.decision, a.review_category,
       a.details -> 'matched_skills' AS matched_skills,
       a.details -> 'minimum_experience_years' AS minimum_experience_years,
       a.details -> 'minimum_role_experience_years' AS minimum_role_experience_years,
       a.details -> 'reasons' AS reasons
FROM job_intel.ats_jobs j
JOIN LATERAL (
    SELECT * FROM job_intel.posting_checks c
    WHERE (c.provider, c.board, c.external_job_id) = (j.provider, j.board, j.external_job_id)
    ORDER BY c.checked_at DESC
    LIMIT 1
) c ON true
LEFT JOIN LATERAL (
    SELECT * FROM job_intel.job_assessments a
    WHERE (a.provider, a.board, a.external_job_id, a.checked_at) =
          (c.provider, c.board, c.external_job_id, c.checked_at)
    ORDER BY a.assessed_at DESC
    LIMIT 1
) a ON true;

COMMIT;
