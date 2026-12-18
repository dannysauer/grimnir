-- =============================================================================
-- Grimnir — Migration 009: training job attempts
-- =============================================================================
-- The orphan reaper fails a running job whose heartbeat went stale and queues
-- a copy. A spec that crashes Nornir every time would cycle forever, so each
-- job records which attempt it is and the job it retries (#85).
-- =============================================================================

ALTER TABLE training_jobs
    ADD COLUMN IF NOT EXISTS attempt SMALLINT NOT NULL DEFAULT 1
        CHECK (attempt >= 1),
    ADD COLUMN IF NOT EXISTS retry_of INTEGER
        REFERENCES training_jobs(id) ON DELETE SET NULL;
