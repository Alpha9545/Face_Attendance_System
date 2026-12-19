"""Phase 9: authorization across ALL routes, security headers, production startup checks,
Linux (case-sensitive filesystem) compatibility and dependency declarations.

Run from the project root:  python -m unittest discover tests
"""
import ast
import importlib.metadata
import os
import re
import subprocess
import sys
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)

import app as appmod  # noqa: E402

PROJECT_FILES = ['app.py', 'attendance_report.py', 'db_config.py', 'face_engine.py', 'passwords.py', 'validation.py',
                 'train_model.py', 'wsgi.py', 'models.py', 'scripts/evaluate_recognizer.py',
                 'migrations/002_hash_passwords.py', 'migrations/003_data_integrity.py']

# Every endpoint must be listed here. A new route without a decision fails the test.
PUBLIC = {'home', 'register', 'student_login', 'teacher_login', 'admin_login', 'make_attendance', 'logout', 'static'}
TEACHER = {'teacher_dashboard', 'teacher_export_students', 'teacher_export_attendance',
           'teacher_export_matrix_csv', 'teacher_export_matrix_xlsx', 'teacher_report',
           'teacher_start_class', 'teacher_end_class', 'teacher_session_summary'}
ADMIN = {'admin_dashboard', 'admin_download', 'admin_chart', 'admin_end_session'}


class Db:
    def __call__(self):
        return self

    def cursor(self, **kw):
        class Cur:
            def execute(self, q, p=()):
                self.q = q

            def fetchone(self):
                if 'class_sessions' in self.q or 'FROM teachers WHERE' in self.q:
                    return None   # no active class session
                return {'total_students': 0, 'total_teachers': 0, 'count': 0}

            def fetchall(self):
                return []

            def close(self):
                pass
        return Cur()

    def close(self):
        pass


class AuthorizationMatrixTests(unittest.TestCase):
    def setUp(self):
        appmod.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        appmod.limiter.enabled = False

    def client_as(self, role):
        client = appmod.app.test_client()
        roles = {'teacher': {'teacher_username': 'fyt', 'teacher_class': 'FY'},
                 'admin': {'admin_username': 'hod'}, 'anonymous': {}}
        with client.session_transaction() as sess:
            sess.update(roles[role])
        return client

    def test_every_route_is_classified(self):
        endpoints = {rule.endpoint for rule in appmod.app.url_map.iter_rules()}
        self.assertEqual(endpoints - (PUBLIC | TEACHER | ADMIN), set(),
                         'new route(s): add them to PUBLIC, TEACHER or ADMIN after deciding who may use them')

    def urls(self, endpoints):
        return [str(r.rule) for r in appmod.app.url_map.iter_rules()
                if r.endpoint in endpoints and 'GET' in r.methods and not r.arguments]

    def test_admin_routes_only_for_admin(self):
        with mock.patch.object(appmod, 'get_connection', Db()):
            for role in ('anonymous', 'teacher'):
                for url in self.urls(ADMIN):
                    with self.subTest(role=role, url=url):
                        resp = self.client_as(role).get(url)
                        self.assertEqual(resp.status_code, 302)
                        self.assertTrue(resp.headers['Location'].endswith('/admin'))
            for url in self.urls(ADMIN):
                with self.subTest(role='admin', url=url):
                    self.assertEqual(self.client_as('admin').get(url).status_code, 200)

    def test_teacher_routes_only_for_teacher(self):
        with mock.patch.object(appmod, 'get_connection', Db()):
            for role in ('anonymous', 'admin'):
                for url in self.urls(TEACHER):
                    with self.subTest(role=role, url=url):
                        resp = self.client_as(role).get(url)
                        self.assertEqual(resp.status_code, 302)
                        self.assertTrue(resp.headers['Location'].endswith('/teacher'))
            for url in self.urls(TEACHER):
                with self.subTest(role='teacher', url=url):
                    self.assertEqual(self.client_as('teacher').get(url).status_code, 200)

    def test_public_pages_need_no_login(self):
        with mock.patch.object(appmod.face_engine, 'load_model', return_value=object()):
            for url in ['/', '/register', '/student', '/teacher', '/admin', '/make_attendance']:
                with self.subTest(url=url):
                    self.assertEqual(self.client_as('anonymous').get(url).status_code, 200)

    def test_state_changing_routes_reject_get(self):
        # Marking attendance and registering happen only via POST (CSRF-protected)
        with mock.patch.object(appmod.face_engine, 'load_model', return_value=object()), \
                mock.patch.object(appmod, 'get_connection', side_effect=AssertionError('no DB writes on GET')):
            for url in ['/make_attendance', '/register']:
                self.assertEqual(self.client_as('anonymous').get(url).status_code, 200)


class SecurityHeaderTests(unittest.TestCase):
    def test_headers_on_pages(self):
        resp = appmod.app.test_client().get('/')
        self.assertEqual(resp.headers['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(resp.headers['X-Frame-Options'], 'DENY')
        self.assertEqual(resp.headers['Referrer-Policy'], 'same-origin')
        self.assertIn('camera=(self)', resp.headers['Permissions-Policy'])
        self.assertIn('microphone=()', resp.headers['Permissions-Policy'])


def run_python(code, **env):
    full_env = {k: v for k, v in os.environ.items() if k not in ('SECRET_KEY', 'FLASK_DEBUG', 'TRUST_PROXY')}
    full_env.update(env)
    return subprocess.run([sys.executable, '-c', code], capture_output=True, text=True,
                          cwd=PROJECT_ROOT, env=full_env)


class ProductionStartupTests(unittest.TestCase):
    def test_check_production_settings(self):
        import importlib
        with mock.patch.dict(os.environ, {'SECRET_KEY': 'x' * 64, 'FLASK_DEBUG': '0'}):
            wsgi = importlib.import_module('wsgi')
        check = wsgi.check_production_settings
        self.assertEqual(check({'SECRET_KEY': 'x' * 64, 'FLASK_DEBUG': '0'}), [])
        self.assertEqual(len(check({})), 1)
        self.assertEqual(len(check({'SECRET_KEY': 'change-me'})), 1)
        self.assertEqual(len(check({'SECRET_KEY': 'x' * 64, 'FLASK_DEBUG': '1'})), 1)

    def test_wsgi_refuses_unsafe_setup(self):
        # Empty values are not overridden by .env, so these simulate a missing/unsafe config
        for env, reason in [({'SECRET_KEY': ''}, 'SECRET_KEY is not set'),
                            ({'SECRET_KEY': 'k' * 64, 'FLASK_DEBUG': '1'}, 'FLASK_DEBUG=1')]:
            with self.subTest(reason=reason):
                result = run_python('import wsgi', **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)

    def test_wsgi_exposes_app_when_configured(self):
        result = run_python("import wsgi; print(type(wsgi.application).__name__, wsgi.application.debug)",
                            SECRET_KEY='k' * 64, FLASK_DEBUG='0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().splitlines()[-1], 'Flask False')

    def test_proxy_support_is_opt_in(self):
        code = "import app; print(type(app.app.wsgi_app).__name__)"
        self.assertNotIn('ProxyFix', run_python(code, SECRET_KEY='k').stdout)
        self.assertIn('ProxyFix', run_python(code, SECRET_KEY='k', TRUST_PROXY='1').stdout)

    def test_rate_limit_uses_forwarded_ip_only_behind_trusted_proxy(self):
        code = ("import app\n"
                "app.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)\n"
                "c = app.app.test_client()\n"
                "codes = [c.post('/admin', data={'username': 'u', 'password': 'p'}, "
                "headers={'X-Forwarded-For': f'10.9.9.{i}'}).status_code for i in range(7)]\n"
                "print(429 in codes)")
        # Without TRUST_PROXY, spoofed X-Forwarded-For is ignored: same client -> limited
        self.assertEqual(run_python(code, SECRET_KEY='k').stdout.strip().splitlines()[-1], 'True')
        # With TRUST_PROXY, each forwarded IP is its own client -> not limited
        self.assertEqual(run_python(code, SECRET_KEY='k', TRUST_PROXY='1').stdout.strip().splitlines()[-1], 'False')


class LinuxCompatibilityTests(unittest.TestCase):
    """Linux filesystems are case-sensitive; Windows hides these mistakes."""

    def templates(self):
        folder = os.path.join(PROJECT_ROOT, 'templates')
        for name in os.listdir(folder):
            with open(os.path.join(folder, name), encoding='utf-8') as f:
                yield name, f.read()

    def test_render_template_names_match_files_exactly(self):
        on_disk = set(os.listdir(os.path.join(PROJECT_ROOT, 'templates')))
        with open(os.path.join(PROJECT_ROOT, 'app.py'), encoding='utf-8') as f:
            used = set(re.findall(r"render_template\(\s*['\"]([^'\"]+)['\"]", f.read()))
        self.assertEqual(used - on_disk, set())

    def test_static_files_referenced_by_templates_exist_exactly(self):
        for name, html in self.templates():
            for path in re.findall(r"url_for\('static', filename='([^']+)'\)", html):
                with self.subTest(template=name, path=path):
                    parts = path.split('/')
                    folder = os.path.join(PROJECT_ROOT, 'static')
                    for part in parts:
                        self.assertIn(part, os.listdir(folder), f'{path} (exact case) missing')
                        folder = os.path.join(folder, part)

    def test_internal_links_point_to_existing_routes(self):
        rules = {str(r.rule) for r in appmod.app.url_map.iter_rules()}
        for name, html in self.templates():
            for href in re.findall(r'''(?:href=|location\.href=)["']([^"'{]+)["']''', html):
                if href.startswith('/') and not href.startswith('//'):
                    with self.subTest(template=name, href=href):
                        self.assertIn(href.split('?')[0], rules)

    def test_project_imports_match_file_names_exactly(self):
        local = {os.path.splitext(f)[0] for f in os.listdir(PROJECT_ROOT) if f.endswith('.py')}
        for path in PROJECT_FILES:
            with open(os.path.join(PROJECT_ROOT, path), encoding='utf-8') as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                    [node.module] if isinstance(node, ast.ImportFrom) and node.module and node.level == 0 else []
                for n in names:
                    top = n.split('.')[0]
                    if top.lower() in {l.lower() for l in local}:
                        with self.subTest(file=path, module=top):
                            self.assertIn(top, local)

    def test_no_windows_only_calls(self):
        for path in PROJECT_FILES:
            with open(os.path.join(PROJECT_ROOT, path), encoding='utf-8') as f:
                src = f.read()
            for bad in ('CAP_DSHOW', 'os.startfile', 'winreg', 'msvcrt', 'os.system(', 'cv2.imshow'):
                with self.subTest(file=path, call=bad):
                    self.assertNotIn(bad, src)


class DependencyTests(unittest.TestCase):
    def requirements(self):
        with open(os.path.join(PROJECT_ROOT, 'requirements.txt'), encoding='utf-8') as f:
            lines = [l.split(';')[0].strip() for l in f if l.strip() and not l.startswith('#')]
        return {re.split(r'[=<>~!]', l)[0].strip().lower().replace('_', '-') for l in lines}

    def test_no_conflicting_or_unbuildable_packages(self):
        reqs = self.requirements()
        self.assertEqual(len({'opencv-python', 'opencv-contrib-python', 'opencv-python-headless',
                              'opencv-contrib-python-headless'} & reqs), 1)
        self.assertIn('opencv-contrib-python-headless', reqs)  # cv2.face (LBPH) needs contrib
        self.assertNotIn('mysqlclient', reqs)

    def test_every_third_party_import_is_declared(self):
        reqs = self.requirements()
        dist_of = importlib.metadata.packages_distributions()
        stdlib = set(sys.stdlib_module_names)
        local = {os.path.splitext(f)[0] for f in os.listdir(PROJECT_ROOT) if f.endswith('.py')}
        for path in PROJECT_FILES:
            with open(os.path.join(PROJECT_ROOT, path), encoding='utf-8') as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    mods = [node.module]
                else:
                    continue
                for mod in mods:
                    top = mod.split('.')[0]
                    if top in stdlib or top in local:
                        continue
                    dists = {d.lower().replace('_', '-') for d in dist_of.get(top, [])}
                    with self.subTest(file=path, module=top):
                        self.assertTrue(dists & reqs, f'{top} (from {dists or "?"}) not in requirements.txt')

    def test_cv2_face_module_available(self):
        import cv2
        self.assertTrue(hasattr(cv2, 'face'), 'LBPH needs opencv-contrib (cv2.face)')


if __name__ == '__main__':
    unittest.main()
