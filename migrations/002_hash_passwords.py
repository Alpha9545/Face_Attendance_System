"""Migration 002: replace plain-text passwords with Werkzeug hashes.

Prerequisite: 001_widen_password_columns.sql has been applied.

Safety:
  * Dry run by default; nothing is written without --apply.
  * Refuses databases not ending in "_test" unless --production is given.
  * Copies the current plain-text values into a backup table before changing
    anything, so the migration can be rolled back with --rollback <table>.
    That table contains plain-text passwords: DROP it once logins are verified.
  * All hashes are verified inside the transaction before COMMIT; any failure
    rolls everything back.
  * Idempotent: rows that are already hashed are skipped.

Usage (DB password is read from the DB_MIGRATION_PASSWORD environment variable):
  python migrations/002_hash_passwords.py --database face_attendance_test --port 3307
  python migrations/002_hash_passwords.py --database face_attendance_test --port 3307 --apply
  python migrations/002_hash_passwords.py --database face_attendance_test --port 3307 \
      --rollback password_backup_20261218_120000
"""
import argparse
import os
import sys
from datetime import datetime

import mysql.connector
from werkzeug.security import check_password_hash

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from passwords import hash_password, is_hashed, MIN_PASSWORD_COLUMN_LENGTH  # noqa: E402

TABLES = ('admin', 'teachers', 'students')


def connect(args):
    return mysql.connector.connect(
        host=args.host, port=args.port, user=args.user,
        password=os.environ.get('DB_MIGRATION_PASSWORD', ''),
        database=args.database, autocommit=False,
    )


def check_columns(cursor):
    cursor.execute("""
        SELECT TABLE_NAME, CHARACTER_MAXIMUM_LENGTH FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE() AND COLUMN_NAME = 'password'
    """)
    widths = dict(cursor.fetchall())
    narrow = [t for t in TABLES if (widths.get(t) or 0) < MIN_PASSWORD_COLUMN_LENGTH]
    if narrow:
        sys.exit(f"ABORT: password column too narrow in {narrow}; apply 001_widen_password_columns.sql first.")


def pending_rows(cursor):
    pending = []
    for table in TABLES:
        cursor.execute(f"SELECT id, password FROM `{table}` WHERE password IS NOT NULL")
        for row_id, password in cursor.fetchall():
            if not is_hashed(password):
                pending.append((table, row_id, password))
    return pending


def apply(conn, cursor):
    check_columns(cursor)
    pending = pending_rows(cursor)
    print(f"Rows needing hashing: {len(pending)} "
          + str({t: sum(1 for p in pending if p[0] == t) for t in TABLES}))
    if not pending:
        print("Nothing to do.")
        return

    backup = 'password_backup_' + datetime.now().strftime('%Y%m%d_%H%M%S')
    cursor.execute(f"""
        CREATE TABLE `{backup}` (
            source_table varchar(20) NOT NULL,
            row_id int NOT NULL,
            password varchar(255) NOT NULL,
            PRIMARY KEY (source_table, row_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
    """)
    cursor.executemany(f"INSERT INTO `{backup}` (source_table, row_id, password) VALUES (%s, %s, %s)", pending)
    conn.commit()
    print(f"Backup of {len(pending)} plain-text values written to table `{backup}`.")

    try:
        # autocommit is off: everything up to commit() is one transaction
        for table, row_id, plain in pending:
            cursor.execute(f"UPDATE `{table}` SET password = %s WHERE id = %s AND password = %s",
                           (hash_password(plain), row_id, plain))
            if cursor.rowcount != 1:
                raise RuntimeError(f"{table} id={row_id} changed during migration")
        # Verify every new hash against the original value before committing
        for table, row_id, plain in pending:
            cursor.execute(f"SELECT password FROM `{table}` WHERE id = %s", (row_id,))
            stored = cursor.fetchone()[0]
            if not (is_hashed(stored) and check_password_hash(stored, plain)):
                raise RuntimeError(f"verification failed for {table} id={row_id}")
        conn.commit()
    except Exception:
        conn.rollback()
        print("ERROR: migration rolled back; no passwords were changed.")
        raise

    print(f"Hashed and verified {len(pending)} passwords.")
    print(f"After confirming logins work, remove the plain-text backup:  DROP TABLE `{backup}`;")


def rollback(conn, cursor, backup):
    if not backup.startswith('password_backup_'):
        sys.exit("ABORT: rollback table must be a password_backup_* table created by this script.")
    cursor.execute(f"SELECT source_table, row_id, password FROM `{backup}`")
    rows = cursor.fetchall()
    try:
        # autocommit is off: everything up to commit() is one transaction
        for table, row_id, plain in rows:
            if table not in TABLES:
                raise RuntimeError(f"unexpected table {table!r} in backup")
            cursor.execute(f"UPDATE `{table}` SET password = %s WHERE id = %s", (plain, row_id))
        conn.commit()
    except Exception:
        conn.rollback()
        print("ERROR: rollback aborted; nothing was changed.")
        raise
    print(f"Restored {len(rows)} passwords from `{backup}`. The backup table was kept.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=3306)
    parser.add_argument('--user', default='root')
    parser.add_argument('--database', required=True)
    parser.add_argument('--apply', action='store_true', help='write changes (default is a dry run)')
    parser.add_argument('--production', action='store_true',
                        help='allow a database whose name does not end in _test')
    parser.add_argument('--rollback', metavar='BACKUP_TABLE', help='restore passwords from a backup table')
    args = parser.parse_args()

    if not args.database.endswith('_test') and not args.production:
        sys.exit(f"ABORT: '{args.database}' does not look like a test database. "
                 "Back it up, then re-run with --production if you really mean it.")

    conn = connect(args)
    cursor = conn.cursor()
    try:
        if args.rollback:
            rollback(conn, cursor, args.rollback)
        elif args.apply:
            apply(conn, cursor)
        else:
            check_columns(cursor)
            pending = pending_rows(cursor)
            print(f"DRY RUN: {len(pending)} rows would be hashed "
                  + str({t: sum(1 for p in pending if p[0] == t) for t in TABLES})
                  + ". Re-run with --apply to write changes.")
    finally:
        cursor.close()
        conn.close()


if __name__ == '__main__':
    main()
