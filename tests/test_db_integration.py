"""Phase 2 integration test against a real MySQL/MariaDB TEST server.

Skipped unless FA_TEST_DB_PORT is set. Creates its own throwaway database
(fa_it_<pid>_test) from face_attendance.sql, runs migrations 001/002 and real
logins through Flask against it, then drops that throwaway database. It never
touches any other database.

  FA_TEST_DB_HOST=127.0.0.1 FA_TEST_DB_PORT=3307 FA_TEST_DB_USER=root \
  FA_TEST_DB_PASSWORD= python -m unittest tests.test_db_integration -v
"""
import os
import re
import subprocess
import sys
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)

import mysql.connector  # noqa: E402

import app as appmod  # noqa: E402
from passwords import is_hashed  # noqa: E402

HOST = os.environ.get('FA_TEST_DB_HOST', '127.0.0.1')
PORT = os.environ.get('FA_TEST_DB_PORT')
USER = os.environ.get('FA_TEST_DB_USER', 'root')
PASSWORD = os.environ.get('FA_TEST_DB_PASSWORD', '')
DB_NAME = f'fa_it_{os.getpid()}_test'

# Accounts created by this test only (plain text, like pre-migration rows)
ADMIN = ('it_admin', 'It-Admin-1')
TEACHER = ('it_teacher', 'It-Teach-1')
STUDENT = ('99001', 'It-Stud-1')


def server_conn(database=None):
    return mysql.connector.connect(host=HOST, port=int(PORT), user=USER, password=PASSWORD,
                                   database=database)


def run_sql_file(cursor, path):
    with open(path, encoding='utf-8') as f:
        sql = f.read()
    for chunk in re.split(r';\s*\n', sql):
        statement = '\n'.join(l for l in chunk.splitlines() if not l.strip().startswith('--')).strip()
        if statement:
            cursor.execute(statement)
            if cursor.with_rows:
                cursor.fetchall()


def run_migration(*extra):
    env = dict(os.environ, DB_MIGRATION_PASSWORD=PASSWORD)
    return subprocess.run(
        [sys.executable, 'migrations/002_hash_passwords.py', '--host', HOST, '--port', PORT,
         '--user', USER, '--database', DB_NAME, *extra],
        capture_output=True, text=True, env=env, cwd=PROJECT_ROOT)


@unittest.skipUnless(PORT, 'set FA_TEST_DB_PORT to run DB integration tests')
class PasswordMigrationIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert DB_NAME.endswith('_test')
        conn = server_conn()
        cur = conn.cursor()
        cur.execute(f'CREATE DATABASE `{DB_NAME}` CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci')
        cur.execute(f'USE `{DB_NAME}`')
        run_sql_file(cur, os.path.join(PROJECT_ROOT, 'face_attendance.sql'))
        cur.execute('INSERT INTO admin (username, password) VALUES (%s, %s)', ADMIN)
        cur.execute("INSERT INTO teachers (username, password, class_name) VALUES (%s, %s, 'FY')", TEACHER)
        cur.execute("INSERT INTO students (rollno, name, class_name, password, student_id) "
                    "VALUES (%s, 'IT Student', 'FY', %s, 'IT99001')", STUDENT)
        conn.commit()
        cur.close()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        conn = server_conn()
        cur = conn.cursor()
        cur.execute(f'DROP DATABASE IF EXISTS `{DB_NAME}`')  # throwaway DB created above
        cur.close()
        conn.close()

    def setUp(self):
        appmod.app.config['TESTING'] = True
        # CSRF and rate limiting have dedicated tests (test_security_config.py)
        appmod.app.config['WTF_CSRF_ENABLED'] = False
        appmod.limiter.enabled = False
        self.patch = mock.patch.object(appmod, 'get_connection', lambda: server_conn(DB_NAME))
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def query(self, sql, params=()):
        conn = server_conn(DB_NAME)
        cur = conn.cursor()
        cur.execute(sql, params)
        rows = cur.fetchall()
        cur.close()
        conn.close()
        return rows

    def all_logins(self):
        client = appmod.app.test_client()
        admin = client.post('/admin', data={'username': ADMIN[0], 'password': ADMIN[1]}).status_code == 302
        client = appmod.app.test_client()
        teacher = client.post('/teacher', data={'username': TEACHER[0], 'password': TEACHER[1]}).status_code == 302
        client = appmod.app.test_client()
        body = client.post('/student', data={'rollno': STUDENT[0], 'password': STUDENT[1]}).get_data(as_text=True)
        return admin, teacher, 'IT99001' in body

    def wrong_logins_rejected(self):
        client = appmod.app.test_client()
        return (client.post('/admin', data={'username': ADMIN[0], 'password': 'wrong'}).status_code == 401
                and client.post('/admin', data={'username': ADMIN[0], 'password': ADMIN[1].upper()}).status_code == 401
                and 'Invalid' in client.post('/student', data={'rollno': STUDENT[0], 'password': 'x'}).get_data(as_text=True))

    def test_full_migration_path(self):
        # 1. Before any migration: legacy plain-text accounts still log in
        self.assertEqual(self.all_logins(), (True, True, True))
        self.assertTrue(self.wrong_logins_rejected())
        conn = server_conn(DB_NAME)
        self.assertFalse(appmod.password_column_ready(conn.cursor()))
        conn.close()

        # 2. Hashing refuses to run before the columns are widened
        result = run_migration('--apply')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('too narrow', result.stdout + result.stderr)
        self.assertFalse(any(is_hashed(p) for (p,) in self.query('SELECT password FROM admin')))

        # 3. Migration 001 widens the columns without changing data
        before = self.query('SELECT id, password FROM teachers ORDER BY id')
        conn = server_conn(DB_NAME)
        cur = conn.cursor()
        run_sql_file(cur, os.path.join(PROJECT_ROOT, 'migrations', '001_widen_password_columns.sql'))
        conn.commit()
        self.assertTrue(appmod.password_column_ready(cur))
        conn.close()
        self.assertEqual(self.query('SELECT id, password FROM teachers ORDER BY id'), before)
        self.assertEqual(self.all_logins(), (True, True, True))

        # 4. Dry run changes nothing
        result = run_migration()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('DRY RUN', result.stdout)
        self.assertEqual(self.query('SELECT id, password FROM teachers ORDER BY id'), before)

        # 5. Apply: every password hashed, backup table created, same logins work
        counts_before = [self.query(f'SELECT COUNT(*) FROM {t}')[0][0] for t in ('admin', 'teachers', 'students')]
        result = run_migration('--apply')
        self.assertEqual(result.returncode, 0, result.stderr)
        for table in ('admin', 'teachers', 'students'):
            for (pw,) in self.query(f'SELECT password FROM {table} WHERE password IS NOT NULL'):
                self.assertTrue(is_hashed(pw), table)
        counts_after = [self.query(f'SELECT COUNT(*) FROM {t}')[0][0] for t in ('admin', 'teachers', 'students')]
        self.assertEqual(counts_before, counts_after)  # no accounts lost
        backup = re.search(r'`(password_backup_\d+_\d+)`', result.stdout).group(1)
        self.assertEqual(self.all_logins(), (True, True, True))
        self.assertTrue(self.wrong_logins_rejected())

        # 6. Idempotent
        result = run_migration('--apply')
        self.assertIn('Nothing to do', result.stdout)

        # 7. Rollback restores plain text; logins still work
        result = run_migration('--rollback', backup)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.query('SELECT id, password FROM teachers ORDER BY id'), before)
        self.assertEqual(self.all_logins(), (True, True, True))

        # 8. Production guard
        env = dict(os.environ, DB_MIGRATION_PASSWORD=PASSWORD)
        guard = subprocess.run([sys.executable, 'migrations/002_hash_passwords.py', '--port', PORT,
                                '--database', 'face_attendance'], capture_output=True, text=True,
                               env=env, cwd=PROJECT_ROOT)
        self.assertNotEqual(guard.returncode, 0)
        self.assertIn('does not look like a test database', guard.stdout + guard.stderr)


if __name__ == '__main__':
    unittest.main()
