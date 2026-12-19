"""Teacher dashboard date-range filter, attendance matrix, summary cards and exports.

Unit tests for the date validation and matrix maths, route tests against an in-memory
fake database, and (when FA_TEST_DB_PORT is set) the real SQL against a throwaway
MariaDB/MySQL database that is created and dropped by the test.

Run from the project root:  python -m unittest discover tests
"""
import csv
import io
import os
import re
import shutil
import subprocess
import sys
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)

from openpyxl import load_workbook  # noqa: E402

import app as appmod  # noqa: E402
from attendance_report import (build_matrix, page_of_dates, today_summary, roll_sort_key,  # noqa: E402
                               ABSENT, NO_CLASS, PRESENT)
from validation import clean_date_range, MAX_RANGE_DAYS  # noqa: E402

TODAY = date(2026, 12, 19)
EVIL = '=HYPERLINK("http://x","y")'


# ---------------------------------------------------------------- date range validation
class DateRangeTests(unittest.TestCase):
    def check(self, args, today=TODAY):
        return clean_date_range(args, today)

    def test_default_is_current_month(self):
        r = self.check({})
        self.assertEqual((r['start'], r['end'], r['preset'], r['error']), (date(2026, 12, 1), TODAY, 'month', None))

    def test_presets(self):
        expected = {'today': (TODAY, TODAY),
                    'last7': (date(2026, 12, 13), TODAY),
                    'last30': (date(2026, 11, 20), TODAY),
                    'month': (date(2026, 12, 1), TODAY)}
        for preset, (start, end) in expected.items():
            with self.subTest(preset=preset):
                r = self.check({'range': preset})
                self.assertEqual((r['start'], r['end'], r['error']), (start, end, None))
                self.assertEqual((r['start_input'], r['end_input']), (start.isoformat(), end.isoformat()))

    def test_legacy_today_link(self):
        r = self.check({'filter': 'today'})
        self.assertEqual((r['start'], r['end'], r['preset']), (TODAY, TODAY, 'today'))

    def test_custom_range(self):
        r = self.check({'start': '2026-12-01', 'end': '2026-12-07'})
        self.assertEqual((r['start'], r['end'], r['preset'], r['error']),
                         (date(2026, 12, 1), date(2026, 12, 7), 'custom', None))

    def test_single_day_and_today_as_end_are_valid(self):
        self.assertIsNone(self.check({'start': '2026-12-19', 'end': '2026-12-19'})['error'])

    def test_invalid_ranges_fall_back_to_month_and_keep_inputs(self):
        cases = {
            ('2026-12-07', '2026-12-01'): 'start date cannot be after',
            ('2026-12-01', '2026-12-20'): 'cannot be in the future',
            ('2026-12-01', ''): 'both a start date and an end date',
            ('', '2026-12-01'): 'both a start date and an end date',
            ('2026-02-30', '2026-03-01'): 'valid dates',
            ('yesterday', '2026-12-01'): 'valid dates',
            ('2025-01-01', '2026-12-01'): f'at most {MAX_RANGE_DAYS} days',
        }
        for (start, end), message in cases.items():
            with self.subTest(start=start, end=end):
                r = self.check({'range': 'custom', 'start': start, 'end': end})
                self.assertIn(message, r['error'])
                self.assertEqual((r['start'], r['end']), (date(2026, 12, 1), TODAY))
                self.assertEqual((r['start_input'], r['end_input']), (start, end))   # preserved

    def test_unknown_preset_is_rejected(self):
        r = self.check({'range': 'everything'})
        self.assertIsNotNone(r['error'])
        self.assertEqual((r['start'], r['end']), (date(2026, 12, 1), TODAY))

    def test_inputs_are_truncated(self):
        r = self.check({'start': '2026-12-01' + 'x' * 500, 'end': '2026-12-02'})
        self.assertEqual(r['start'], date(2026, 12, 1))


# ---------------------------------------------------------------- matrix maths
def students(*pairs):
    return [{'rollno': r, 'name': n} for r, n in pairs]


class MatrixTests(unittest.TestCase):
    START, END = date(2026, 12, 1), date(2026, 12, 7)

    def test_spec_example(self):
        """Seven class days, each student present 5 -> 5 / 2 / 71.43%."""
        days = [self.START + timedelta(d) for d in range(7)]
        pattern = {'101': 'PPAPPPA', '102': 'PAPPPAP', '103': 'APPPAPP'}
        pairs = [(r, days[i]) for r, p in pattern.items() for i, c in enumerate(p) if c == 'P']
        m = build_matrix(students(('101', 'A'), ('102', 'B'), ('103', 'C')), pairs, self.START, self.END)
        self.assertEqual(len(m['dates']), 7)
        for row in m['rows']:
            with self.subTest(rollno=row['rollno']):
                self.assertEqual(''.join(row['statuses']), pattern[row['rollno']])
                self.assertEqual((row['present'], row['absent'], row['percentage']), (5, 2, 71.43))
                self.assertTrue(row['low'])
        self.assertEqual(m['summary']['average'], 71.43)
        self.assertEqual(m['summary']['class_days'], 7)
        self.assertEqual(m['summary']['total_present'], 15)
        self.assertEqual(m['summary']['total_absent'], 6)

    def test_student_without_records_is_absent_on_class_days(self):
        m = build_matrix(students(('1', 'Has'), ('2', 'None')), [('1', date(2026, 12, 2))], self.START, self.END)
        none = m['rows'][1]
        self.assertEqual(none['statuses'][1], ABSENT)
        self.assertEqual((none['present'], none['absent'], none['percentage']), (0, 1, 0.0))

    def test_days_without_class_are_not_absent(self):
        m = build_matrix(students(('1', 'A'), ('2', 'B')), [('1', date(2026, 12, 2))], self.START, self.END)
        self.assertEqual(m['rows'][1]['statuses'], [NO_CLASS, ABSENT] + [NO_CLASS] * 5)
        self.assertEqual(m['rows'][0]['statuses'][1], PRESENT)
        self.assertEqual(m['summary']['class_days'], 1)

    def test_duplicates_count_once(self):
        d = date(2026, 12, 3)
        m = build_matrix(students(('1', 'A'), ('2', 'B')), [('1', d), ('1', d), ('1', d), ('2', date(2026, 12, 4))],
                         self.START, self.END)
        row = m['rows'][0]
        self.assertEqual((row['present'], row['absent'], row['percentage']), (1, 1, 50.0))
        self.assertEqual(m['daily_present'][2], 1)

    def test_records_outside_range_or_class_are_ignored(self):
        pairs = [('1', date(2026, 11, 30)), ('1', date(2026, 12, 8)), ('999', date(2026, 12, 2)),
                 ('1', date(2026, 12, 1))]
        m = build_matrix(students(('1', 'A')), pairs, self.START, self.END)
        self.assertEqual((m['rows'][0]['present'], m['summary']['class_days']), (1, 1))
        self.assertEqual(m['rows'][0]['percentage'], 100.0)

    def test_empty_records(self):
        m = build_matrix(students(('1', 'A')), [], self.START, self.END)
        self.assertEqual(m['rows'][0]['statuses'], [NO_CLASS] * 7)
        self.assertIsNone(m['rows'][0]['percentage'])
        self.assertFalse(m['rows'][0]['low'])
        self.assertIsNone(m['summary']['average'])

    def test_no_students(self):
        m = build_matrix([], [('1', date(2026, 12, 1))], self.START, self.END)
        self.assertEqual((m['rows'], m['summary']['students'], m['summary']['average']), ([], 0, None))

    def test_percentage_rounding_and_threshold(self):
        days = [date(2026, 12, d) for d in range(1, 4)]
        m = build_matrix(students(('1', 'A'), ('2', 'B'), ('3', 'C')),
                         [('1', days[0]), ('1', days[1]), ('2', days[0]), ('2', days[1]), ('2', days[2]),
                          ('3', days[2])], days[0], days[2])
        self.assertEqual([r['percentage'] for r in m['rows']], [66.67, 100.0, 33.33])
        self.assertEqual([r['low'] for r in m['rows']], [True, False, True])
        self.assertEqual(m['summary']['average'], 66.67)   # 6 present / (3 x 3)
        self.assertEqual(m['summary']['low_count'], 2)

    def test_roll_numbers_sort_numerically(self):
        m = build_matrix(students(('10', 'X'), ('2', 'Y'), ('1', 'Z')), [], self.START, self.END)
        self.assertEqual([r['rollno'] for r in m['rows']], ['1', '2', '10'])
        self.assertLess(roll_sort_key('99'), roll_sort_key('abc'))

    def test_paging_dates(self):
        self.assertEqual(page_of_dates(7, None), (0, 7, 1, 1))
        self.assertEqual(page_of_dates(62, 2), (31, 62, 2, 2))
        self.assertEqual(page_of_dates(62, '99'), (31, 62, 2, 2))
        self.assertEqual(page_of_dates(62, 'x'), (0, 31, 1, 2))
        self.assertEqual(page_of_dates(366, 12), (341, 366, 12, 12))

    def test_today_summary(self):
        self.assertEqual(today_summary(8, 6), {'present': 6, 'absent': 2, 'percentage': 75.0})
        self.assertEqual(today_summary(0, 0), {'present': 0, 'absent': 0, 'percentage': None})
        self.assertEqual(today_summary(3, 5)['absent'], 0)


# ---------------------------------------------------------------- routes (fake database)
class School:
    """In-memory stand-in for the database that understands the teacher queries."""

    def __init__(self, students, attendance):
        self.students = students            # list of (rollno, name, class_name)
        self.attendance = attendance        # list of (rollno, date, time-delta)
        self.executed = []

    def __call__(self):
        return self

    def close(self):
        pass

    def cursor(self, dictionary=False, **kw):
        school = self

        class Cur:
            def execute(self, q, p=()):
                self.q, self.p = ' '.join(q.split()), p
                school.executed.append((self.q, p))

            def _rows(self):
                q, p = self.q, self.p
                klass = {r: c for r, _, c in school.students}
                names = {r: n for r, n, _ in school.students}
                if q.startswith('SELECT rollno, name FROM students WHERE class_name'):
                    rows = sorted(((r, n) for r, n, c in school.students if c == p[0]), key=lambda x: int(x[0]))
                    return [{'rollno': r, 'name': n} for r, n in rows] if dictionary else rows
                if q.startswith('SELECT rollno, name, student_id FROM students'):
                    return [(r, n, 'ID' + r) for r, n, c in school.students if c == p[0]]
                if 'FROM class_sessions' in q:
                    return []          # no class sessions in these tests
                if q.startswith('SELECT id FROM teachers'):
                    return [{'id': 1}]
                in_range = [(r, d, t) for r, d, t in school.attendance
                            if klass.get(r) == p[0] and (len(p) < 3 or p[1] <= d <= p[2])
                            and ('a.date = %s' not in q or d == p[1])]
                if q.startswith('SELECT DISTINCT a.rollno, a.date'):
                    return [{'rollno': r, 'date': d} for r, d in sorted({(r, d) for r, d, _ in in_range})]
                if q.startswith('SELECT a.rollno, s.name, a.date, a.time'):
                    rows = [(r, names[r], d, t) for r, d, t in sorted(in_range, key=lambda x: (x[1], x[2]), reverse=True)]
                    keys = ('rollno', 'name', 'date', 'time')
                    return [dict(zip(keys, row)) for row in rows] if dictionary else rows
                raise AssertionError(f'unexpected query: {q}')

            def fetchall(self):
                return self._rows()

            def fetchone(self):
                rows = self._rows()
                return rows[0] if rows else None

            def close(self):
                pass
        return Cur()


def parse_csv(resp):
    return list(csv.reader(io.StringIO(resp.get_data(as_text=True))))


class RouteTestCase(unittest.TestCase):
    TODAY = datetime.now().date()

    def setUp(self):
        appmod.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        appmod.limiter.enabled = False
        self.client = appmod.app.test_client()
        t = self.TODAY
        self.d1, self.d2, self.d3 = t - timedelta(days=2), t - timedelta(days=1), t
        nine = timedelta(hours=9)
        self.school = School(
            students=[('101', 'Asha', 'FY'), ('102', EVIL, 'FY'), ('103', 'Never Here', 'FY'), ('201', 'Other', 'TY')],
            attendance=[('101', self.d1, nine), ('101', self.d1, nine + timedelta(minutes=5)),   # duplicate
                        ('101', self.d2, nine), ('102', self.d2, nine), ('101', self.d3, nine),
                        ('201', self.d1, nine), ('201', self.d2, nine), ('201', self.d3, nine)])
        self.patch = mock.patch.object(appmod, 'get_connection', self.school)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def login(self, klass='FY'):
        with self.client.session_transaction() as sess:
            sess['teacher_username'] = 'fyt'
            sess['teacher_class'] = klass
            sess['teacher_id'] = 1          # stored at login

    def range_qs(self):
        return f'start={self.d1}&end={self.d3}'


class DashboardRouteTests(RouteTestCase):
    def get(self, qs=''):
        self.login()
        resp = self.client.get('/teacher_dashboard' + (f'?{qs}' if qs else ''))
        self.assertEqual(resp.status_code, 200)
        return resp.get_data(as_text=True)

    def row_html(self, html, rollno):
        match = re.search(rf'<tr[^>]*data-roll="{rollno}".*?</tr>', html, re.S)
        self.assertIsNotNone(match, f'no matrix row for {rollno}')
        return match.group(0)

    def test_matrix_rows_statuses_and_totals(self):
        html = self.get(self.range_qs())
        asha, evil, never = (self.row_html(html, r) for r in ('101', '102', '103'))
        self.assertEqual(re.findall(r'status status-(\w+)', asha), ['P', 'P', 'P'])
        self.assertIn('100.00%', asha)
        self.assertEqual(re.findall(r'status status-(\w+)', evil), ['A', 'P', 'A'])
        self.assertIn('33.33%', evil)
        self.assertEqual(re.findall(r'status status-(\w+)', never), ['A', 'A', 'A'])   # no records at all
        self.assertIn('0.00%', never)
        self.assertNotIn('data-roll="201"', html)                                     # other class
        self.assertIn('&#34;http://x&#34;', html)                                      # escaped, not raw
        self.assertIn(f'Selected Date Range: <strong>{self.d1:%d-%m-%Y} to {self.d3:%d-%m-%Y}</strong>', html)

    def test_cards_show_database_values(self):
        html = self.get(self.range_qs())
        stat = lambda name: re.search(rf'data-stat="{name}">([^<]*)<', html).group(1)
        self.assertEqual(stat('total'), '3')
        self.assertEqual(stat('present-today'), '1')
        self.assertEqual(stat('absent-today'), '2')
        self.assertEqual(stat('today-pct'), '33.33%')
        self.assertEqual(stat('period-avg'), '44.44%')     # 4 present / (3 students x 3 days)

    def test_today_card_when_range_excludes_today(self):
        # range = the day before yesterday only; today's numbers need their own query
        html = self.get(f'start={self.d1}&end={self.d1}')
        self.assertEqual(re.search(r'data-stat="present-today">([^<]*)<', html).group(1), '1')
        today_queries = [p for q, p in self.school.executed if 'SELECT DISTINCT' in q and p[1:] == (self.d3, self.d3)]
        self.assertEqual(today_queries, [('FY', self.d3, self.d3)])

    def test_class_comes_from_session_only(self):
        self.get(self.range_qs() + '&class_name=TY&class=TY')
        for q, p in self.school.executed:
            self.assertEqual(p[0], 'FY', q)

    def test_selected_dates_are_preserved_in_form_and_links(self):
        html = self.get(self.range_qs())
        self.assertIn(f'id="startDate" name="start" value="{self.d1}"', html)
        self.assertIn(f'id="endDate" name="end" value="{self.d3}"', html)
        self.assertIn(f'/teacher/export/matrix.csv?start={self.d1}&amp;end={self.d3}', html)
        self.assertIn(f'/teacher/export/matrix.xlsx?start={self.d1}&amp;end={self.d3}', html)
        self.assertIn(f'/teacher/report?start={self.d1}&amp;end={self.d3}', html)

    def test_invalid_range_shows_error_and_this_month(self):
        html = self.get(f'start={self.d3}&end={self.d1}')
        self.assertIn('The start date cannot be after the end date.', html)
        self.assertIn(f'name="start" value="{self.d3}"', html)          # user's input kept
        q, p = next((q, p) for q, p in self.school.executed if 'SELECT DISTINCT' in q)
        self.assertEqual(p, ('FY', self.TODAY.replace(day=1), self.TODAY))

    def test_future_end_date_rejected(self):
        future = self.TODAY + timedelta(days=3)
        html = self.get(f'start={self.d1}&end={future}')
        self.assertIn('The end date cannot be in the future.', html)
        for q, p in self.school.executed:
            if 'BETWEEN' in q:
                self.assertLessEqual(p[2], self.TODAY)

    def test_empty_period_message(self):
        html = self.get('start=2020-01-01&end=2020-01-31')
        self.assertIn('No attendance records for this period', html)
        self.assertNotIn('id="matrixTable"', html)

    def test_no_students_message(self):
        self.school.students = []
        html = self.get()
        self.assertIn('No students in class FY yet', html)

    def test_long_range_is_paged_but_totals_cover_everything(self):
        start = self.TODAY - timedelta(days=99)
        html = self.get(f'start={start}&end={self.TODAY}&page=4')
        self.assertIn('(7 of 100 days)', html)                 # 31 + 31 + 31 + 7
        self.assertIn(f'start={start}', html.split('aria-label="Date pages"')[1])
        self.assertIn('100.00%', self.row_html(html, '101'))   # totals still over all 100 days
        self.assertEqual(len(re.findall(r'<span class="current">', html)), 1)

    def test_check_in_log_and_student_list_kept(self):
        html = self.get(self.range_qs())
        self.assertIn('Check-in Log', html)
        self.assertIn('(5 records in range)', html)
        self.assertIn('Student List', html)
        self.assertIn('href="/teacher/export/students"', html)

    def test_dashboard_not_cached(self):
        self.login()
        self.assertEqual(self.client.get('/teacher_dashboard').headers['Cache-Control'], 'no-store')

    def test_query_count_does_not_grow_with_students_or_days(self):
        self.get(self.range_qs())
        small = len(self.school.executed)
        self.school.executed.clear()
        self.school.students += [(str(300 + i), f'S {i}', 'FY') for i in range(50)]
        self.get(f'start={self.TODAY - timedelta(days=200)}&end={self.TODAY}')
        self.assertEqual(len(self.school.executed), small)
        self.assertLessEqual(small, 9)


class ExportRouteTests(RouteTestCase):
    def test_csv_matrix(self):
        self.login()
        resp = self.client.get(f'/teacher/export/matrix.csv?{self.range_qs()}')
        self.assertEqual(resp.status_code, 200)
        self.assertIn(f'attendance_matrix_FY_{self.d1}_to_{self.d3}.csv', resp.headers['Content-Disposition'])
        rows = parse_csv(resp)
        self.assertEqual(rows[0], ['Roll No', 'Student Name', str(self.d1), str(self.d2), str(self.d3),
                                   'Total Present', 'Total Absent', 'Attendance %'])
        self.assertEqual(rows[1], ['101', 'Asha', 'P', 'P', 'P', '3', '0', '100.0'])
        self.assertEqual(rows[2], ['102', "'" + EVIL, 'A', 'P', 'A', '1', '2', '33.33'])   # formula escaped
        self.assertEqual(rows[3], ['103', 'Never Here', 'A', 'A', 'A', '0', '3', '0.0'])
        self.assertEqual(len(rows), 4)                                                     # no TY student

    def test_csv_days_without_class_are_blank(self):
        self.login()
        rows = parse_csv(self.client.get(f'/teacher/export/matrix.csv?start={self.d1 - timedelta(days=1)}&end={self.d1}'))
        self.assertEqual(rows[1][2:4], ['', 'P'])

    def test_xlsx_matrix(self):
        self.login()
        resp = self.client.get(f'/teacher/export/matrix.xlsx?{self.range_qs()}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        data = resp.get_data()
        ws = load_workbook(io.BytesIO(data)).active
        values = [[c.value for c in row] for row in ws.iter_rows()]
        self.assertEqual(values[1][:2], ['Class', 'FY'])
        self.assertEqual(values[2][1], f'{self.d1:%d-%m-%Y} to {self.d3:%d-%m-%Y}')
        header_i = next(i for i, row in enumerate(values) if row[0] == 'Roll No')
        self.assertEqual(values[header_i][-3:], ['Total Present', 'Total Absent', 'Attendance %'])
        self.assertEqual(values[header_i + 1], ['101', 'Asha', 'P', 'P', 'P', 3, 0, 100.0])
        self.assertEqual(values[header_i + 2], ['102', EVIL, 'A', 'P', 'A', 1, 2, 33.33])
        self.assertEqual(values[header_i + 3], ['103', 'Never Here', 'A', 'A', 'A', 0, 3, 0.0])
        # The formula-looking name is stored as text, never as a formula
        evil_cell = ws.cell(header_i + 3, 2)
        self.assertEqual(evil_cell.data_type, 's')
        import zipfile
        sheet_xml = zipfile.ZipFile(io.BytesIO(data)).read('xl/worksheets/sheet1.xml').decode()
        self.assertNotIn('<f>', sheet_xml)

    def test_invalid_range_rejected_without_db_access(self):
        self.login()
        future = self.TODAY + timedelta(days=1)
        for url in ['/teacher/export/matrix.csv', '/teacher/export/matrix.xlsx', '/teacher/report',
                    '/teacher/export/attendance']:
            for qs in [f'start={self.d3}&end={self.d1}', f'start={self.d1}&end={future}', 'start=bad&end=bad']:
                with self.subTest(url=url, qs=qs):
                    self.school.executed.clear()
                    resp = self.client.get(f'{url}?{qs}')
                    self.assertEqual(resp.status_code, 400)
                    self.assertEqual(self.school.executed, [])

    def test_error_message_is_escaped(self):
        self.login()
        resp = self.client.get('/teacher/export/matrix.csv?range=<script>')
        self.assertEqual(resp.status_code, 400)
        self.assertNotIn('<script>', resp.get_data(as_text=True))

    def test_exports_use_session_class(self):
        self.login('TY')
        rows = parse_csv(self.client.get(f'/teacher/export/matrix.csv?{self.range_qs()}&class_name=FY'))
        self.assertEqual([r[0] for r in rows[1:]], ['201'])

    def test_log_export_follows_range(self):
        self.login()
        resp = self.client.get(f'/teacher/export/attendance?start={self.d2}&end={self.d3}')
        rows = parse_csv(resp)
        self.assertEqual(len(rows) - 1, 3)
        self.assertIn(f'attendance_FY_{self.d2}_to_{self.d3}.csv', resp.headers['Content-Disposition'])

    def test_printable_report(self):
        self.login()
        start = self.TODAY - timedelta(days=40)
        resp = self.client.get(f'/teacher/report?start={start}&end={self.TODAY}')
        html = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Attendance Report: Class FY', html)
        self.assertIn('(part 1 of 2)', html)
        self.assertIn('(part 2 of 2)', html)
        self.assertIn('@media print', html)
        self.assertNotIn('Other', html)

    def test_new_routes_need_a_teacher_session(self):
        urls = ['/teacher/export/matrix.csv', '/teacher/export/matrix.xlsx', '/teacher/report']
        for who in ({}, {'admin_username': 'hod'}, {'student_rollno': '101'}):
            client = appmod.app.test_client()
            with client.session_transaction() as sess:
                sess.update(who)
            for url in urls:
                with self.subTest(who=who, url=url):
                    resp = client.get(url)
                    self.assertEqual(resp.status_code, 302)
                    self.assertTrue(resp.headers['Location'].endswith('/teacher'))
        self.assertEqual(self.school.executed, [])


# ---------------------------------------------------------------- responsive UI / front end
class ResponsiveUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(PROJECT_ROOT, 'templates', 'teacher_dashboard.html'), encoding='utf-8') as f:
            cls.html = f.read()

    def test_viewport_and_breakpoints(self):
        self.assertIn('name="viewport" content="width=device-width, initial-scale=1.0"', self.html)
        self.assertIn('@media (max-width: 1024px)', self.html)   # tablet: sidebar becomes a menu
        self.assertIn('@media (max-width: 640px)', self.html)    # phone
        self.assertIn('@media print', self.html)

    def test_matrix_scrolls_with_sticky_header_and_columns(self):
        wrap = re.search(r'\.table-wrap \{(.*?)\}', self.html, re.S).group(1)
        self.assertIn('overflow: auto', wrap)
        self.assertRegex(self.html, r'\.matrix thead th \{[^}]*position: sticky;[^}]*top: 0')
        self.assertRegex(self.html, r'\.matrix \.col-roll, \.matrix \.col-name \{[^}]*position: sticky')

    def test_no_inline_handlers_or_alerts(self):
        self.assertNotIn('onclick=', self.html)
        self.assertNotIn('alert(', self.html)

    @unittest.skipUnless(shutil.which('node'), 'node not installed')
    def test_dashboard_script_parses(self):
        result = subprocess.run(['node', '--check', os.path.join('static', 'js', 'teacher_dashboard.js')],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


# ---------------------------------------------------------------- real SQL (optional)
HOST = os.environ.get('FA_TEST_DB_HOST', '127.0.0.1')
PORT = os.environ.get('FA_TEST_DB_PORT')
USER = os.environ.get('FA_TEST_DB_USER', 'root')
PASSWORD = os.environ.get('FA_TEST_DB_PASSWORD', '')
DB_NAME = f'fa_matrix_{os.getpid()}_test'


@unittest.skipUnless(PORT, 'set FA_TEST_DB_PORT to run DB integration tests')
class MatrixDatabaseIntegrationTest(unittest.TestCase):
    """Uses the original schema (face_attendance.sql, no UNIQUE key), so duplicate rows
    can exist exactly as they did before migration 003."""

    @classmethod
    def server(cls, database=None):
        import mysql.connector
        return mysql.connector.connect(host=HOST, port=int(PORT), user=USER, password=PASSWORD, database=database)

    @classmethod
    def setUpClass(cls):
        from tests.test_db_integration import run_sql_file
        assert DB_NAME.endswith('_test')
        conn = cls.server()
        cur = conn.cursor()
        cur.execute(f'CREATE DATABASE `{DB_NAME}` CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci')
        cur.execute(f'USE `{DB_NAME}`')
        run_sql_file(cur, os.path.join(PROJECT_ROOT, 'face_attendance.sql'))
        cur.execute('DELETE FROM attendance')
        cur.execute('DELETE FROM students')
        today = datetime.now().date()
        cls.d1, cls.d2 = today - timedelta(days=1), today
        cur.executemany("INSERT INTO students (rollno, name, class_name, student_id) VALUES (%s, %s, %s, %s)",
                        [('11', 'Ravi', 'FY', 'F11'), ('2', 'Meena', 'FY', 'F2'), ('31', 'Tara', 'TY', 'T31')])
        cur.executemany("INSERT INTO attendance (rollno, name, class_name, date, time) VALUES (%s, %s, %s, %s, %s)",
                        [('11', 'Ravi', 'FY', cls.d1, '09:00:00'), ('11', 'Ravi', 'FY', cls.d1, '09:10:00'),
                         ('11', 'Ravi', 'FY', cls.d1, '11:00:00'), ('11', 'Ravi', 'FY', cls.d2, '09:00:00'),
                         ('2', 'Meena', 'FY', cls.d2, '09:05:00'), ('31', 'Tara', 'TY', cls.d1, '09:00:00'),
                         ('2', 'Meena', 'FY', today - timedelta(days=40), '09:00:00')])
        conn.commit()
        cur.close()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        conn = cls.server()
        cur = conn.cursor()
        cur.execute(f'DROP DATABASE IF EXISTS `{DB_NAME}`')   # throwaway DB created above
        cur.close()
        conn.close()

    def setUp(self):
        appmod.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        patch = mock.patch.object(appmod, 'get_connection', lambda: self.server(DB_NAME))
        patch.start()
        self.addCleanup(patch.stop)
        self.client = appmod.app.test_client()
        with self.client.session_transaction() as sess:
            sess['teacher_username'] = 'fyt'
            sess['teacher_class'] = 'FY'

    def test_real_queries_count_duplicates_once(self):
        rows = parse_csv(self.client.get(f'/teacher/export/matrix.csv?start={self.d1}&end={self.d2}'))
        self.assertEqual(rows[1], ['2', 'Meena', 'A', 'P', '1', '1', '50.0'])   # numeric roll order
        self.assertEqual(rows[2], ['11', 'Ravi', 'P', 'P', '2', '0', '100.0'])  # 3 rows on d1 -> one P
        self.assertEqual(len(rows), 3)                                            # TY student excluded

    def test_real_dashboard_cards(self):
        html = self.client.get(f'/teacher_dashboard?start={self.d1}&end={self.d2}').get_data(as_text=True)
        stat = lambda name: re.search(rf'data-stat="{name}">([^<]*)<', html).group(1)
        self.assertEqual((stat('total'), stat('present-today'), stat('absent-today'), stat('today-pct')),
                         ('2', '2', '0', '100.00%'))
        self.assertEqual(stat('period-avg'), '75.00%')

    def test_real_xlsx(self):
        resp = self.client.get(f'/teacher/export/matrix.xlsx?start={self.d1}&end={self.d2}')
        ws = load_workbook(io.BytesIO(resp.get_data())).active
        last = [c.value for c in list(ws.iter_rows())[-1]]
        self.assertEqual(last, ['11', 'Ravi', 'P', 'P', 2, 0, 100.0])


if __name__ == '__main__':
    unittest.main()
