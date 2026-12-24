-- Executed by the Python importer using a collision-checked JSON dollar literal.
-- All writes and conflict checks are inside one transaction.
BEGIN;
CREATE TEMP TABLE ji_payload (data jsonb NOT NULL) ON COMMIT DROP;
INSERT INTO ji_payload VALUES (@@PAYLOAD@@::jsonb);

CREATE TEMP TABLE ji_rows ON COMMIT DROP AS
SELECT r.provider, r.board, r.external_job_id, r.source_url,
       r.verification_status, r.verification_reason,
       NULLIF(r.posting, 'null'::jsonb) AS posting,
       r.decision, r.review_category, r.details,
       (p.data->>'checked_at')::timestamptz AS checked_at,
       (p.data->>'assessed_at')::timestamptz AS assessed_at,
       p.data->>'batch_id' AS batch_id
FROM ji_payload p
CROSS JOIN LATERAL jsonb_to_recordset(p.data->'jobs') AS r(
    provider text, board text, external_job_id text, source_url text,
    verification_status text, verification_reason text, posting jsonb,
    decision text, review_category text, details jsonb
);

-- Cooperating importers serialize with a transaction-scoped advisory lock.
-- This avoids granting an unattended role update/delete rights on history.
DO $lock$
BEGIN
    PERFORM pg_advisory_xact_lock(1936028781, 1);
END;
$lock$;
CREATE TEMP TABLE ji_new_batch (batch_id text PRIMARY KEY) ON COMMIT DROP;
WITH inserted AS (
    INSERT INTO job_intel.import_batches (batch_id, mode, checked_at, assessed_at, counts)
    SELECT data->>'batch_id', data->>'mode', (data->>'checked_at')::timestamptz,
           (data->>'assessed_at')::timestamptz, data->'counts'
    FROM ji_payload
    ON CONFLICT (batch_id) DO NOTHING
    RETURNING batch_id
)
INSERT INTO ji_new_batch SELECT batch_id FROM inserted;

INSERT INTO job_intel.ats_jobs AS existing (provider, board, external_job_id, first_seen_at)
SELECT r.provider, r.board, r.external_job_id, r.checked_at
FROM ji_rows r JOIN ji_new_batch b USING (batch_id)
ON CONFLICT (provider, board, external_job_id) DO UPDATE
SET first_seen_at = LEAST(existing.first_seen_at, EXCLUDED.first_seen_at);

INSERT INTO job_intel.posting_checks
    (provider, board, external_job_id, checked_at, verification_status, source_url, verification_reason, posting)
SELECT r.provider, r.board, r.external_job_id, r.checked_at, r.verification_status,
       r.source_url, r.verification_reason, r.posting
FROM ji_rows r JOIN ji_new_batch b USING (batch_id)
ON CONFLICT (provider, board, external_job_id, checked_at) DO NOTHING;

-- Reassessment must never rewrite what was observed during a live check.
DO $conflicts$
BEGIN
    IF EXISTS (
        SELECT 1 FROM ji_rows r JOIN ji_new_batch b USING (batch_id)
        JOIN job_intel.posting_checks c USING (provider, board, external_job_id, checked_at)
        WHERE (c.verification_status, c.source_url, c.verification_reason, c.posting)
              IS DISTINCT FROM (r.verification_status, r.source_url, r.verification_reason, r.posting)
    ) THEN
        RAISE EXCEPTION 'Conflicting observation for the same posting and check time';
    END IF;
END;
$conflicts$;

INSERT INTO job_intel.job_assessments
    (provider, board, external_job_id, checked_at, assessed_at, decision, review_category, details, batch_id)
SELECT r.provider, r.board, r.external_job_id, r.checked_at, r.assessed_at,
       r.decision, r.review_category, r.details, r.batch_id
FROM ji_rows r JOIN ji_new_batch b USING (batch_id)
ON CONFLICT (provider, board, external_job_id, checked_at, assessed_at) DO NOTHING;

DO $conflicts$
BEGIN
    IF EXISTS (
        SELECT 1 FROM ji_rows r JOIN ji_new_batch b USING (batch_id)
        JOIN job_intel.job_assessments a USING (provider, board, external_job_id, checked_at, assessed_at)
        WHERE (a.decision, a.review_category, a.details)
              IS DISTINCT FROM (r.decision, r.review_category, r.details)
    ) THEN
        RAISE EXCEPTION 'Conflicting assessment for the same posting and assessment time';
    END IF;
END;
$conflicts$;

SELECT CASE WHEN EXISTS (SELECT 1 FROM ji_new_batch)
            THEN 'imported' ELSE 'already_imported' END AS import_status,
       (SELECT count(*) FROM ji_rows) AS records_in_report,
       (SELECT count(*) FROM job_intel.ats_jobs) AS distinct_jobs_in_storage,
       (SELECT count(*) FROM job_intel.posting_checks) AS live_check_observations,
       (SELECT count(*) FROM job_intel.job_assessments) AS matching_assessments;
COMMIT;
