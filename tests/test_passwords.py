"""Phase 2: password hashing and verification. DB and camera are mocked.

Run from the project root:  python -m unittest discover tests
"""
import os
import sys
import unittest
from unittest import mock



PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)

import app as appmod  # noqa: E402
from passwords import hash_password, is_hashed, verify_password, find_matching_account  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from registration_harness import fake_registration  # noqa: E402


class FakeCursor:
    """Returns `rows` for account lookups; records every query."""

    def __init__(self, rows=(), column_width=255):
        self.rows = list(rows)
        self.column_width = column_width
        self.executed = []

    def execute(self, query, params=()):
        self.executed.append((' '.join(query.split()), params))

    def fetchone(self):
        query = self.executed[-1][0]
        if 'information_schema' in query:
            return (self.column_width,)
        return None

    def fetchall(self):
        query = self.executed[-1][0]
        if 'FROM attendance' in query:
            return []
        return self.rows

    def close(self):
        pass


class FakeConn:
    def __init__(self, cursor):
        self.cursor_obj = cursor
        self.closed = False

    def cursor(self, **kwargs):
        return self.cursor_obj

    def commit(self):
        pass

    def close(self):
        self.closed = True


class PasswordHelperTests(unittest.TestCase):
    def test_hash_is_salted_and_not_plain_text(self):
        h1, h2 = hash_password('secret'), hash_password('secret')
        self.assertTrue(is_hashed(h1))
        self.assertNotIn('secret', h1)
        self.assertNotEqual(h1, h2)

    def test_hash_fits_widened_column_but_not_old_one(self):
        h = hash_password('x' * 100)
        self.assertLessEqual(len(h), 255)
        self.assertGreater(len(h), 100)  # why migration 001 is mandatory

    def test_verify_hashed(self):
        h = hash_password('secret')
        self.assertTrue(verify_password(h, 'secret'))
        self.assertFalse(verify_password(h, 'Secret'))
        self.assertFalse(verify_password(h, ''))

    def test_verify_legacy_plain_text(self):
        self.assertTrue(verify_password('1234', '1234'))
        self.assertFalse(verify_password('1234', '12345'))
        # MySQL's _ci collation compared case-insensitively; this no longer does
        self.assertFalse(verify_password('admin', 'ADMIN'))

    def test_verify_missing_values(self):
        self.assertFalse(verify_password(None, 'x'))
        self.assertFalse(verify_password('', ''))
        self.assertFalse(verify_password(hash_password('x'), None))

    def test_find_matching_account_picks_the_matching_row(self):
        rows = [{'id': 1, 'password': hash_password('a')}, {'id': 2, 'password': 'b'}]
        self.assertEqual(find_matching_account(rows, 'b')['id'], 2)
        self.assertEqual(find_matching_account(rows, 'a')['id'], 1)
        self.assertIsNone(find_matching_account(rows, 'c'))
        self.assertIsNone(find_matching_account([], 'c'))


class LoginTests(unittest.TestCase):
    def setUp(self):
        appmod.app.config['TESTING'] = True
        # CSRF and rate limiting have dedicated tests (test_security_config.py)
        appmod.app.config['WTF_CSRF_ENABLED'] = False
        appmod.limiter.enabled = False
        self.client = appmod.app.test_client()

    def post(self, url, rows, data):
        cursor = FakeCursor(rows)
        conn = FakeConn(cursor)
        with mock.patch.object(appmod, 'get_connection', lambda: conn):
            resp = self.client.post(url, data=data)
        return resp, cursor, conn

    def assert_password_not_in_sql(self, cursor, password):
        for query, params in cursor.executed:
            self.assertNotIn('password =', query.replace('password=', 'password ='))
            self.assertNotIn(password, params)

    def test_student_login_hashed(self):
        row = {'rollno': '1', 'name': 'N', 'student_id': 'S1', 'class_name': 'FY',
               'password': hash_password('pw1')}
        resp, cursor, conn = self.post('/student', [row], {'rollno': '1', 'password': 'pw1'})
        self.assertEqual(resp.status_code, 200)
        self.assertIn('S1', resp.get_data(as_text=True))
        self.assert_password_not_in_sql(cursor, 'pw1')
        self.assertTrue(conn.closed)

    def test_student_login_legacy_plain_text_still_works(self):
        row = {'rollno': '1', 'name': 'N', 'student_id': 'S1', 'class_name': 'FY', 'password': 'pw1'}
        resp, _, _ = self.post('/student', [row], {'rollno': '1', 'password': 'pw1'})
        self.assertIn('S1', resp.get_data(as_text=True))

    def test_student_login_wrong_password(self):
        row = {'rollno': '1', 'name': 'N', 'student_id': 'S1', 'class_name': 'FY',
               'password': hash_password('pw1')}
        resp, _, conn = self.post('/student', [row], {'rollno': '1', 'password': 'nope'})
        self.assertIn('Invalid Roll No or Password', resp.get_data(as_text=True))
        self.assertTrue(conn.closed)  # previously leaked on failure

    def test_teacher_login_hashed_and_wrong(self):
        row = {'username': 'fyt', 'class_name': 'FY', 'password': hash_password('tpw')}
        resp, cursor, _ = self.post('/teacher', [row], {'username': 'fyt', 'password': 'tpw'})
        self.assertEqual(resp.status_code, 302)
        self.assert_password_not_in_sql(cursor, 'tpw')
        with self.client.session_transaction() as sess:
            self.assertEqual(sess['teacher_class'], 'FY')

        self.client = appmod.app.test_client()
        resp, _, _ = self.post('/teacher', [row], {'username': 'fyt', 'password': 'bad'})
        self.assertIn('Invalid credentials', resp.get_data(as_text=True))

    def test_admin_login_hashed_and_legacy(self):
        for stored in (hash_password('apw'), 'apw'):
            with self.subTest(stored=stored[:7]):
                self.client = appmod.app.test_client()
                row = {'id': 1, 'username': 'hod', 'password': stored}
                resp, cursor, _ = self.post('/admin', [row], {'username': 'hod', 'password': 'apw'})
                self.assertEqual(resp.status_code, 302)
                self.assert_password_not_in_sql(cursor, 'apw')

    def test_admin_login_wrong_password(self):
        row = {'id': 1, 'username': 'hod', 'password': hash_password('apw')}
        resp, _, _ = self.post('/admin', [row], {'username': 'hod', 'password': 'x'})
        self.assertEqual(resp.status_code, 401)


class RegistrationPasswordTests(unittest.TestCase):
    FORM = {'rollno': '4242', 'student_id': 'abcd1', 'name': 'Test Student', 'class_name': 'FY',
            'password': 'reg-pw-123', 'confirm_password': 'reg-pw-123'}

    def setUp(self):
        appmod.app.config['TESTING'] = True
        # CSRF and rate limiting have dedicated tests (test_security_config.py)
        appmod.app.config['WTF_CSRF_ENABLED'] = False
        appmod.limiter.enabled = False
        self.client = appmod.app.test_client()

    def test_registration_refused_when_column_too_narrow(self):
        cursor = FakeCursor(column_width=100)
        # Frames now arrive with the form (Phase 7); the guard must still stop before storing anything
        with fake_registration(appmod) as h, \
                mock.patch.object(appmod, 'get_connection', lambda: FakeConn(cursor)):
            resp = self.client.post('/register', data=self.FORM)
            faces_stored = os.listdir(h['dirs']['faces'])
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(any('INSERT' in q for q, _ in cursor.executed))
        self.assertEqual(faces_stored, [])
        h['retrain'].assert_not_called()

    def test_registration_stores_hash_not_plain_text(self):
        cursor = FakeCursor(column_width=255)
        # Camera, duplicate-face check, retraining and face folders are faked (Phase 6 harness)
        with fake_registration(appmod) as h, \
                mock.patch.object(appmod, 'get_connection', lambda: FakeConn(cursor)):
            resp = self.client.post('/register', data=self.FORM)

        self.assertEqual(resp.status_code, 200)
        inserts = [p for q, p in cursor.executed if q.startswith('INSERT INTO students')]
        self.assertEqual(len(inserts), 1)
        stored = inserts[0][4]
        self.assertNotEqual(stored, 'reg-pw-123')
        self.assertTrue(is_hashed(stored))
        self.assertTrue(verify_password(stored, 'reg-pw-123'))
        h['retrain'].assert_called_once()


if __name__ == '__main__':
    unittest.main()
