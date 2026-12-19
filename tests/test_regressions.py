"""Regression tests for audit fixes. DB is mocked; no MySQL or webcam needed.

Run from the project root:  python -m unittest discover tests
"""
import os
import re
import sys
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)

import app as appmod  # noqa: E402


class FakeCursor:
    def __init__(self):
        self.executed = []

    def execute(self, query, params=()):
        self.executed.append((query, params))

    def fetchone(self):
        query = self.executed[-1][0]
        if 'total_students' in query:
            return {'total_students': 1}
        if 'total_teachers' in query:
            return {'total_teachers': 1}
        if 'AS count' in query:
            return {'count': 0}
        return None

    def fetchall(self):
        return []

    def close(self):
        pass


class FakeConn:
    def __init__(self):
        self.cursor_obj = FakeCursor()

    def cursor(self, **kwargs):
        return self.cursor_obj

    def commit(self):
        pass

    def close(self):
        pass


class RegressionTests(unittest.TestCase):
    def setUp(self):
        appmod.app.config['TESTING'] = True
        # CSRF and rate limiting have dedicated tests (test_security_config.py)
        appmod.app.config['WTF_CSRF_ENABLED'] = False
        appmod.limiter.enabled = False
        self.client = appmod.app.test_client()
        # Admin pages now require login (Phase 1); these tests exercise admin views
        with self.client.session_transaction() as sess:
            sess['admin_username'] = 'test-admin'

    def test_register_password_mismatch_redirects_back(self):
        # Previously raised BuildError (url_for('register_student')) -> HTTP 500
        resp = self.client.post('/register', data={
            'rollno': '1', 'student_id': 'abcd', 'name': 'A', 'class_name': 'FY',
            'password': 'a', 'confirm_password': 'b',
        })
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers['Location'].endswith('/register'))

    def test_success_template_name_matches_file_case(self):
        # Exact case matters on Linux; previously 'registration_success.html'
        with open(os.path.join(PROJECT_ROOT, 'app.py'), encoding='utf-8') as f:
            source = f.read()
        names = re.findall(r"render_template\(\s*['\"]([^'\"]+)['\"]", source)
        on_disk = set(os.listdir(os.path.join(PROJECT_ROOT, 'templates')))
        for name in names:
            self.assertIn(name, on_disk, f"template {name!r} not found with exact case")

    def test_unfiltered_export_link_has_no_none_values(self):
        # Previously rendered ?class_name=None&date=None -> empty CSV
        with mock.patch.object(appmod, 'get_connection', FakeConn):
            html = self.client.get('/admin/dashboard').get_data(as_text=True)
        links = re.findall(r'href="(/admin/download[^"]*)"', html)
        self.assertTrue(links)
        for link in links:
            self.assertNotIn('None', link)
        self.assertNotIn('value="None"', html)

    def test_export_with_empty_params_applies_no_filter(self):
        conn = FakeConn()
        with mock.patch.object(appmod, 'get_connection', lambda: conn):
            resp = self.client.get('/admin/download?class_name=&date=')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(conn.cursor_obj.executed[-1][1], ())


if __name__ == '__main__':
    unittest.main()
