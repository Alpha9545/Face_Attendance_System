"""Phase 3: configuration, CSRF, rate limiting, connection handling. DB is mocked.

Run from the project root:  python -m unittest discover tests
"""
import os
import re
import runpy
import subprocess
import sys
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)

import mysql.connector  # noqa: E402

import app as appmod  # noqa: E402
import db_config  # noqa: E402
from passwords import hash_password  # noqa: E402

OLD_HARDCODED_KEY = 'A7f8D9s3L0x!qB1@K2mZ4rT5'
LOGIN_FORMS = {'/admin': 'username', '/teacher': 'username', '/student': 'rollno'}


class FakeCursor:
    def __init__(self, rows=(), fail=False):
        self.rows = list(rows)
        self.fail = fail
        self.executed = []

    def execute(self, query, params=()):
        if self.fail:
            raise mysql.connector.Error('boom')
        self.executed.append((query, params))

    def fetchone(self):
        return None

    def fetchall(self):
        return [] if 'FROM attendance' in self.executed[-1][0] else self.rows

    def close(self):
        pass


class FakeConn:
    def __init__(self, rows=(), fail=False):
        self.cursor_obj = FakeCursor(rows, fail)
        self.closed = False

    def cursor(self, **kwargs):
        return self.cursor_obj

    def is_connected(self):
        return not self.closed

    def commit(self):
        pass

    def close(self):
        self.closed = True


def csrf_token_from(html):
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    return match.group(1) if match else None


class CsrfTests(unittest.TestCase):
    def setUp(self):
        appmod.app.config['TESTING'] = True
        appmod.app.config['WTF_CSRF_ENABLED'] = True
        appmod.limiter.enabled = False
        self.addCleanup(appmod.app.config.__setitem__, 'WTF_CSRF_ENABLED', False)
        self.client = appmod.app.test_client()

    def test_every_post_form_renders_a_token(self):
        for page in ['/admin', '/teacher', '/student', '/register']:
            with self.subTest(page=page):
                self.assertIsNotNone(csrf_token_from(self.client.get(page).get_data(as_text=True)))

    def test_post_without_token_is_rejected_before_touching_db(self):
        db = mock.Mock(side_effect=AssertionError('DB must not be queried'))
        with mock.patch.object(appmod, 'get_connection', db):
            for url, field in LOGIN_FORMS.items():
                with self.subTest(url=url):
                    resp = self.client.post(url, data={field: 'x', 'password': 'y'})
                    self.assertEqual(resp.status_code, 400)
                    self.assertIn('not trusted', resp.get_data(as_text=True))
            resp = self.client.post('/register', data={'rollno': '1', 'password': 'a', 'confirm_password': 'a'})
            self.assertEqual(resp.status_code, 400)
        db.assert_not_called()

    def test_post_with_forged_token_is_rejected(self):
        resp = self.client.post('/admin', data={'username': 'x', 'password': 'y', 'csrf_token': 'forged'})
        self.assertEqual(resp.status_code, 400)

    def test_post_with_valid_token_is_processed(self):
        token = csrf_token_from(self.client.get('/admin').get_data(as_text=True))
        row = {'id': 1, 'username': 'hod', 'password': hash_password('pw')}
        with mock.patch.object(appmod, 'get_connection', lambda: FakeConn([row])):
            resp = self.client.post('/admin', data={'username': 'hod', 'password': 'pw', 'csrf_token': token})
        self.assertEqual(resp.status_code, 302)

    def test_token_from_another_session_is_rejected(self):
        token = csrf_token_from(appmod.app.test_client().get('/admin').get_data(as_text=True))
        resp = self.client.post('/admin', data={'username': 'x', 'password': 'y', 'csrf_token': token})
        self.assertEqual(resp.status_code, 400)


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        appmod.app.config['TESTING'] = True
        appmod.app.config['WTF_CSRF_ENABLED'] = False
        appmod.limiter.enabled = True
        appmod.limiter.reset()
        self.addCleanup(setattr, appmod.limiter, 'enabled', False)
        self.addCleanup(appmod.limiter.reset)
        self.client = appmod.app.test_client()

    def post(self, url, field, account, ip='10.1.1.1'):
        with mock.patch.object(appmod, 'get_connection', lambda: FakeConn([])):
            return self.client.post(url, data={field: account, 'password': 'wrong'},
                                    environ_base={'REMOTE_ADDR': ip})

    def test_sixth_attempt_on_same_account_is_blocked(self):
        for url, field in LOGIN_FORMS.items():
            with self.subTest(url=url):
                for _ in range(5):
                    self.assertNotEqual(self.post(url, field, 'victim').status_code, 429)
                resp = self.post(url, field, 'victim')
                self.assertEqual(resp.status_code, 429)
                self.assertIn('Too many login attempts', resp.get_data(as_text=True))

    def test_blocking_is_per_account_and_per_ip(self):
        for _ in range(6):
            self.post('/admin', 'username', 'victim')
        self.assertEqual(self.post('/admin', 'username', 'victim').status_code, 429)
        # Another student in the same lab (same IP) is unaffected
        self.assertNotEqual(self.post('/admin', 'username', 'someone-else').status_code, 429)
        # Same account from another IP is unaffected
        self.assertNotEqual(self.post('/admin', 'username', 'victim', ip='10.2.2.2').status_code, 429)

    def test_account_key_ignores_case_and_spaces(self):
        for name in ['Victim', 'victim ', ' VICTIM', 'victim', 'vIctim']:
            self.post('/student', 'rollno', name)
        self.assertEqual(self.post('/student', 'rollno', 'victim').status_code, 429)

    def test_password_spraying_from_one_ip_is_capped(self):
        codes = [self.post('/teacher', 'username', f'user{i}', ip='10.3.3.3').status_code for i in range(61)]
        self.assertNotIn(429, codes[:60])
        self.assertEqual(codes[60], 429)

    def test_login_pages_still_load_when_limited(self):
        for _ in range(6):
            self.post('/admin', 'username', 'victim')
        self.assertEqual(self.client.get('/admin', environ_base={'REMOTE_ADDR': '10.1.1.1'}).status_code, 200)


class ConfigTests(unittest.TestCase):
    def run_app_import(self, env_overrides):
        env = dict(os.environ, **env_overrides)
        code = ("import app, re; k = app.app.secret_key; "
                "print('OLD' if k == %r else ('ENV' if k == 'from-env-123' else "
                "('RANDOM' if re.fullmatch('[0-9a-f]{64}', k) else 'OTHER')))" % OLD_HARDCODED_KEY)
        return subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=env, cwd=PROJECT_ROOT)

    def test_hardcoded_secret_key_is_gone(self):
        self.assertNotEqual(appmod.app.secret_key, OLD_HARDCODED_KEY)
        with open(os.path.join(PROJECT_ROOT, 'app.py'), encoding='utf-8') as f:
            self.assertNotIn(OLD_HARDCODED_KEY, f.read())

    def test_secret_key_comes_from_environment(self):
        result = self.run_app_import({'SECRET_KEY': 'from-env-123'})
        self.assertEqual(result.stdout.strip().splitlines()[-1], 'ENV', result.stderr)

    def test_missing_secret_key_falls_back_to_random_with_warning(self):
        # An empty value is not overridden by .env, so this simulates "not configured"
        result = self.run_app_import({'SECRET_KEY': ''})
        self.assertEqual(result.stdout.strip().splitlines()[-1], 'RANDOM', result.stderr)
        self.assertIn('SECRET_KEY is not set', result.stderr)

    def test_debug_is_off_unless_explicitly_enabled(self):
        for value, expected in [(None, False), ('0', False), ('true', False), ('1', True)]:
            with self.subTest(FLASK_DEBUG=value):
                env = {k: v for k, v in os.environ.items() if k != 'FLASK_DEBUG'}
                if value is not None:
                    env['FLASK_DEBUG'] = value
                with mock.patch.dict(os.environ, env, clear=True), mock.patch('flask.Flask.run') as run:
                    runpy.run_path(os.path.join(PROJECT_ROOT, 'app.py'), run_name='__main__')
                self.assertEqual(run.call_args.kwargs.get('debug'), expected)

    def test_db_settings_come_from_environment(self):
        env = {'DB_HOST': 'db.example', 'DB_PORT': '3307', 'DB_USER': 'attend',
               'DB_PASSWORD': 'pw-from-env', 'DB_NAME': 'face_attendance_test'}
        with mock.patch.dict(os.environ, env), mock.patch.object(db_config.mysql.connector, 'connect') as connect:
            db_config.get_connection()
        kwargs = connect.call_args.kwargs
        self.assertEqual((kwargs['host'], kwargs['port'], kwargs['user'], kwargs['password'], kwargs['database']),
                         ('db.example', 3307, 'attend', 'pw-from-env', 'face_attendance_test'))
        self.assertIn('connection_timeout', kwargs)

    def test_no_credentials_hardcoded_in_app(self):
        with open(os.path.join(PROJECT_ROOT, 'app.py'), encoding='utf-8') as f:
            source = f.read()
        self.assertNotIn('mysql.connector.connect(', source)

    def test_env_file_is_git_ignored(self):
        result = subprocess.run(['git', 'check-ignore', '.env'], capture_output=True, text=True, cwd=PROJECT_ROOT)
        self.assertEqual(result.returncode, 0)


class ConnectionHandlingTests(unittest.TestCase):
    def setUp(self):
        appmod.app.config['TESTING'] = False  # exercise the real error handlers
        appmod.app.config['WTF_CSRF_ENABLED'] = False
        appmod.limiter.enabled = False
        self.addCleanup(appmod.app.config.__setitem__, 'TESTING', True)
        self.client = appmod.app.test_client()
        with self.client.session_transaction() as sess:
            sess['admin_username'] = 'hod'

    def test_connection_closed_even_when_view_fails(self):
        conn = FakeConn(fail=True)
        with mock.patch.object(appmod, 'open_connection', lambda: conn):
            resp = self.client.get('/admin/chart')
        self.assertEqual(resp.status_code, 503)
        self.assertTrue(conn.closed)

    def test_database_down_shows_friendly_page_without_details(self):
        def down():
            raise mysql.connector.Error('Access denied for user root@localhost (secret detail)')
        with mock.patch.object(appmod, 'open_connection', down):
            resp = self.client.get('/admin/dashboard')
        body = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 503)
        self.assertIn('database is currently unavailable', body)
        self.assertNotIn('secret detail', body)
        self.assertNotIn('Traceback', body)

    def test_one_connection_per_request(self):
        opened = []

        def opener():
            opened.append(FakeConn())
            return opened[-1]
        with mock.patch.object(appmod, 'open_connection', opener):
            self.assertEqual(self.client.get('/admin/chart').status_code, 200)
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].closed)

    def test_teacher_login_clears_previous_admin_session(self):
        row = {'username': 'fyt', 'class_name': 'FY', 'password': hash_password('tpw')}
        with mock.patch.object(appmod, 'get_connection', lambda: FakeConn([row])):
            self.client.post('/teacher', data={'username': 'fyt', 'password': 'tpw'})
        with self.client.session_transaction() as sess:
            self.assertNotIn('admin_username', sess)
            self.assertEqual(sess['teacher_username'], 'fyt')


if __name__ == '__main__':
    unittest.main()
