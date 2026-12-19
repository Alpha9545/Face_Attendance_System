-- Rollback of migration 004 (MariaDB syntax, like the 003 rollback).
-- Run through: python migrations/004_class_sessions.py --database <db> --rollback
-- The script first checks that no student has two attendance rows on one day (possible
-- once a class met twice a day); the per-day UNIQUE key of migration 003 could not be
-- restored otherwise. Attendance rows are kept; only their session link is removed.

ALTER TABLE `attendance` DROP FOREIGN KEY IF EXISTS `fk_attendance_session`;

-- Restore migration 003's "one record per student per day" key before dropping the
-- per-session key, so the roll number foreign key always has an index to use.
ALTER TABLE `attendance` ADD UNIQUE KEY IF NOT EXISTS `uq_attendance_rollno_date` (`rollno`, `date`);

ALTER TABLE `attendance`
  DROP INDEX IF EXISTS `uq_attendance_rollno_session`,
  DROP INDEX IF EXISTS `idx_attendance_session`,
  DROP COLUMN IF EXISTS `session_id`;

DROP TABLE IF EXISTS `class_sessions`;
