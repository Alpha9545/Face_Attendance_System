-- Rollback for migration 003 (MariaDB syntax: DROP ... IF EXISTS, so it is safe to re-run
-- and works after a partially applied migration).
--
-- Run through:  python migrations/003_data_integrity.py --database <db> --rollback
-- which also restores any attendance rows that migration 003 archived.

ALTER TABLE `attendance` DROP FOREIGN KEY IF EXISTS `fk_attendance_student`;

ALTER TABLE `attendance`
  DROP INDEX IF EXISTS `uq_attendance_rollno_date`,
  DROP INDEX IF EXISTS `idx_attendance_date`,
  MODIFY `rollno` varchar(20) DEFAULT NULL,
  MODIFY `date` date DEFAULT NULL,
  MODIFY `time` time DEFAULT NULL;

ALTER TABLE `students`
  DROP INDEX IF EXISTS `uq_students_rollno`,
  DROP INDEX IF EXISTS `uq_students_student_id`,
  DROP INDEX IF EXISTS `idx_students_class_name`,
  MODIFY `rollno` varchar(20) DEFAULT NULL,
  MODIFY `student_id` varchar(100) DEFAULT NULL;
