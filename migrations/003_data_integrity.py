"""Migration 003: data integrity (UNIQUE keys, NOT NULL, foreign key, indexes).

Checks the data first and applies migrations/003_data_integrity.sql only if every
constraint can be satisfied.

Safety:
  * Dry run by default; nothing is written without --apply.
  * Refuses databases not ending in "_test" unless --production is given.
  * Never deletes data. Rows that would violate a constraint are only touched when
    you explicitly ask, and are MOVED to the `attendance_archive` table:
      --archive-duplicates  extra attendance rows for the same student on the same
                            day (the earliest record of the day is kept)
      --archive-orphans     attendance rows whose roll number has no student record
  * Duplicate or missing roll numbers / student IDs in `students` are never fixed
    automatically; the script stops and lists them.
  * --rollback drops the constraints and moves archived rows back into `attendance`.

Usage (DB password is read from the DB_MIGRATION_PASSWORD environment variable):
  python migrations/003_data_integrity.py --database face_attendance_test --port 3307
  python migrations/003_data_integrity.py --database face_attendance_test --port 3307 \
      --archive-duplicates --archive-orphans --apply
  python migrations/003_data_integrity.py --database face_attendance_test --port 3307 --rollback
"""
import argparse
import os
import re
import sys

import mysql.connector

HERE = os.path.dirname(os.path.abspath(__file__))
MIGRATION = '003'

ORPHANS_SQL = """
    SELECT a.id FROM attendance a LEFT JOIN students s ON a.rollno = s.rollno WHERE s.id IS NULL
"""
# Every row that has an earlier row for the same student and day (keeps the first check-in)
DUPLICATES_SQL = """
    SELECT DISTINCT a.id FROM attendance a
    JOIN attendance b ON a.rollno = b.rollno AND a.date = b.date
     AND (b.time < a.time OR (b.time = a.time AND b.id < a.id))
"""
BLOCKING_CHECKS = {
    'students with empty roll number or student ID':
        "SELECT id, rollno, student_id FROM students WHERE rollno IS NULL OR rollno = '' "
        "OR student_id IS NULL OR student_id = ''",
    'roll numbers used by more than one student':
        "SELECT rollno, COUNT(*) FROM students GROUP BY rollno HAVING COUNT(*) > 1",
    'student IDs used by more than one student':
        "SELECT student_id, COUNT(*) FROM students GROUP BY student_id HAVING COUNT(*) > 1",
    'attendance rows with empty roll number, date or time':
        "SELECT id FROM attendance WHERE rollno IS NULL OR date IS NULL OR time IS NULL",
}
EXPECTED = {
    ('students', 'uq_students_rollno'), ('students', 'uq_students_student_id'),
    ('students', 'idx_students_class_name'), ('attendance', 'uq_attendance_rollno_date'),
    ('attendance', 'idx_attendance_date'),
}


def sql_statements(filename):
    with open(os.path.join(HERE, filename), encoding='utf-8') as f:
        text = f.read()
    for chunk in re.split(r';\s*\n', text):
        statement = '\n'.join(l for l in chunk.splitlines() if not l.strip().startswith('--')).strip()
        if statement:
            yield statement


def ids(cursor, sql):
    cursor.execute(sql)
    return [row[0] for row in cursor.fetchall()]


def applied_state(cursor):
    cursor.execute("SELECT TABLE_NAME, INDEX_NAME FROM information_schema.STATISTICS "
                   "WHERE TABLE_SCHEMA = DATABASE()")
    indexes = set(cursor.fetchall())
    cursor.execute("SELECT COUNT(*) FROM information_schema.TABLE_CONSTRAINTS WHERE TABLE_SCHEMA = DATABASE() "
                   "AND CONSTRAINT_NAME = 'fk_attendance_student' AND CONSTRAINT_TYPE = 'FOREIGN KEY'")
    has_fk = cursor.fetchone()[0] == 1
    present = EXPECTED & indexes
    return has_fk and present == EXPECTED, bool(present) or has_fk


def report(cursor):
    blocking = {}
    for label, sql in BLOCKING_CHECKS.items():
        cursor.execute(sql)
        rows = cursor.fetchall()
        if rows:
            blocking[label] = rows
    orphans = ids(cursor, ORPHANS_SQL)
    duplicates = ids(cursor, DUPLICATES_SQL)
    return blocking, orphans, duplicates


def archive(cursor, row_ids, reason):
    if not row_ids:
        return 0
    marks = ', '.join(['%s'] * len(row_ids))
    cursor.execute(f"""
        INSERT INTO attendance_archive (id, rollno, name, class_name, date, time, reason, migration, archived_at)
        SELECT id, rollno, name, class_name, date, time, %s, %s, NOW() FROM attendance WHERE id IN ({marks})
    """, (reason, MIGRATION, *row_ids))
    moved = cursor.rowcount
    cursor.execute(f"DELETE FROM attendance WHERE id IN ({marks})", tuple(row_ids))
    if cursor.rowcount != moved or moved != len(row_ids):
        raise RuntimeError(f"archive count mismatch for {reason}")
    return moved


def apply(conn, cursor, args):
    complete, partial = applied_state(cursor)
    if complete:
        print("Migration 003 is already applied. Nothing to do.")
        return
    if partial:
        sys.exit("ABORT: migration 003 is partially applied. Run with --rollback first, then re-apply.")

    blocking, orphans, duplicates = report(cursor)
    cursor.execute("SELECT COUNT(*) FROM attendance")
    total = cursor.fetchone()[0]
    print(f"attendance rows: {total}; orphan rows: {len(orphans)}; extra same-day rows: {len(duplicates)}")
    if blocking:
        for label, rows in blocking.items():
            print(f"  BLOCKING - {label}: {rows}")
        sys.exit("ABORT: fix the students/attendance rows above by hand (they need a human decision).")
    if orphans and not args.archive_orphans:
        sys.exit(f"ABORT: {len(orphans)} attendance rows belong to no student (ids {orphans}). "
                 "Re-run with --archive-orphans to move them to attendance_archive.")
    if duplicates and not args.archive_duplicates:
        sys.exit(f"ABORT: {len(duplicates)} extra same-day attendance rows (ids {duplicates}). "
                 "Re-run with --archive-duplicates to move them to attendance_archive (earliest kept).")

    if not args.apply:
        print(f"DRY RUN: would archive {len(orphans)} orphan and up to {len(duplicates)} duplicate rows, "
              "then add the constraints. Re-run with --apply to write changes.")
        return

    if orphans or duplicates:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS attendance_archive (
                id int NOT NULL,
                rollno varchar(20) DEFAULT NULL,
                name varchar(100) DEFAULT NULL,
                class_name varchar(20) DEFAULT NULL,
                date date DEFAULT NULL,
                time time DEFAULT NULL,
                reason varchar(20) NOT NULL,
                migration varchar(10) NOT NULL,
                archived_at datetime NOT NULL,
                PRIMARY KEY (id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
        """)
        try:
            # autocommit is off: everything up to commit() is one transaction
            moved_orphans = archive(cursor, ids(cursor, ORPHANS_SQL), 'orphan')
            moved_dups = archive(cursor, ids(cursor, DUPLICATES_SQL), 'duplicate')
            if ids(cursor, ORPHANS_SQL) or ids(cursor, DUPLICATES_SQL):
                raise RuntimeError("violations remain after archiving")
            conn.commit()
        except Exception:
            conn.rollback()
            print("ERROR: archiving rolled back; no rows were moved.")
            raise
        print(f"Moved {moved_orphans} orphan and {moved_dups} duplicate rows to attendance_archive.")

    try:
        for statement in sql_statements('003_data_integrity.sql'):
            cursor.execute(statement)
    except mysql.connector.Error as e:
        sys.exit(f"ERROR while adding constraints: {e}\n"
                 "Run this script with --rollback to return to the previous state.")

    complete, _ = applied_state(cursor)
    if not complete:
        sys.exit("ERROR: constraints missing after apply. Run with --rollback.")
    cursor.execute("SELECT COUNT(*) FROM attendance")
    print(f"Constraints and indexes added and verified. attendance rows now: {cursor.fetchone()[0]}")


def rollback(conn, cursor):
    for statement in sql_statements('003_data_integrity_rollback.sql'):
        cursor.execute(statement)
    print("Constraints and indexes removed.")
    cursor.execute("SHOW TABLES LIKE 'attendance_archive'")
    if not cursor.fetchone():
        return
    try:
        cursor.execute("""
            INSERT INTO attendance (id, rollno, name, class_name, date, time)
            SELECT id, rollno, name, class_name, date, time FROM attendance_archive
            WHERE migration = %s AND id NOT IN (SELECT id FROM attendance)
        """, (MIGRATION,))
        restored = cursor.rowcount
        cursor.execute("DELETE FROM attendance_archive WHERE migration = %s "
                       "AND id IN (SELECT id FROM attendance)", (MIGRATION,))
        conn.commit()
    except Exception:
        conn.rollback()
        print("ERROR: restoring archived rows failed; archive left untouched.")
        raise
    print(f"Restored {restored} archived attendance rows.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=3306)
    parser.add_argument('--user', default='root')
    parser.add_argument('--database', required=True)
    parser.add_argument('--apply', action='store_true', help='write changes (default is a dry run)')
    parser.add_argument('--archive-duplicates', action='store_true')
    parser.add_argument('--archive-orphans', action='store_true')
    parser.add_argument('--production', action='store_true',
                        help='allow a database whose name does not end in _test')
    parser.add_argument('--rollback', action='store_true')
    args = parser.parse_args()

    if not args.database.endswith('_test') and not args.production:
        sys.exit(f"ABORT: '{args.database}' does not look like a test database. "
                 "Back it up, then re-run with --production if you really mean it.")

    conn = mysql.connector.connect(host=args.host, port=args.port, user=args.user,
                                   password=os.environ.get('DB_MIGRATION_PASSWORD', ''),
                                   database=args.database, autocommit=False)
    cursor = conn.cursor()
    try:
        if args.rollback:
            rollback(conn, cursor)
        else:
            apply(conn, cursor, args)
    finally:
        cursor.close()
        conn.close()


if __name__ == '__main__':
    main()
