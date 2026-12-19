-- Migration 003: data integrity constraints and indexes (MariaDB 10.4+ / MySQL 8).
--
-- DO NOT run this file directly. Run it through the checker, which first verifies the
-- data can satisfy every constraint (and, only if you ask, archives offending rows):
--   python migrations/003_data_integrity.py --database <db> [--archive-duplicates] [--archive-orphans]
--
-- Take a backup first:  mysqldump -u <user> -p <db> > backup_before_003.sql
-- Rollback:             migrations/003_data_integrity_rollback.sql (via the same script, --rollback)

-- Fail loudly instead of silently converting data
SET SESSION sql_mode = 'STRICT_ALL_TABLES';

-- Students: one record per roll number and per student ID; class filter index for teachers
ALTER TABLE `students`
  MODIFY `rollno` varchar(20) NOT NULL,
  MODIFY `student_id` varchar(100) NOT NULL,
  ADD UNIQUE KEY `uq_students_rollno` (`rollno`),
  ADD UNIQUE KEY `uq_students_student_id` (`student_id`),
  ADD KEY `idx_students_class_name` (`class_name`);

-- Attendance: at most one record per student per day; date index for "today" and date filters;
-- every record must belong to a registered student
ALTER TABLE `attendance`
  MODIFY `rollno` varchar(20) NOT NULL,
  MODIFY `date` date NOT NULL,
  MODIFY `time` time NOT NULL,
  ADD UNIQUE KEY `uq_attendance_rollno_date` (`rollno`, `date`),
  ADD KEY `idx_attendance_date` (`date`),
  ADD CONSTRAINT `fk_attendance_student` FOREIGN KEY (`rollno`)
      REFERENCES `students` (`rollno`) ON UPDATE CASCADE ON DELETE RESTRICT;
