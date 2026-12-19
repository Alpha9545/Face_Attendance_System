"""Phase 8: dashboard numbers, CSV export (incl. formula injection), teacher exports,
student page and front-end script health. DB mocked.

Run from the project root:  python -m unittest discover tests
"""
import csv
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)

import app as appmod  # noqa: E402
from passwords import hash_password  # noqa: E402

NODE = shutil.which('node')


class Db:
    """Fake DB answering by query text. `rows` maps a SQL fragment to fetchall results,
    `one` maps a fragment to a fetchone result. Records every query."""

    def __init__(self, rows=None, one=None):
        self.rows, self.one, self.executed = rows or {}, one or {}, []

    def __call__(self):
        return self

    def cursor(self, **kw):
        db = self

        class Cur:
            def execute(self, q, p=()):
                self.q = ' '.join(q.split())
                db.executed.append((self.q, p))

            def _match(self, table):
                return next((v for k, v in table.items() if k in self.q), None)

            def fetchall(self):
                return self._match(db.rows) or []

            def fetchone(self):
                return self._match(db.one)

            def close(self):
                pass
        return Cur()

    def commit(self):
        pass

    def close(self):
        pass


def parse_csv(resp):
    return list(csv.reader(io.StringIO(resp.get_data(as_text=True))))


class CsvCellTests(unittest.TestCase):
    def test_formula_injection_is_neutralised(self):
        for evil in ['=HYPERLINK("http://x","click")', '+1+1', '-2+3', '@SUM(A1)', '\t=1', '\r=1']:
            with self.subTest(evil=evil):
                self.assertEqual(appmod.csv_cell(evil), "'" + evil)

    def test_normal_values_unchanged(self):
        self.assertEqual(appmod.csv_cell('Asha Patil'), 'Asha Patil')
        self.assertEqual(appmod.csv_cell('5950'), '5950')
        self.assertEqual(appmod.csv_cell(5950), '5950')
        self.assertEqual(appmod.csv_cell(date(2025, 7, 26)), '2025-07-26')
        self.assertEqual(appmod.csv_cell(None), '')

    def test_mysql_time_values_are_zero_padded(self):
        self.assertEqual(appmod.csv_cell(timedelta(hours=9, minutes=3, seconds=5)), '09:03:05')
        self.assertEqual(appmod.csv_cell(timedelta(hours=23, minutes=59, seconds=59)), '23:59:59')
        self.assertEqual(appmod.csv_cell(timedelta(0)), '00:00:00')


class ExportRouteTests(unittest.TestCase):
    EVIL = '=HYPERLINK("http://evil","x")'

    def setUp(self):
        appmod.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        appmod.limiter.enabled = False
        self.client = appmod.app.test_client()

    def login(self, **values):
        with self.client.session_transaction() as sess:
            sess.update(values)

    def test_admin_csv_escapes_and_orders(self):
        self.login(admin_username='hod')
        db = Db(rows={'FROM attendance a': [('5950', self.EVIL, 'TY', date(2025, 7, 26), timedelta(hours=9, minutes=3))]})
        with mock.patch.object(appmod, 'get_connection', db):
            resp = self.client.get('/admin/download')
        rows = parse_csv(resp)
        self.assertEqual(rows[0], ['Roll No', 'Name', 'Class', 'Date', 'Time'])
        self.assertEqual(rows[1], ['5950', "'" + self.EVIL, 'TY', '2025-07-26', '09:03:00'])
        self.assertIn('ORDER BY a.date DESC, a.time DESC', db.executed[0][0])

    def test_teacher_exports_need_teacher_login(self):
        for url in ['/teacher/export/students', '/teacher/export/attendance']:
            with self.subTest(url=url, who='anonymous'):
                resp = appmod.app.test_client().get(url)
                self.assertEqual(resp.status_code, 302)
                self.assertTrue(resp.headers['Location'].endswith('/teacher'))
        self.login(admin_username='hod')  # an admin session is not a teacher session
        self.assertEqual(self.client.get('/teacher/export/students').status_code, 302)

    def test_teacher_student_export_is_limited_to_own_class(self):
        self.login(teacher_username='fyt', teacher_class='FY')
        db = Db(rows={'FROM students': [('5950', self.EVIL, '202310931')]})
        with mock.patch.object(appmod, 'get_connection', db):
            resp = self.client.get('/teacher/export/students?class_name=TY')
        self.assertEqual(db.executed[0][1], ('FY',))   # session class, not the query string
        self.assertIn('students_FY.csv', resp.headers['Content-Disposition'])
        self.assertEqual(parse_csv(resp)[1], ['5950', "'" + self.EVIL, '202310931'])

    def test_teacher_attendance_export_all_and_today(self):
        self.login(teacher_username='fyt', teacher_class='FY')
        db = Db(rows={'FROM attendance a': [('5950', 'Asha', date(2025, 7, 26), timedelta(hours=9))]})
        with mock.patch.object(appmod, 'get_connection', db):
            all_resp = self.client.get('/teacher/export/attendance')
            today_resp = self.client.get('/teacher/export/attendance?filter=today')
        self.assertEqual(db.executed[0][1], ('FY',))
        self.assertEqual(db.executed[1][1], ('FY', datetime.now().date()))
        self.assertEqual(parse_csv(all_resp)[1], ['5950', 'Asha', '2025-07-26', '09:00:00'])
        self.assertIn(f"attendance_FY_{datetime.now():%Y-%m-%d}.csv", today_resp.headers['Content-Disposition'])

    def test_teacher_dashboard_links_to_real_exports(self):
        self.login(teacher_username='fyt', teacher_class='FY')
        db = Db(rows={'FROM students': [{'rollno': '5950', 'name': 'Asha'}]})
        with mock.patch.object(appmod, 'get_connection', db):
            html = self.client.get('/teacher_dashboard').get_data(as_text=True)
            html_today = self.client.get('/teacher_dashboard?filter=today').get_data(as_text=True)
        self.assertIn('href="/teacher/export/students"', html)
        self.assertIn('href="/teacher/export/attendance"', html)   # "Export All" log
        today = datetime.now().date().isoformat()
        # The log export follows the selected range (the old ?filter=today link = Today preset)
        self.assertIn(f'href="/teacher/export/attendance?start={today}&amp;end={today}"', html_today)
        self.assertNotIn('alert(', html)
        self.assertNotIn('chart.js', html)


class StudentStatsTests(unittest.TestCase):
    def stats(self, records, class_days):
        cursor = Db(one={'class_days': {'class_days': class_days}}).cursor()
        return appmod.student_attendance_stats(cursor, 'FY', records)

    def test_no_records(self):
        self.assertEqual(self.stats([], 10), {'present_days': 0, 'class_days': 0, 'attendance_rate': 0.0})

    def test_rate_uses_class_days_and_counts_each_day_once(self):
        records = [{'date': date(2025, 8, 1)}, {'date': date(2025, 8, 1)}, {'date': date(2025, 8, 2)}]
        self.assertEqual(self.stats(records, 4), {'present_days': 2, 'class_days': 4, 'attendance_rate': 50.0})

    def test_rate_never_exceeds_100(self):
        records = [{'date': date(2025, 8, d)} for d in range(1, 41 if False else 31)]
        self.assertEqual(self.stats(records, 3)['attendance_rate'], 100.0)  # old formula: records/30

    def test_counts_from_first_attendance_day(self):
        cursor = Db(one={'class_days': {'class_days': 5}}).cursor()
        db_queries = []
        orig = cursor.execute

        def spy(q, p=()):
            db_queries.append(p)
            orig(q, p)
        cursor.execute = spy
        appmod.student_attendance_stats(cursor, 'FY', [{'date': date(2025, 9, 3)}, {'date': date(2025, 8, 20)}])
        self.assertEqual(db_queries[0], ('FY', date(2025, 8, 20)))


class StudentPageTests(unittest.TestCase):
    def setUp(self):
        appmod.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        appmod.limiter.enabled = False
        self.client = appmod.app.test_client()

    def test_student_page_shows_real_rate_and_no_third_party_avatar(self):
        student = {'rollno': '5950', 'name': 'Asha Patil', 'student_id': 'S1', 'class_name': 'FY',
                   'password': hash_password('pw-123456')}
        records = [{'date': date(2025, 8, 1), 'time': timedelta(hours=9)},
                   {'date': date(2025, 8, 2), 'time': timedelta(hours=9)}]
        db = Db(rows={'FROM students': [student], 'FROM attendance': records},
                one={'class_days': {'class_days': 4}})
        with mock.patch.object(appmod, 'get_connection', db):
            html = self.client.post('/student', data={'rollno': '5950', 'password': 'pw-123456'}).get_data(as_text=True)
        self.assertIn('50.0%', html)
        self.assertIn('Present on 2 of 4 days', html)
        self.assertNotIn('ui-avatars.com', html)
        self.assertRegex(html, r'profile-initials[^>]*>\s*AP\s*<')
        scripts = ''.join(re.findall(r'<script.*?</script>', html, re.S))
        self.assertNotIn('exportBtn', scripts)   # referenced a button that is commented out
        self.assertNotIn('attendanceChart', scripts)
        self.assertNotIn('chart.js', html)


class AdminDashboardTests(unittest.TestCase):
    def test_absent_never_negative_and_pie_labels_counts(self):
        client = appmod.app.test_client()
        with client.session_transaction() as sess:
            sess['admin_username'] = 'hod'
        db = Db(one={'total_students': {'total_students': 2}, 'total_teachers': {'total_teachers': 3},
                     'AS count': {'count': 5}})
        with mock.patch.object(appmod, 'get_connection', db):
            html = client.get('/admin/dashboard').get_data(as_text=True)
        self.assertIn('data: [5, 0]', html)
        self.assertIn('${value} (${pct}%)', html)
        self.assertIn('if (classCanvas)', html)


ACTIVE_FY_SESSION = {'id': 7, 'class_name': 'FY', 'status': 'ACTIVE', 'teacher_id': 1, 'teacher_name': 'fyt',
                     'started_at': datetime.now() - timedelta(minutes=5), 'ended_at': None}


class StaleFlashTests(unittest.TestCase):
    def test_already_marked_does_not_leave_a_flash_for_the_register_page(self):
        appmod.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        appmod.limiter.enabled = False
        client = appmod.app.test_client()
        student = {'rollno': '5950', 'name': 'Asha', 'class_name': 'FY'}
        with mock.patch.object(appmod.face_engine, 'load_model', return_value=object()), \
                mock.patch.object(appmod, 'decode_frames', return_value=['frame']), \
                mock.patch.object(appmod, 'identify_from_frames', return_value=('5950', None)), \
                mock.patch.object(appmod, 'record_attendance', return_value='already'), \
                mock.patch.object(appmod, 'get_connection', Db(one={'FROM students': student,
                                                                    'FROM class_sessions': ACTIVE_FY_SESSION})):
            resp = client.post('/make_attendance', data={'class_name': 'FY', 'session_id': '7'})
        self.assertIn('Asha', resp.get_data(as_text=True))
        self.assertNotIn('already marked', client.get('/register').get_data(as_text=True).lower())


@unittest.skipUnless(NODE, 'node not installed')
class FrontEndScriptSyntaxTests(unittest.TestCase):
    """Every inline <script> on every rendered page must at least parse."""

    def pages(self):
        appmod.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        appmod.limiter.enabled = False
        client = appmod.app.test_client()
        with client.session_transaction() as sess:
            sess.update(admin_username='hod', teacher_username='fyt', teacher_class='FY')
        student = {'rollno': '5950', 'name': 'Asha Patil', 'student_id': 'S1', 'class_name': 'FY',
                   'password': hash_password('pw-123456')}
        db = Db(rows={'as attendance_count': [('FY', 1)],   # /admin/chart reads tuples
                      'GROUP BY s.class_name': [{'class_name': 'FY', 'total': 1}],
                      'FROM students': [student],
                      'FROM attendance': [{'date': date(2025, 8, 1), 'time': timedelta(hours=9),
                                           'rollno': '5950', 'name': 'Asha', 'class_name': 'FY'}]},
                one={'total_students': {'total_students': 1}, 'total_teachers': {'total_teachers': 1},
                     'AS count': {'count': 1}, 'class_days': {'class_days': 1}})
        with mock.patch.object(appmod, 'get_connection', db), \
                mock.patch.object(appmod.face_engine, 'load_model', return_value=object()):
            for url in ['/', '/register', '/make_attendance', '/student', '/teacher', '/admin',
                        '/teacher_dashboard', '/admin/dashboard', '/admin/chart']:
                yield url, client.get(url).get_data(as_text=True)
            yield 'student page', client.post('/student', data={'rollno': '5950', 'password': 'pw-123456'}).get_data(as_text=True)

    def test_inline_scripts_parse(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        checked = 0
        for url, html in self.pages():
            for i, script in enumerate(re.findall(r'<script>(.*?)</script>', html, re.S)):
                path = os.path.join(tmp, f'{checked}.js')
                with open(path, 'w', encoding='utf-8') as f:
                    f.write(script)
                result = subprocess.run([NODE, '--check', path], capture_output=True, text=True)
                with self.subTest(page=url, script=i):
                    self.assertEqual(result.returncode, 0, result.stderr)
                checked += 1
        self.assertGreater(checked, 5)

    def test_shared_capture_script_parses(self):
        result = subprocess.run([NODE, '--check', os.path.join(PROJECT_ROOT, 'static', 'js', 'face_capture.js')],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
