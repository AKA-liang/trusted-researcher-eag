-- Keep the persisted task state machine aligned with the API/controller.
-- PostgreSQL names this inline constraint research_task_status_check.
ALTER TABLE research_task
    DROP CONSTRAINT IF EXISTS research_task_status_check;

ALTER TABLE research_task
    ADD CONSTRAINT research_task_status_check
    CHECK (
        status IN (
            'created',
            'queued',
            'intake',
            'running',
            'paused',
            'review',
            'completed',
            'failed',
            'archived'
        )
    );
