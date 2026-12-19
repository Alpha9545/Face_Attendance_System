-- Migration 001: widen password columns so Werkzeug hashes (~160 chars) fit.
-- Non-destructive: only increases VARCHAR length; existing values are kept as-is.
-- Must be applied BEFORE deploying the Phase 2 code and BEFORE 002_hash_passwords.py.
--
-- Run against a TEST database first, and take a backup before running on production:
--   mysqldump -u <user> -p face_attendance > backup_before_001.sql

-- Fail loudly instead of silently truncating data
SET SESSION sql_mode = 'STRICT_ALL_TABLES';

ALTER TABLE `admin`    MODIFY `password` varchar(255) NOT NULL;
ALTER TABLE `teachers` MODIFY `password` varchar(255) NOT NULL;
ALTER TABLE `students` MODIFY `password` varchar(255) DEFAULT NULL;

-- Verify: all three should report 255
SELECT TABLE_NAME, CHARACTER_MAXIMUM_LENGTH
FROM information_schema.COLUMNS
WHERE TABLE_SCHEMA = DATABASE() AND COLUMN_NAME = 'password';
