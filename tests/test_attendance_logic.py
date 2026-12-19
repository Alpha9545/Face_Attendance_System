"""Phase 5: duplicate-safe attendance/registration and "today" queries. DB and camera mocked.

Run from the project root:  python -m unittest discover tests
"""
import os
import re
import sys
import unittest
from datetime import datetime
from unittest import mock

import mysql.connector


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)

import app as appmod  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from registration_harness import fake_registration  # noqa: E402

STUDENT = {'rollno': '7001', 'name': 'Int One', 'class_name': 'FY'}


def integrity_error(errno):
    return mysql.connector.IntegrityError(msg='dup', errno=errno)


class Cursor:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, query, params=()):
        query = ' '.join(query.split())
        self.conn.executed.append((query, params))
        if query.startswith('INSERT') and self.conn.insert_error:
            raise self.conn.insert_error

    def fetchone(self):
        query = self.conn.executed[-1][0]
        if 'information_schema' in query:
            return (255,)
        if 'FROM class_sessions' in query:
            return self.conn.session
        if query.startswith('SELECT 1 FROM attendance'):
            return (1,) if self.conn.already else None
        return None

    def fetchall(self):
        return []

    def close(self):
        pass


ACTIVE_SESSION = {'id': 11, 'class_name': 'FY', 'status': 'ACTIVE', 'started_at': datetime(2026, 1, 5, 8, 0)}


class Conn:
    def __init__(self, already=False, insert_error=None, session=ACTIVE_SESSION):
        self.already = already
        self.insert_error = insert_error
        self.session = session
        self.executed = []
        self.commits = self.rollbacks = 0

    def cursor(self, **kwargs):
        return Cursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass


class RecordAttendanceTests(unittest.TestCase):
    def test_marks_once(self):
        conn = Conn()
        self.assertEqual(appmod.record_attendance(conn, STUDENT, 11, datetime(2026, 1, 5, 9, 0, 0)), 'marked')
        insert = [p for q, p in conn.executed if q.startswith('INSERT')][0]
        self.assertEqual(insert, ('7001', 'Int One', 'FY', datetime(2026, 1, 5).date(), '09:00:00', 11))
        self.assertEqual(conn.commits, 1)

    def test_already_marked_skips_insert(self):
        conn = Conn(already=True)
        self.assertEqual(appmod.record_attendance(conn, STUDENT, 11, datetime.now()), 'already')
        self.assertFalse(any(q.startswith('INSERT') for q, _ in conn.executed))

    def test_duplicate_key_from_race_means_already_marked(self):
        conn = Conn(insert_error=integrity_error(appmod.ER_DUP_ENTRY))
        self.assertEqual(appmod.record_attendance(conn, STUDENT, 11, datetime.now()), 'already')
        self.assertEqual(conn.rollbacks, 1)

    def test_other_integrity_errors_are_not_swallowed(self):
        conn = Conn(insert_error=integrity_error(1452))  # foreign key violation
        with self.assertRaises(mysql.connector.IntegrityError):
            appmod.record_attendance(conn, STUDENT, 11, datetime.now())
        self.assertEqual(conn.rollbacks, 1)

    def test_session_is_rechecked_with_a_row_lock(self):
        conn = Conn()
        appmod.record_attendance(conn, STUDENT, 11, datetime.now())
        lock = conn.executed[0]
        self.assertIn('FROM class_sessions WHERE id = %s FOR UPDATE', lock[0])
        self.assertEqual(lock[1], (11,))

    def test_refusals_never_insert(self):
        now = datetime(2026, 1, 5, 9, 0)
        cases = {'session_not_found': None,
                 'session_ended': dict(ACTIVE_SESSION, status='ENDED'),
                 'session_not_started': dict(ACTIVE_SESSION, started_at=datetime(2026, 1, 5, 10, 0)),
                 'wrong_class': dict(ACTIVE_SESSION, class_name='TY')}
        for expected, session in cases.items():
            with self.subTest(expected=expected):
                conn = Conn(session=session)
                self.assertEqual(appmod.record_attendance(conn, STUDENT, 11, now), expected)
                self.assertFalse(any(q.startswith('INSERT') for q, _ in conn.executed))
                self.assertEqual(conn.commits, 0)


class RegistrationDuplicateTests(unittest.TestCase):
    FORM = {'rollno': '4243', 'student_id': 'abcd2', 'name': 'Race Case', 'class_name': 'FY',
            'password': 'longenough1', 'confirm_password': 'longenough1'}

    def setUp(self):
        appmod.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        appmod.limiter.enabled = False
        self.client = appmod.app.test_client()

    def register(self, conn):
        # Camera, duplicate-face check, retraining and face folders are faked (Phase 6 harness)
        with fake_registration(appmod) as h, mock.patch.object(appmod, 'get_connection', lambda: conn):
            resp = self.client.post('/register', data=self.FORM)
            leftovers = {name: sorted(os.listdir(path)) if os.path.isdir(path) else []
                         for name, path in h['dirs'].items()}
        return resp, leftovers, h['retrain']

    def test_duplicate_registered_during_camera_step_shows_exists_page(self):
        conn = Conn(insert_error=integrity_error(appmod.ER_DUP_ENTRY))
        resp, leftovers, retrain = self.register(conn)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('already registered', resp.get_data(as_text=True))
        self.assertEqual(conn.rollbacks, 1)
        self.assertEqual(leftovers['faces'], [])    # no face folder for the losing request
        self.assertEqual(leftovers['staging'], [])  # staged images cleaned up
        retrain.assert_not_called()                 # no retraining

    def test_other_db_errors_are_not_reported_as_duplicates(self):
        appmod.app.config['TESTING'] = False
        self.addCleanup(appmod.app.config.__setitem__, 'TESTING', True)
        resp, *_ = self.register(Conn(insert_error=integrity_error(1048)))  # NOT NULL violation
        self.assertEqual(resp.status_code, 503)


class TodayQueryTests(unittest.TestCase):
    def test_no_database_clock_or_function_on_indexed_column(self):
        with open(os.path.join(PROJECT_ROOT, 'app.py'), encoding='utf-8') as f:
            source = f.read()
        self.assertNotIn('CURDATE()', source)
        self.assertIsNone(re.search(r'DATE\(\s*(a\.)?date\s*\)', source))

    def test_today_counts_use_app_date_and_distinct_students(self):
        appmod.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        client = appmod.app.test_client()
        executed = []

        class C:
            def execute(self, q, p=()):
                self.q = ' '.join(q.split())
                executed.append((self.q, p))

            def fetchone(self):
                if 'class_sessions' in self.q or 'FROM teachers WHERE' in self.q:
                    return None
                return {'total_students': 3, 'total_teachers': 1, 'count': 1}

            def fetchall(self):
                return []

            def close(self):
                pass

        class K:
            def cursor(self, **kw):
                return C()

            def close(self):
                pass

        with client.session_transaction() as sess:
            sess['admin_username'] = 'hod'
            sess['teacher_username'] = 'fyt'
            sess['teacher_class'] = 'FY'
        with mock.patch.object(appmod, 'get_connection', K):
            client.get('/admin/dashboard')
            client.get('/teacher_dashboard?filter=today')
        today = datetime.now().date()
        # Admin: distinct students present today
        counts = [(q, p) for q, p in executed if 'COUNT(DISTINCT a.rollno)' in q and 'class_sessions' not in q]
        self.assertEqual(len(counts), 1)
        # Teacher (?filter=today = the Today preset): distinct (student, day) pairs for today
        pairs = [(q, p) for q, p in executed if 'SELECT DISTINCT a.rollno, a.date' in q]
        self.assertEqual(len(pairs), 1)
        for q, p in counts + pairs:
            self.assertIn('JOIN students', q)
            self.assertIn(today, p)
        self.assertEqual(pairs[0][1], ('FY', today, today))
        today_records = [p for q, p in executed if 'ORDER BY a.date DESC' in q and 'BETWEEN' in q]
        self.assertEqual(today_records, [('FY', today, today)])


if __name__ == '__main__':
    unittest.main()
