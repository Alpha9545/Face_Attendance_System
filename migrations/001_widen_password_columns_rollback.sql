-- Rollback for migration 001: shrink password columns back to varchar(100).
--
-- ONLY valid while passwords are still plain text, i.e. before 002_hash_passwords.py
-- was applied, or after it was rolled back with:
--   python migrations/002_hash_passwords.py --rollback <backup_table> ...
--
-- Strict mode makes the ALTER fail (instead of truncating hashes) if any value is
-- longer than 100 characters. Check first; this must return 0:
--   SELECT (SELECT COUNT(*) FROM admin    WHERE CHAR_LENGTH(password) > 100)
--        + (SELECT COUNT(*) FROM teachers WHERE CHAR_LENGTH(password) > 100)
--        + (SELECT COUNT(*) FROM students WHERE CHAR_LENGTH(password) > 100);

SET SESSION sql_mode = 'STRICT_ALL_TABLES';

ALTER TABLE `admin`    MODIFY `password` varchar(100) NOT NULL;
ALTER TABLE `teachers` MODIFY `password` varchar(100) NOT NULL;
ALTER TABLE `students` MODIFY `password` varchar(100) DEFAULT NULL;
