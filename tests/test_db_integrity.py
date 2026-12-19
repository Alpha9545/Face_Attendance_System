"""Phase 5 integration test: migration 003 and duplicate-safe attendance on a real
MySQL/MariaDB TEST server. Skipped unless FA_TEST_DB_PORT is set.

Creates its own throwaway database (fa_int_<pid>_test), never touches any other
database, and drops the throwaway database at the end.
"""
import os
import subprocess
import sys
import threading
import unittest
from datetime import date, datetime, time
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_ROOT)

import mysql.connector  # noqa: E402

import app as appmod  # noqa: E402
from test_db_integration import HOST, PORT, USER, PASSWORD, run_sql_file  # noqa: E402

DB_NAME = f'fa_int_{os.getpid()}_test'
TODAY = datetime.now().date()


def conn_to(database=DB_NAME):
    return mysql.connector.connect(host=HOST, port=int(PORT), user=USER, password=PASSWORD, database=database)


def migrate(*extra):
    env = dict(os.environ, DB_MIGRATION_PASSWORD=PASSWORD)
    return subprocess.run([sys.executable, 'migrations/003_data_integrity.py', '--host', HOST, '--port', PORT,
                           '--user', USER, '--database', DB_NAME, *extra],
                          capture_output=True, text=True, env=env, cwd=PROJECT_ROOT)


@unittest.skipUnless(PORT, 'set FA_TEST_DB_PORT to run DB integration tests')
class DataIntegrityMigrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        conn = conn_to(None)
        cur = conn.cursor()
        cur.execute(f'CREATE DATABASE `{DB_NAME}` CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci')
        cur.execute(f'USE `{DB_NAME}`')
        run_sql_file(cur, os.path.join(PROJECT_ROOT, 'face_attendance.sql'))
        # Same kinds of problems as the real database: same-day duplicates and an orphan
        cur.execute("INSERT INTO students (rollno, name, class_name, password, student_id) VALUES "
                    "('7001', 'Int One', 'FY', 'x', 'INT7001'), ('7002', 'Int Two', 'FY', 'x', 'INT7002')")
        cur.executemany("INSERT INTO attendance (rollno, name, class_name, date, time) VALUES (%s, %s, 'FY', %s, %s)", [
            ('7001', 'Int One', TODAY, '09:00:00'),
            ('7001', 'Int One', TODAY, '09:05:00'),
            ('7001', 'Int One', TODAY, '08:55:00'),     # earliest of the day -> kept
            ('7002', 'Int Two', date(2025, 1, 2), '10:00:00'),
            ('9999', 'Gone', TODAY, '09:10:00'),         # orphan: no such student
        ])
        conn.commit()
        cur.close()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        conn = conn_to(None)
        conn.cursor().execute(f'DROP DATABASE IF EXISTS `{DB_NAME}`')  # throwaway DB created above
        conn.close()

    def q(self, sql, params=()):
        conn = conn_to()
        cur = conn.cursor()
        cur.execute(sql, params)
        rows = cur.fetchall()
        conn.close()
        return rows

    def snapshot(self):
        return self.q('SELECT id, rollno, date, time FROM attendance ORDER BY id')

    def admin_counts(self):
        appmod.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        appmod.limiter.enabled = False
        client = appmod.app.test_client()
        with client.session_transaction() as sess:
            sess['admin_username'] = 'it'
        with mock.patch.object(appmod, 'get_connection', conn_to):
            html = client.get('/admin/dashboard').get_data(as_text=True)
        import re
        return re.search(r'data: \[(-?\d+), (-?\d+)\]', html).groups()

    def test_migration_lifecycle(self):
        original = self.snapshot()
        total_students = self.q('SELECT COUNT(*) FROM students')[0][0]

        # 0. Even before the migration, "present today" counts distinct registered students:
        #    the 3 duplicate rows for 7001 and the orphan are not counted, absent is not negative
        present, absent = self.admin_counts()
        self.assertEqual(int(present), 1)
        self.assertEqual(int(absent), total_students - 1)

        # 1. Without explicit flags the migration refuses and changes nothing
        result = migrate('--apply')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--archive-orphans', result.stderr + result.stdout)
        result = migrate('--archive-orphans', '--apply')
        self.assertIn('--archive-duplicates', result.stderr + result.stdout)
        self.assertEqual(self.snapshot(), original)

        # 2. A duplicate student is never auto-fixed, even with both flags
        conn = conn_to()
        cur = conn.cursor()
        cur.execute("INSERT INTO students (rollno, name, class_name, password, student_id) "
                    "VALUES ('7001', 'Clash', 'FY', 'x', 'INT7999')")
        clash_id = cur.lastrowid
        conn.commit()
        result = migrate('--archive-duplicates', '--archive-orphans', '--apply')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('roll numbers used by more than one student', result.stdout)
        self.assertEqual(self.snapshot(), original)
        cur.execute('DELETE FROM students WHERE id = %s', (clash_id,))  # remove our own test row
        conn.commit()
        conn.close()

        # 3. Dry run with flags changes nothing
        result = migrate('--archive-duplicates', '--archive-orphans')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('DRY RUN', result.stdout)
        self.assertEqual(self.snapshot(), original)

        # 4. Apply: offending rows moved (not lost), earliest same-day row kept, constraints added
        result = migrate('--archive-duplicates', '--archive-orphans', '--apply')
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        # 2 duplicates added above + 1 already in the seed dump (5950 on 2025-07-26)
        self.assertIn('Moved 1 orphan and 3 duplicate rows', result.stdout)
        kept = self.q("SELECT time FROM attendance WHERE rollno = '7001' AND date = %s", (TODAY,))
        self.assertEqual(kept, [(self._td(time(8, 55)),)])
        archived = self.q('SELECT reason, COUNT(*) FROM attendance_archive GROUP BY reason ORDER BY reason')
        self.assertEqual(archived, [('duplicate', 3), ('orphan', 1)])
        self.assertEqual(len(self.snapshot()) + 4, len(original))   # nothing lost: 4 moved

        # 5. Idempotent
        self.assertIn('already applied', migrate('--apply').stdout)

        # 6. The database now enforces the rules itself
        conn = conn_to()
        cur = conn.cursor()
        for sql, params, errno in [
            ("INSERT INTO attendance (rollno, name, class_name, date, time) VALUES ('7001','x','FY',%s,'12:00:00')", (TODAY,), 1062),
            ("INSERT INTO attendance (rollno, name, class_name, date, time) VALUES ('8888','x','FY',%s,'12:00:00')", (TODAY,), 1452),
            ("INSERT INTO students (rollno, name, class_name, password, student_id) VALUES ('7002','x','FY','x','NEWID')", (), 1062),
            ("INSERT INTO students (rollno, name, class_name, password, student_id) VALUES ('7003','x','FY','x','INT7001')", (), 1062),
        ]:
            with self.subTest(sql=sql[:40], errno=errno):
                with self.assertRaises(mysql.connector.IntegrityError) as ctx:
                    cur.execute(sql, params)
                self.assertEqual(ctx.exception.errno, errno)
                conn.rollback()
        conn.close()

        # 7. Concurrent inserts for the same student and day: migration 003's UNIQUE key lets
        #    exactly one through. (The app now records attendance per class session -
        #    migration 004, covered in test_class_sessions.py - so this drives the key directly.)
        now = datetime.now()
        results, errors = [], []
        barrier = threading.Barrier(10)

        def worker():
            conn = conn_to()
            cur = conn.cursor()
            try:
                barrier.wait()
                cur.execute("INSERT INTO attendance (rollno, name, class_name, date, time) "
                            "VALUES ('7002', 'Int Two', 'FY', %s, %s)", (now.date(), now.strftime('%H:%M:%S')))
                conn.commit()
                results.append(True)
            except mysql.connector.IntegrityError as e:
                results.append(e.errno)
            except Exception as e:  # pragma: no cover - reported below
                errors.append(e)
            finally:
                conn.close()
        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results, key=str), [1062] * 9 + [True])
        self.assertEqual(self.q("SELECT COUNT(*) FROM attendance WHERE rollno = '7002' AND date = %s",
                                (now.date(),))[0][0], 1)

        # 8. A second row for that student and day is refused by the database itself
        conn = conn_to()
        cur = conn.cursor()
        with self.assertRaises(mysql.connector.IntegrityError) as ctx:
            cur.execute("INSERT INTO attendance (rollno, name, class_name, date, time) "
                        "VALUES ('7002', 'Int Two', 'FY', %s, '23:59:00')", (now.date(),))
        self.assertEqual(ctx.exception.errno, 1062)
        conn.rollback()
        conn.close()

        # 9. Rollback: constraints removed, archived rows moved back, archive emptied
        before_rollback = len(self.snapshot())
        result = migrate('--rollback')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.snapshot()), before_rollback + 4)
        self.assertEqual(self.q('SELECT COUNT(*) FROM attendance_archive')[0][0], 0)
        original_ids = {row[0] for row in original}
        self.assertTrue(original_ids <= {row[0] for row in self.snapshot()})
        self.assertEqual(self.q("SELECT COUNT(*) FROM information_schema.TABLE_CONSTRAINTS WHERE "
                                "TABLE_SCHEMA = %s AND CONSTRAINT_NAME = 'fk_attendance_student'", (DB_NAME,))[0][0], 0)

        # 10. Re-applying after a rollback works
        result = migrate('--archive-duplicates', '--archive-orphans', '--apply')
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    @staticmethod
    def _td(t):
        from datetime import timedelta
        return timedelta(hours=t.hour, minutes=t.minute, seconds=t.second)


if __name__ == '__main__':
    unittest.main()
