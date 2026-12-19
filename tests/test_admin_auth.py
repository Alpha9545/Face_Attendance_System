"""Phase 1: admin authentication and authorization. DB is mocked; no MySQL needed.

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
from passwords import hash_password  # noqa: E402

ADMIN_ROUTES = ['/admin/dashboard', '/admin/download', '/admin/chart']


class FakeCursor:
    def __init__(self, admin_row):
        self.admin_row = admin_row
        self.executed = []
        self.closed = False

    def execute(self, query, params=()):
        self.executed.append((query, params))

    def fetchone(self):
        query = self.executed[-1][0]
        if 'FROM admin' in query:
            return self.admin_row
        if 'total_students' in query:
            return {'total_students': 1}
        if 'total_teachers' in query:
            return {'total_teachers': 1}
        if 'AS count' in query:
            return {'count': 0}
        return None

    def fetchall(self):
        # Login looks the account up by username and verifies the hash in Python (Phase 2)
        if 'FROM admin' in self.executed[-1][0]:
            return [self.admin_row] if self.admin_row else []
        return []

    def close(self):
        self.closed = True


class FakeConn:
    def __init__(self, admin_row=None):
        self.cursor_obj = FakeCursor(admin_row)
        self.closed = False

    def cursor(self, **kwargs):
        return self.cursor_obj

    def commit(self):
        pass

    def close(self):
        self.closed = True


class AdminAuthTests(unittest.TestCase):
    def setUp(self):
        appmod.app.config['TESTING'] = True
        # CSRF and rate limiting have dedicated tests (test_security_config.py)
        appmod.app.config['WTF_CSRF_ENABLED'] = False
        appmod.limiter.enabled = False
        self.client = appmod.app.test_client()

    def login(self, admin_row={'id': 1, 'username': 'hod', 'password': hash_password('pw')}):
        conn = FakeConn(admin_row)
        with mock.patch.object(appmod, 'get_connection', lambda: conn):
            resp = self.client.post('/admin', data={'username': 'hod', 'password': 'pw'})
        return resp, conn

    # --- unauthenticated access ---
    def test_anonymous_is_redirected_from_every_admin_route(self):
        db = mock.Mock(side_effect=AssertionError('DB must not be queried'))
        with mock.patch.object(appmod, 'get_connection', db):
            for route in ADMIN_ROUTES:
                with self.subTest(route=route):
                    resp = self.client.get(route)
                    self.assertEqual(resp.status_code, 302)
                    self.assertTrue(resp.headers['Location'].endswith('/admin'))
        db.assert_not_called()

    def test_anonymous_cannot_download_csv(self):
        with mock.patch.object(appmod, 'get_connection', FakeConn):
            resp = self.client.get('/admin/download?class_name=FY')
        self.assertNotEqual(resp.mimetype, 'text/csv')
        self.assertNotIn('attachment', resp.headers.get('Content-Disposition', ''))

    def test_teacher_session_does_not_grant_admin(self):
        with self.client.session_transaction() as sess:
            sess['teacher_username'] = 'fyt'
            sess['teacher_class'] = 'FY'
        for route in ADMIN_ROUTES:
            with self.subTest(route=route):
                self.assertEqual(self.client.get(route).status_code, 302)

    def test_forged_unsigned_cookie_is_rejected(self):
        self.client.set_cookie('session', '{"admin_username": "hod"}')
        self.assertEqual(self.client.get('/admin/dashboard').status_code, 302)

    # --- login ---
    def test_invalid_login_sets_no_session(self):
        resp, conn = self.login(admin_row=None)
        self.assertEqual(resp.status_code, 401)
        with self.client.session_transaction() as sess:
            self.assertNotIn('admin_username', sess)
        self.assertEqual(self.client.get('/admin/dashboard').status_code, 302)
        self.assertTrue(conn.closed)

    def test_valid_login_sets_session_and_closes_connection(self):
        resp, conn = self.login()
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers['Location'].endswith('/admin/dashboard'))
        with self.client.session_transaction() as sess:
            self.assertEqual(sess.get('admin_username'), 'hod')
        self.assertTrue(conn.closed)
        self.assertTrue(conn.cursor_obj.closed)

    def test_login_clears_previous_session_state(self):
        with self.client.session_transaction() as sess:
            sess['teacher_username'] = 'fyt'
            sess['teacher_class'] = 'FY'
        self.login()
        with self.client.session_transaction() as sess:
            self.assertNotIn('teacher_username', sess)

    def test_logged_in_admin_can_access_all_admin_routes(self):
        self.login()
        with mock.patch.object(appmod, 'get_connection', FakeConn):
            for route in ADMIN_ROUTES:
                with self.subTest(route=route):
                    resp = self.client.get(route)
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(resp.headers.get('Cache-Control'), 'no-store')
            resp = self.client.get('/admin/download')
            self.assertEqual(resp.mimetype, 'text/csv')

    def test_logout_revokes_admin_access(self):
        self.login()
        self.client.get('/logout')
        self.assertEqual(self.client.get('/admin/dashboard').status_code, 302)

    def test_session_cookie_flags(self):
        resp, _ = self.login()
        cookie = resp.headers.get('Set-Cookie', '')
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Lax', cookie)

    # --- unrelated pages stay public ---
    def test_public_pages_still_accessible(self):
        for route in ['/', '/admin', '/teacher', '/student', '/register']:
            with self.subTest(route=route):
                self.assertEqual(self.client.get(route).status_code, 200)


if __name__ == '__main__':
    unittest.main()
