-- Migration 004: class sessions (teacher starts/ends a class; attendance belongs to a session).
-- MariaDB 10.2.1+ / MySQL 8.0.16+ (generated columns with a UNIQUE index, CHECK constraints).
--
-- DO NOT run this file directly. Run it through the checker, which verifies that
-- migration 003 is applied and the server is new enough, and verifies the result:
--   python migrations/004_class_sessions.py --database <db> [--apply]
--
-- Take a backup first:  mysqldump -u <user> -p <db> > backup_before_004.sql
-- Rollback:             migrations/004_class_sessions_rollback.sql (via the same script, --rollback)

-- Fail loudly instead of silently converting data
SET SESSION sql_mode = 'STRICT_ALL_TABLES';

-- One row per class session. Times are the app server's local clock (the same clock that
-- has always written attendance.date/time), stored as DATETIME without a time zone.
CREATE TABLE `class_sessions` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  -- Unguessable public identifier for the session (uuid4 hex), separate from the row id
  `session_uid` char(32) NOT NULL,
  -- Same values as students.class_name / teachers.class_name (FY, SY, TY)
  `class_name` varchar(20) NOT NULL,
  `teacher_id` int(11) NOT NULL,
  `status` enum('ACTIVE','ENDED') NOT NULL DEFAULT 'ACTIVE',
  `started_at` datetime NOT NULL,
  `ended_at` datetime DEFAULT NULL,
  -- Who ended it: 'teacher:<username>' or 'admin:<username>'
  `ended_by` varchar(80) DEFAULT NULL,
  `created_at` datetime NOT NULL,
  `updated_at` datetime NOT NULL,
  -- Equals class_name while the session is ACTIVE and NULL afterwards. A UNIQUE index
  -- allows any number of NULLs, so this enforces "at most one ACTIVE session per class"
  -- in the database itself (MariaDB has no partial indexes).
  `active_class` varchar(20) GENERATED ALWAYS AS (IF(`status` = 'ACTIVE', `class_name`, NULL)) STORED,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_class_sessions_uid` (`session_uid`),
  UNIQUE KEY `uq_class_sessions_one_active` (`active_class`),
  KEY `idx_class_sessions_class_started` (`class_name`, `started_at`),
  KEY `idx_class_sessions_teacher` (`teacher_id`),
  CONSTRAINT `fk_class_sessions_teacher` FOREIGN KEY (`teacher_id`)
      REFERENCES `teachers` (`id`) ON UPDATE CASCADE ON DELETE RESTRICT,
  -- ACTIVE sessions have no end; ENDED sessions have an end that is not before the start
  CONSTRAINT `chk_class_sessions_end` CHECK (
      (`status` = 'ACTIVE' AND `ended_at` IS NULL)
      OR (`status` = 'ENDED' AND `ended_at` IS NOT NULL AND `ended_at` >= `started_at`))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

-- Attendance rows record the session they were marked in. Existing rows keep NULL
-- (history from before sessions existed is preserved unchanged).
-- One record per student per session (replaces "one per student per day", so a class can
-- meet twice a day or be restarted after being ended by mistake).
ALTER TABLE `attendance`
  ADD COLUMN `session_id` int(11) DEFAULT NULL AFTER `time`,
  ADD UNIQUE KEY `uq_attendance_rollno_session` (`rollno`, `session_id`),
  ADD KEY `idx_attendance_session` (`session_id`),
  ADD CONSTRAINT `fk_attendance_session` FOREIGN KEY (`session_id`)
      REFERENCES `class_sessions` (`id`) ON UPDATE CASCADE ON DELETE RESTRICT;

-- Separate statement: the roll number foreign key (migration 003) now uses
-- uq_attendance_rollno_session as its index, so the per-day key can go.
ALTER TABLE `attendance` DROP INDEX `uq_attendance_rollno_date`;
