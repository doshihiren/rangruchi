BEGIN;
ALTER TABLE internal_task_recurrences ADD COLUMN IF NOT EXISTS reminder_time time without time zone;
ALTER TABLE internal_tasks ADD COLUMN IF NOT EXISTS reminder_time time without time zone;
COMMIT;
