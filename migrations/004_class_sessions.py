"""Migration 004: class sessions (class_sessions table, attendance.session_id).

Checks the database first and applies migrations/004_class_sessions.sql only when:
  * migration 003 is applied (attendance.rollno foreign key + per-day UNIQUE key),
  * the server supports CHECK constraints and UNIQUE generated columns
    (MariaDB 10.2.1+ or MySQL 8.0.16+),
  * teachers.id is the primary key the new foreign key points to.

Safety:
  * Dry run by default; nothing is written without --apply.
  * Refuses databases not ending in "_test" unless --production is given.
  * Never changes or deletes existing attendance rows (they keep session_id = NULL).
  * --rollback removes the table and the column. If a student has two rows on one day
    (a class that met twice), it stops and lists them; --archive-duplicates then MOVES
    the later rows of that day to `attendance_archive` so 003's per-day key fits again.

Usage (DB password is read from the DB_MIGRATION_PASSWORD environment variable):
  python migrations/004_class_sessions.py --database face_attendance_test --port 3307
  python migrations/004_class_sessions.py --database face_attendance_test --port 3307 --apply
  python migrations/004_class_sessions.py --database face_attendance_test --port 3307 --rollback
"""
import argparse
import os
import re
import sys

import mysql.connector

HERE = os.path.dirname(os.path.abspath(__file__))
MIGRATION = '004'

SAME_DAY_DUPLICATES_SQL = """
    SELECT DISTINCT a.id FROM attendance a
    JOIN attendance b ON a.rollno = b.rollno AND a.date = b.date
     AND (b.time < a.time OR (b.time = a.time AND b.id < a.id))
"""


def sql_statements(filename):
    with open(os.path.join(HERE, filename), encoding='utf-8') as f:
        text = f.read()
    for chunk in re.split(r';\s*\n', text):
        statement = '\n'.join(l for l in chunk.splitlines() if not l.strip().startswith('--')).strip()
        if statement:
            yield statement


def scalar(cursor, sql, params=()):
    cursor.execute(sql, params)
    return cursor.fetchone()[0]


def has_index(cursor, table, index):
    return scalar(cursor, "SELECT COUNT(*) FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
                          "AND TABLE_NAME = %s AND INDEX_NAME = %s", (table, index)) > 0


def has_constraint(cursor, name):
    return scalar(cursor, "SELECT COUNT(*) FROM information_schema.TABLE_CONSTRAINTS "
                          "WHERE TABLE_SCHEMA = DATABASE() AND CONSTRAINT_NAME = %s", (name,)) > 0


def has_table(cursor, table):
    return scalar(cursor, "SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() "
                          "AND TABLE_NAME = %s", (table,)) > 0


def has_column(cursor, table, column):
    return scalar(cursor, "SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                          "AND TABLE_NAME = %s AND COLUMN_NAME = %s", (table, column)) > 0


def applied_state(cursor):
    """(complete, partial): complete = every 004 object present and 003's per-day key gone."""
    parts = [has_table(cursor, 'class_sessions'),
             has_column(cursor, 'attendance', 'session_id'),
             has_constraint(cursor, 'fk_attendance_session'),
             has_index(cursor, 'attendance', 'uq_attendance_rollno_session')]
    if all(parts) and not has_index(cursor, 'attendance', 'uq_attendance_rollno_date'):
        return True, True
    return False, any(parts)


def server_supported(version):
    """MariaDB 10.2.1+ or MySQL 8.0.16+ (enforced CHECK constraints)."""
    numbers = tuple(int(n) for n in re.findall(r'\d+', version)[:3])
    if 'mariadb' in version.lower():
        return numbers >= (10, 2, 1)
    return numbers >= (8, 0, 16)


def preflight(cursor):
    problems = []
    version = scalar(cursor, "SELECT VERSION()")
    if not server_supported(version):
        problems.append(f"server {version} is too old (need MariaDB 10.2.1+ or MySQL 8.0.16+)")
    if not (has_constraint(cursor, 'fk_attendance_student') and has_index(cursor, 'attendance', 'uq_attendance_rollno_date')):
        problems.append("migration 003 is not applied (run migrations/003_data_integrity.py first)")
    cursor.execute("SELECT COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE WHERE TABLE_SCHEMA = DATABASE() "
                   "AND TABLE_NAME = 'teachers' AND CONSTRAINT_NAME = 'PRIMARY'")
    if [r[0] for r in cursor.fetchall()] != ['id']:
        problems.append("teachers.id is not the primary key")
    return version, problems


def apply(conn, cursor, args):
    complete, partial = applied_state(cursor)
    if complete:
        print("Migration 004 is already applied. Nothing to do.")
        return
    if partial:
        sys.exit("ABORT: migration 004 is partially applied. Run with --rollback first, then re-apply.")

    version, problems = preflight(cursor)
    print(f"server: {version}")
    if problems:
        for p in problems:
            print(f"  BLOCKING - {p}")
        sys.exit("ABORT: fix the problems above first.")
    rows = scalar(cursor, "SELECT COUNT(*) FROM attendance")
    if not args.apply:
        print(f"DRY RUN: would create class_sessions and add attendance.session_id "
              f"({rows} existing attendance rows keep session_id = NULL). Re-run with --apply to write changes.")
        return

    try:
        for statement in sql_statements('004_class_sessions.sql'):
            cursor.execute(statement)
    except mysql.connector.Error as e:
        sys.exit(f"ERROR while applying: {e}\nRun this script with --rollback to return to the previous state.")

    complete, _ = applied_state(cursor)
    if not complete:
        sys.exit("ERROR: objects missing after apply. Run with --rollback.")
    after = scalar(cursor, "SELECT COUNT(*) FROM attendance")
    if after != rows:
        sys.exit(f"ERROR: attendance row count changed ({rows} -> {after}). Run with --rollback and investigate.")
    print(f"class_sessions created, attendance.session_id added and verified. attendance rows: {after} (unchanged)")


def rollback(conn, cursor, args):
    if has_column(cursor, 'attendance', 'session_id'):
        cursor.execute(SAME_DAY_DUPLICATES_SQL)
        duplicates = [r[0] for r in cursor.fetchall()]
        if duplicates and not args.archive_duplicates:
            sys.exit(f"ABORT: {len(duplicates)} attendance rows are a second record for a student on the same day "
                     f"(ids {duplicates}); migration 003's per-day key cannot be restored. Re-run with "
                     "--archive-duplicates to move them to attendance_archive (the first record of each day is kept).")
        if duplicates:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS attendance_archive (
                    id int NOT NULL, rollno varchar(20) DEFAULT NULL, name varchar(100) DEFAULT NULL,
                    class_name varchar(20) DEFAULT NULL, date date DEFAULT NULL, time time DEFAULT NULL,
                    reason varchar(20) NOT NULL, migration varchar(10) NOT NULL, archived_at datetime NOT NULL,
                    PRIMARY KEY (id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
            """)
            marks = ', '.join(['%s'] * len(duplicates))
            try:
                cursor.execute(f"""
                    INSERT INTO attendance_archive (id, rollno, name, class_name, date, time, reason, migration, archived_at)
                    SELECT id, rollno, name, class_name, date, time, 'same_day', %s, NOW() FROM attendance WHERE id IN ({marks})
                """, (MIGRATION, *duplicates))
                cursor.execute(f"DELETE FROM attendance WHERE id IN ({marks})", tuple(duplicates))
                conn.commit()
            except Exception:
                conn.rollback()
                print("ERROR: archiving rolled back; no rows were moved.")
                raise
            print(f"Moved {len(duplicates)} same-day rows to attendance_archive.")
    for statement in sql_statements('004_class_sessions_rollback.sql'):
        cursor.execute(statement)
    print("class_sessions and attendance.session_id removed; migration 003's per-day key restored.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=3306)
    parser.add_argument('--user', default='root')
    parser.add_argument('--database', required=True)
    parser.add_argument('--apply', action='store_true', help='write changes (default is a dry run)')
    parser.add_argument('--production', action='store_true',
                        help='allow a database whose name does not end in _test')
    parser.add_argument('--rollback', action='store_true')
    parser.add_argument('--archive-duplicates', action='store_true',
                        help='with --rollback: move second same-day rows to attendance_archive')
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
            rollback(conn, cursor, args)
        else:
            apply(conn, cursor, args)
    finally:
        cursor.close()
        conn.close()


if __name__ == '__main__':
    main()
