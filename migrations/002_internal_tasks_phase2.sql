BEGIN;
ALTER TABLE internal_tasks ALTER COLUMN due_date DROP NOT NULL;
ALTER TABLE internal_tasks ADD COLUMN IF NOT EXISTS next_followup_date date;
ALTER TABLE internal_tasks ADD COLUMN IF NOT EXISTS assignment_group uuid;
ALTER TABLE internal_task_recurrences ADD COLUMN IF NOT EXISTS assignment_group uuid;
ALTER TABLE internal_task_recurrences ADD COLUMN IF NOT EXISTS deadline_offset_days integer;
ALTER TABLE internal_task_recurrences ADD COLUMN IF NOT EXISTS reminder_offset_days integer;
ALTER TABLE internal_task_recurrences ADD COLUMN IF NOT EXISTS phase2_dates boolean NOT NULL DEFAULT false;
ALTER TABLE users ADD COLUMN IF NOT EXISTS module_access text NOT NULL DEFAULT 'both' CHECK (module_access IN ('payment','task','both'));
CREATE TABLE IF NOT EXISTS internal_task_read_receipts (
 task_id bigint NOT NULL REFERENCES internal_tasks(id) ON DELETE RESTRICT,
 user_id integer NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
 last_read_comment_id bigint NOT NULL DEFAULT 0,
 updated_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(task_id,user_id)
);
CREATE INDEX IF NOT EXISTS it_followup_idx ON internal_tasks(assignee_id,next_followup_date) WHERE archived_at IS NULL;
CREATE INDEX IF NOT EXISTS it_assignment_group_idx ON internal_tasks(assignment_group) WHERE assignment_group IS NOT NULL;
COMMIT;
