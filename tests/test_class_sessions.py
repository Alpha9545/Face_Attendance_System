"""Class sessions (start / attend / end), error pages, validation and notifications.

Route and logic tests run against fakes. The workflow, concurrency and migration tests run
against a real MariaDB/MySQL server when FA_TEST_DB_PORT is set: they create a throwaway
database (fa_sessions_<pid>_test), apply migrations 003 and 004 with their own scripts,
and drop it afterwards. No other database is touched.

Run from the project root:  python -m unittest discover tests
"""
import os
import re
import shutil
import subprocess
import sys
import threading
import unittest
from datetime import datetime, timedelta
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)

import mysql.connector  # noqa: E402
from werkzeug.exceptions import Conflict, Forbidden, RequestTimeout, Unauthorized  # noqa: E402

import app as appmod  # noqa: E402
import class_sessions  # noqa: E402
from validation import clean_registration_fields  # noqa: E402

NOW = datetime.now().replace(microsecond=0)


def session_row(**changes):
    row = {'id': 5, 'session_uid': 'a' * 32, 'class_name': 'FY', 'teacher_id': 1, 'teacher_name': 'fyt',
           'status': 'ACTIVE', 'started_at': NOW - timedelta(minutes=30), 'ended_at': None, 'ended_by': None}
    row.update(changes)
    return row


class Conn:
    """Fake connection: answers the teacher lookup and records everything."""

    def __init__(self, teacher=None, one=None, rows=None):
        self.teacher = teacher
        self.one, self.rows = one or {}, rows or {}
        self.executed = []
        self.commits = self.rollbacks = 0

    def __call__(self):
        return self

    def cursor(self, **kw):
        conn = self

        class Cur:
            rowcount = 1
            lastrowid = 9

            def execute(self, q, p=()):
                self.q = ' '.join(q.split())
                conn.executed.append((self.q, p))

            def fetchone(self):
                if 'FROM teachers WHERE username' in self.q:
                    return conn.teacher
                return next((v for k, v in conn.one.items() if k in self.q), None)

            def fetchall(self):
                return next((v for k, v in conn.rows.items() if k in self.q), [])

            def close(self):
                pass
        return Cur()

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass


FY_TEACHER = {'id': 1, 'username': 'fyt', 'class_name': 'FY'}


class Base(unittest.TestCase):
    def setUp(self):
        appmod.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        appmod.limiter.enabled = False
        self.client = appmod.app.test_client()

    def as_teacher(self, username='fyt', klass='FY', teacher_id=1):
        with self.client.session_transaction() as sess:
            sess.update(teacher_username=username, teacher_class=klass, teacher_id=teacher_id)

    def as_admin(self):
        with self.client.session_transaction() as sess:
            sess['admin_username'] = 'hod'

    def patch(self, target, name, **kw):
        p = mock.patch.object(target, name, **kw)
        m = p.start()
        self.addCleanup(p.stop)
        return m


# ---------------------------------------------------------------- start / end routes
class StartEndRouteTests(Base):
    def test_teacher_can_start_a_class(self):
        self.as_teacher()
        self.patch(appmod, 'get_connection', new=Conn(teacher=FY_TEACHER))
        start = self.patch(appmod.class_sessions, 'start_session', return_value=(session_row(), None))
        resp = self.client.post('/teacher/class/start', data={'class_name': 'FY'})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers['Location'].endswith('/teacher_dashboard#session'))
        args = start.call_args[0]
        self.assertEqual((args[1], args[2]), (1, 'FY'))          # teacher id and class from the database
        with self.client.session_transaction() as sess:
            self.assertIn(('success', 'Class started successfully. Students of class FY can now mark attendance.'),
                          sess['_flashes'])

    def test_duplicate_start_is_a_warning_not_a_second_session(self):
        self.as_teacher()
        self.patch(appmod, 'get_connection', new=Conn(teacher=FY_TEACHER))
        self.patch(appmod.class_sessions, 'start_session',
                   return_value=(session_row(teacher_name='other'), 'already_active'))
        self.client.post('/teacher/class/start', data={'class_name': 'FY'})
        with self.client.session_transaction() as sess:
            kind, text = sess['_flashes'][0]
        self.assertEqual(kind, 'warning')
        self.assertIn('already active for class FY (started by other', text)

    def test_cannot_start_another_class(self):
        self.as_teacher()
        self.patch(appmod, 'get_connection', new=Conn(teacher=FY_TEACHER))
        start = self.patch(appmod.class_sessions, 'start_session')
        for forged in ['TY', '', 'FY OR 1=1', 'x' * 500]:
            with self.subTest(forged=forged):
                resp = self.client.post('/teacher/class/start', data={'class_name': forged})
                self.assertEqual(resp.status_code, 403)
                self.assertIn('Unauthorized Class Access', resp.get_data(as_text=True))
        start.assert_not_called()

    def test_reassigned_teacher_with_stale_session_cannot_start(self):
        self.as_teacher(klass='FY')
        self.patch(appmod, 'get_connection', new=Conn(teacher=dict(FY_TEACHER, class_name='SY')))
        start = self.patch(appmod.class_sessions, 'start_session')
        self.assertEqual(self.client.post('/teacher/class/start', data={'class_name': 'FY'}).status_code, 403)
        start.assert_not_called()

    def test_deleted_teacher_is_logged_out(self):
        self.as_teacher()
        self.patch(appmod, 'get_connection', new=Conn(teacher=None))
        resp = self.client.post('/teacher/class/start', data={'class_name': 'FY'})
        self.assertTrue(resp.headers['Location'].endswith('/teacher'))
        with self.client.session_transaction() as sess:
            self.assertNotIn('teacher_username', sess)

    def test_teacher_can_end_own_session(self):
        self.as_teacher()
        self.patch(appmod, 'get_connection', new=Conn(teacher=FY_TEACHER))
        end = self.patch(appmod.class_sessions, 'end_session',
                         return_value=(session_row(status='ENDED', ended_at=NOW), None))
        resp = self.client.post('/teacher/class/5/end')
        self.assertTrue(resp.headers['Location'].endswith('/teacher/sessions/5'))
        self.assertEqual(end.call_args.kwargs['teacher_id'], 1)
        self.assertEqual(end.call_args[0][3], 'teacher:fyt')

    def test_cannot_end_another_teachers_session(self):
        self.as_teacher()
        self.patch(appmod, 'get_connection', new=Conn(teacher=FY_TEACHER))
        self.patch(appmod.class_sessions, 'end_session', return_value=(session_row(teacher_id=2), 'not_owner'))
        resp = self.client.post('/teacher/class/5/end')
        self.assertEqual(resp.status_code, 403)
        self.assertIn('started by another teacher', resp.get_data(as_text=True))

    def test_end_twice_and_missing_session(self):
        self.as_teacher()
        self.patch(appmod, 'get_connection', new=Conn(teacher=FY_TEACHER))
        end = self.patch(appmod.class_sessions, 'end_session', return_value=(session_row(status='ENDED'), 'already_ended'))
        self.assertEqual(self.client.post('/teacher/class/5/end').status_code, 302)
        with self.client.session_transaction() as sess:
            self.assertEqual(sess['_flashes'][0], ('info', 'This class session has already ended.'))
        end.return_value = (None, 'not_found')
        self.assertEqual(self.client.post('/teacher/class/999/end').status_code, 404)

    def test_admin_can_end_any_session(self):
        self.as_admin()
        self.patch(appmod, 'get_connection', new=Conn())
        end = self.patch(appmod.class_sessions, 'end_session',
                         return_value=(session_row(status='ENDED', ended_at=NOW), None))
        resp = self.client.post('/admin/sessions/5/end')
        self.assertTrue(resp.headers['Location'].endswith('/admin/dashboard#sessions'))
        self.assertIsNone(end.call_args.kwargs['teacher_id'])     # administrators are not limited to own sessions
        self.assertEqual(end.call_args[0][3], 'admin:hod')

    def test_only_authorised_roles_can_start_or_end(self):
        end = self.patch(appmod.class_sessions, 'end_session')
        start = self.patch(appmod.class_sessions, 'start_session')
        for who in ({}, {'admin_username': 'hod'}, {'student': '1'}):
            client = appmod.app.test_client()
            with client.session_transaction() as sess:
                sess.update(who)
            for url in ['/teacher/class/start', '/teacher/class/5/end']:
                with self.subTest(who=who, url=url):
                    self.assertTrue(client.post(url, data={'class_name': 'FY'}).headers['Location'].endswith('/teacher'))
        anon = appmod.app.test_client()
        self.assertTrue(anon.post('/admin/sessions/5/end').headers['Location'].endswith('/admin'))
        self.as_teacher()   # a teacher session is not an admin session
        self.assertTrue(self.client.post('/admin/sessions/5/end').headers['Location'].endswith('/admin'))
        start.assert_not_called()
        end.assert_not_called()

    def test_start_and_end_need_post_and_csrf(self):
        self.as_teacher()
        self.assertEqual(self.client.get('/teacher/class/start').status_code, 405)
        self.assertEqual(self.client.get('/teacher/class/5/end').status_code, 405)
        self.assertEqual(self.client.post('/teacher/class/abc/end').status_code, 404)   # ids must be integers
        appmod.app.config['WTF_CSRF_ENABLED'] = True
        self.addCleanup(appmod.app.config.__setitem__, 'WTF_CSRF_ENABLED', False)
        start = self.patch(appmod.class_sessions, 'start_session')
        resp = self.client.post('/teacher/class/start', data={'class_name': 'FY'})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('Form Expired', resp.get_data(as_text=True))
        start.assert_not_called()


class SummaryAndDashboardTests(Base):
    SUMMARY = {'total': 3, 'present': 2, 'absent': 1, 'percentage': 66.67, 'duration_seconds': 3900,
               'present_students': [{'rollno': '1', 'name': 'A', 'time': timedelta(hours=9)},
                                    {'rollno': '2', 'name': 'B', 'time': timedelta(hours=9, minutes=5)}],
               'absent_students': [{'rollno': '3', 'name': 'C'}]}

    def test_summary_shows_statistics(self):
        self.as_teacher()
        ended = session_row(status='ENDED', ended_at=NOW, ended_by='teacher:fyt')
        self.patch(appmod, 'get_connection', new=Conn())
        self.patch(appmod.class_sessions, 'get_session', return_value=ended)
        self.patch(appmod.class_sessions, 'session_summary', return_value=self.SUMMARY)
        html = self.client.get('/teacher/sessions/5').get_data(as_text=True)
        for text in ['Session Summary: Class FY', 'data-stat="total">3<', 'data-stat="present">2<',
                     'data-stat="absent">1<', 'data-stat="percentage">66.67%<', '1 h 05 min', 'Attendance is locked']:
            self.assertIn(text, html)
        self.assertNotIn('action="/teacher/class/5/end"', html)   # ended: nothing to end

    def test_summary_of_other_class_or_missing(self):
        self.as_teacher()
        self.patch(appmod, 'get_connection', new=Conn())
        get = self.patch(appmod.class_sessions, 'get_session', return_value=session_row(class_name='TY'))
        resp = self.client.get('/teacher/sessions/5')
        self.assertEqual(resp.status_code, 403)
        self.assertIn('Unauthorized Class Access', resp.get_data(as_text=True))
        get.return_value = None
        self.assertEqual(self.client.get('/teacher/sessions/6').status_code, 404)

    def dashboard(self, active=None, raise_unavailable=False, teacher_id=1):
        self.as_teacher(teacher_id=teacher_id)
        self.patch(appmod, 'get_connection', new=Conn())
        if raise_unavailable:
            self.patch(appmod.class_sessions, 'active_session', side_effect=class_sessions.SessionsUnavailable('x'))
        else:
            self.patch(appmod.class_sessions, 'active_session', return_value=active)
        self.patch(appmod.class_sessions, 'session_summary', return_value=self.SUMMARY)
        self.patch(appmod.class_sessions, 'recent_sessions', return_value=[])
        return self.client.get('/teacher_dashboard').get_data(as_text=True)

    def test_dashboard_start_button_when_idle(self):
        html = self.dashboard()
        self.assertIn('Start Class</button>', html)
        self.assertIn('action="/teacher/class/start"', html)
        self.assertIn('name="class_name" value="FY"', html)
        self.assertNotIn('/end" data-confirm-end', html)

    def test_dashboard_active_panel_for_owner(self):
        html = self.dashboard(active=session_row())
        for text in ['Class in Session', '>ACTIVE<', 'Start date', 'Start time', 'Duration', '1 h 05 min',
                     '2 of 3', 'action="/teacher/class/5/end"', 'data-confirm-end', 'End This Class?',
                     'Yes, End Class', 'Cancel']:
            self.assertIn(text, html)
        self.assertNotIn('Start Class</button>', html)

    def test_dashboard_other_teachers_session_has_no_end_button(self):
        html = self.dashboard(active=session_row(teacher_id=2, teacher_name='syt2'))
        self.assertIn('Started by syt2. Only that teacher or an administrator can end it.', html)
        self.assertNotIn('action="/teacher/class/5/end"', html)

    def test_dashboard_before_migration_004(self):
        html = self.dashboard(raise_unavailable=True)
        self.assertIn('needs migration 004', html)
        self.assertNotIn('Start Class</button>', html)
        self.assertIn('Attendance Matrix', html)                 # the rest of the dashboard still works


# ---------------------------------------------------------------- student attendance control
class AttendanceControlTests(Base):
    def setUp(self):
        super().setUp()
        self.patch(appmod.face_engine, 'load_model', return_value=object())

    def get_class(self, state, session=None):
        db = Conn()
        self.patch(appmod, 'get_connection', new=db)
        self.patch(appmod.class_sessions, 'attendance_state', return_value=(state, session))
        return self.client.get('/make_attendance?class_name=FY'), db

    def test_class_not_started_never_shows_camera(self):
        resp, _ = self.get_class('not_started')
        html = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 409)
        self.assertIn('Class Not Started', html)
        self.assertIn('Your teacher has not started the class yet. Please wait until the teacher starts the session '
                      'before marking attendance.', html)
        self.assertNotIn('id="camera"', html)
        self.assertNotIn('face_capture.js', html)

    def test_class_ended_never_shows_camera(self):
        resp, _ = self.get_class('ended', session_row(status='ENDED', ended_at=NOW))
        html = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 409)
        self.assertIn('Class Session Ended', html)
        self.assertIn('This class session has been closed by your teacher. Attendance marking is no longer available.', html)
        self.assertNotIn('face_capture.js', html)

    def test_ended_page_says_when_and_who(self):
        resp, _ = self.get_class('ended', session_row(status='ENDED', ended_at=NOW, ended_by='teacher:fyt'))
        html = resp.get_data(as_text=True)
        self.assertIn('<span>Ended by</span><strong>fyt</strong>', html)
        self.assertIn(f"<span>Session ended</span><strong>{NOW:%d-%m-%Y %H:%M}</strong>", html)
        self.patch(appmod.class_sessions, 'attendance_state',
                   return_value=('ended', session_row(status='ENDED', ended_at=NOW, ended_by='admin:hod')))
        html = self.client.get('/make_attendance?class_name=FY').get_data(as_text=True)
        self.assertIn('<span>Ended by</span><strong>Administrator</strong>', html)
        self.assertNotIn('hod', html)                            # admin usernames are not shown to students

    def test_active_class_shows_camera_with_session(self):
        resp, _ = self.get_class('active', session_row())
        html = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('id="camera"', html)
        self.assertIn('name="session_id" value="5"', html)
        self.assertIn('name="class_name" value="FY"', html)
        self.assertIn('Camera Not Available', html)              # shown by the page script if the camera fails

    def test_invalid_class_choice(self):
        self.patch(appmod, 'get_connection', side_effect=AssertionError('no DB for an invalid class'))
        for bad in ['XY', '', "FY' OR '1'='1", '../TY']:
            with self.subTest(bad=bad):
                self.assertEqual(self.client.get('/make_attendance', query_string={'class_name': bad}).status_code, 400)

    def test_database_or_migration_problems_are_friendly(self):
        self.patch(appmod, 'get_connection', new=Conn())
        state = self.patch(appmod.class_sessions, 'attendance_state', side_effect=class_sessions.SessionsUnavailable('x'))
        resp = self.client.get('/make_attendance?class_name=FY')
        self.assertEqual(resp.status_code, 503)
        self.assertIn('Class Sessions Not Set Up', resp.get_data(as_text=True))
        state.side_effect = mysql.connector.InterfaceError('cannot connect to 10.0.0.1 password=hunter2')
        appmod.app.config['TESTING'] = False
        self.addCleanup(appmod.app.config.__setitem__, 'TESTING', True)
        resp = self.client.get('/make_attendance?class_name=FY')
        body = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 503)
        self.assertIn('Database Connection Failed', body)
        self.assertNotIn('hunter2', body)
        self.assertNotIn('10.0.0.1', body)

    def post(self, session, data=None, rollno='101', student=None, outcome='marked'):
        student = student or {'rollno': rollno, 'name': 'Asha', 'class_name': 'FY'}
        db = Conn(one={'FROM students': student})
        self.patch(appmod, 'get_connection', new=db)
        self.patch(appmod.class_sessions, 'get_session', return_value=session)
        self.patch(appmod, 'decode_frames', return_value=['frame'])
        self.patch(appmod, 'identify_from_frames', return_value=(rollno, None))
        record = self.patch(appmod, 'record_attendance', return_value=outcome)
        resp = self.client.post('/make_attendance', data=data or {'class_name': 'FY', 'session_id': '5'})
        return resp, record

    def test_marks_during_active_session(self):
        resp, record = self.post(session_row())
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Asha', resp.get_data(as_text=True))
        args = record.call_args[0]
        self.assertEqual((args[1]['rollno'], args[2]), ('101', 5))   # recorded against session 5

    def test_post_after_session_ended(self):
        resp, record = self.post(session_row(status='ENDED', ended_at=NOW))
        self.assertEqual(resp.status_code, 409)
        self.assertIn('Class Session Ended', resp.get_data(as_text=True))
        record.assert_not_called()

    def test_session_ended_while_recognising(self):
        resp, _ = self.post(session_row(), outcome='session_ended')
        self.assertEqual(resp.status_code, 409)
        self.assertIn('Class Session Ended', resp.get_data(as_text=True))

    def test_student_of_another_class_is_refused(self):
        resp, record = self.post(session_row(), student={'rollno': '201', 'name': 'Ty', 'class_name': 'TY'}, rollno='201')
        self.assertEqual(resp.status_code, 403)
        self.assertIn('This session is for class FY', resp.get_data(as_text=True))
        record.assert_not_called()

    def test_session_of_another_class_is_refused(self):
        resp, record = self.post(session_row(class_name='TY'))
        self.assertEqual(resp.status_code, 403)
        record.assert_not_called()

    def test_already_marked_in_this_session(self):
        resp, _ = self.post(session_row(), outcome='already')
        self.assertIn('Asha', resp.get_data(as_text=True))
        self.assertIn('already', resp.get_data(as_text=True).lower())

    def test_unknown_or_malformed_session(self):
        resp, record = self.post(None)
        self.assertEqual(resp.status_code, 404)
        self.assertIn('Session Not Found', resp.get_data(as_text=True))
        for data in [{}, {'class_name': 'FY'}, {'class_name': 'FY', 'session_id': 'abc'},
                     {'class_name': 'FY', 'session_id': '1' * 11}, {'class_name': 'XX', 'session_id': '5'},
                     {'class_name': 'FY', 'session_id': '-5'}]:
            with self.subTest(data=data):
                self.patch(appmod, 'get_connection', side_effect=AssertionError('no DB for malformed input'))
                self.assertEqual(self.client.post('/make_attendance', data=data).status_code, 400)
        record.assert_not_called()

    def test_student_record_without_valid_class(self):
        resp, record = self.post(session_row(), student={'rollno': '101', 'name': 'Asha', 'class_name': None})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('Invalid Student Information', resp.get_data(as_text=True))
        record.assert_not_called()


# ---------------------------------------------------------------- class_sessions logic (fakes)
class SessionLogicTests(unittest.TestCase):
    def test_start_when_already_active_inserts_nothing(self):
        conn = Conn(one={"status = 'ACTIVE'": session_row()})
        session, problem = class_sessions.start_session(conn, 1, 'FY', NOW)
        self.assertEqual(problem, 'already_active')
        self.assertFalse(any(q.startswith('INSERT') for q, _ in conn.executed))

    def test_start_inserts_active_session_with_app_clock(self):
        conn = Conn(one={'WHERE cs.id = %s': session_row(id=9)})
        session, problem = class_sessions.start_session(conn, 1, 'FY', NOW)
        self.assertIsNone(problem)
        insert = next(p for q, p in conn.executed if q.startswith('INSERT INTO class_sessions'))
        self.assertEqual(len(insert[0]), 32)                     # uuid4 hex session id
        self.assertEqual(insert[1:], ('FY', 1, NOW, NOW, NOW))
        self.assertEqual(conn.commits, 1)

    def test_start_race_lost_to_unique_index(self):
        conn = Conn()
        real_cursor = conn.cursor

        def cursor(**kw):
            cur = real_cursor(**kw)
            real_execute = cur.execute

            def execute(q, p=()):
                real_execute(q, p)
                if q.lstrip().startswith('INSERT'):
                    conn.one = {"status = 'ACTIVE'": session_row(teacher_id=2)}
                    raise mysql.connector.IntegrityError(msg='dup', errno=1062)
            cur.execute = execute
            return cur
        conn.cursor = cursor
        session, problem = class_sessions.start_session(conn, 1, 'FY', NOW)
        self.assertEqual((problem, session['teacher_id']), ('already_active', 2))

    def test_end_rules(self):
        locked = 'FOR UPDATE'
        cases = [(None, 1, 'not_found'),
                 (session_row(teacher_id=2), 1, 'not_owner'),
                 (session_row(status='ENDED'), 1, 'already_ended'),
                 (session_row(teacher_id=2), None, None),        # administrator
                 (session_row(), 1, None)]
        for row, teacher_id, expected in cases:
            with self.subTest(expected=expected, teacher_id=teacher_id):
                conn = Conn(one={locked: row, 'WHERE cs.id = %s': row})
                _, problem = class_sessions.end_session(conn, 5, NOW, 'teacher:fyt', teacher_id=teacher_id)
                self.assertEqual(problem, expected)
                updates = [p for q, p in conn.executed if q.startswith('UPDATE class_sessions')]
                self.assertEqual(len(updates), 1 if expected is None else 0)
                if expected is None:
                    self.assertIn("WHERE id = %s AND status = 'ACTIVE'",
                                  next(q for q, _ in conn.executed if q.startswith('UPDATE')))

    def test_end_time_never_before_start(self):
        future_start = NOW + timedelta(minutes=5)   # e.g. the server clock was moved back
        conn = Conn(one={'FOR UPDATE': session_row(started_at=future_start)})
        class_sessions.end_session(conn, 5, NOW, 'admin:hod')
        update = next(p for q, p in conn.executed if q.startswith('UPDATE'))
        self.assertEqual(update[0], future_start)

    def test_missing_tables_raise_sessions_unavailable(self):
        class Broken(Conn):
            def cursor(self, **kw):
                cur = super().cursor(**kw)

                def execute(q, p=()):
                    raise mysql.connector.ProgrammingError(msg="Table 'x.class_sessions' doesn't exist", errno=1146)
                cur.execute = execute
                return cur
        with self.assertRaises(class_sessions.SessionsUnavailable):
            class_sessions.active_session(Broken().cursor(), 'FY')
        self.assertEqual(class_sessions.session_dates(Broken().cursor(), 'FY', NOW.date(), NOW.date()), set())

    def test_summary_counts(self):
        cur = Conn(rows={'FROM students': [{'rollno': '1', 'name': 'A'}, {'rollno': '2', 'name': 'B'},
                                            {'rollno': '3', 'name': 'C'}],
                         'FROM attendance': [{'rollno': '2', 'time': timedelta(hours=9)}]}).cursor()
        s = class_sessions.session_summary(cur, session_row(ended_at=NOW, started_at=NOW - timedelta(hours=1)), NOW)
        self.assertEqual((s['total'], s['present'], s['absent'], s['percentage'], s['duration_seconds']),
                         (3, 1, 2, 33.33, 3600))
        self.assertEqual([x['rollno'] for x in s['absent_students']], ['1', '3'])

    def test_session_day_counts_as_class_day_even_if_nobody_came(self):
        from attendance_report import build_matrix, ABSENT
        day = NOW.date()
        m = build_matrix([{'rollno': '1', 'name': 'A'}], [], day, day, extra_class_days={day})
        self.assertEqual(m['rows'][0]['statuses'], [ABSENT])
        self.assertEqual(m['rows'][0]['percentage'], 0.0)


# ---------------------------------------------------------------- error pages
class ErrorPageTests(Base):
    def assert_page(self, resp, status, title):
        body = resp.get_data(as_text=True) if hasattr(resp, 'get_data') else resp[0]
        code = resp.status_code if hasattr(resp, 'status_code') else resp[1]
        self.assertEqual(code, status)
        self.assertIn(f'<h1 id="errorTitle">{title}</h1>', body)
        self.assertIn(f'Error {status}', body)
        self.assertIn('Return Home', body)
        for leak in ('Traceback', 'File "', 'mysql.connector', 'SECRET_KEY', 'D:\\', '/usr/'):
            self.assertNotIn(leak, body)

    def test_routed_errors(self):
        self.assert_page(self.client.get('/no/such/page'), 404, 'Page Not Found')
        resp = self.client.get('/teacher/class/start')
        self.assert_page(resp, 405, 'Method Not Allowed')
        self.assertIn('POST', resp.headers['Allow'])
        self.assert_page(self.client.post('/register', data=b'x' * (17 * 1024 * 1024),
                                          content_type='application/octet-stream'), 413, 'File Too Large')

    def test_raised_http_errors(self):
        for exc, status, title in [(Unauthorized(), 401, 'Sign-in Required'), (Forbidden(), 403, 'Access Forbidden'),
                                   (RequestTimeout(), 408, 'Request Timeout'), (Conflict(), 409, 'Conflict')]:
            with self.subTest(status=status), appmod.app.test_request_context('/'):
                resp = appmod.handle_http_error(exc)
                self.assert_page(resp, status, title)

    def test_rate_limit_page(self):
        with appmod.app.test_request_context('/'):
            body, status = appmod.handle_rate_limit(None)
        self.assertEqual(status, 429)
        self.assertIn('Too many login attempts', body)
        self.assertIn('Too Many Requests', body)

    def test_unexpected_error_is_500_without_details(self):
        appmod.app.config.update(TESTING=False, PROPAGATE_EXCEPTIONS=False)
        self.addCleanup(appmod.app.config.update, TESTING=True, PROPAGATE_EXCEPTIONS=None)
        self.as_teacher()
        self.patch(appmod, 'get_connection', new=Conn())
        self.patch(appmod, 'class_students', side_effect=RuntimeError('secret path C:/srv/app.py line 42'))
        with self.assertLogs(level='ERROR'):
            resp = self.client.get('/teacher_dashboard')
        self.assert_page(resp, 500, 'Internal Server Error')
        self.assertNotIn('secret path', resp.get_data(as_text=True))
        self.assertIn('Back to Dashboard', resp.get_data(as_text=True))

    def test_database_failure_is_503(self):
        appmod.app.config['TESTING'] = False
        self.addCleanup(appmod.app.config.__setitem__, 'TESTING', True)
        self.as_teacher()
        self.patch(appmod, 'get_connection', side_effect=mysql.connector.InterfaceError('boom'))
        self.assert_page(self.client.get('/teacher_dashboard'), 503, 'Database Connection Failed')

    def test_invalid_date_range_page(self):
        self.as_teacher()
        self.patch(appmod, 'get_connection', side_effect=AssertionError('no DB'))
        resp = self.client.get('/teacher/export/matrix.csv?start=2026-12-10&end=2026-12-01')
        self.assert_page(resp, 400, 'Invalid Date Range')
        self.assertIn('The start date cannot be after the end date.', resp.get_data(as_text=True))

    def test_every_status_and_app_state_renders(self):
        with appmod.app.test_request_context('/'):
            for code, (title, *_rest) in appmod.HTTP_ERRORS.items():
                with self.subTest(code=code):
                    self.assert_page(appmod.error_page(code), code, title)
            for key, (code, title, *_rest) in appmod.APP_ERRORS.items():
                with self.subTest(key=key):
                    self.assert_page(appmod.error_page(key), code, title)

    def test_error_page_is_responsive_and_escapes_input(self):
        with open(os.path.join(PROJECT_ROOT, 'templates', 'error.html'), encoding='utf-8') as f:
            html = f.read()
        self.assertIn('width=device-width', html)
        self.assertIn('@media (max-width: 520px)', html)
        with appmod.app.test_request_context('/'):
            body, _ = appmod.error_page('invalid_date_range', message='<script>alert(1)</script>')
        self.assertNotIn('<script>alert(1)</script>', body)


# ---------------------------------------------------------------- validation
class ValidationTests(Base):
    VALID = {'rollno': '4501', 'student_id': 'ST4501', 'name': 'Asha Rao', 'class_name': 'FY',
             'password': 'correct horse 9', 'confirm_password': 'correct horse 9'}

    def form(self, **changes):
        return dict(self.VALID, **changes)

    def test_field_errors(self):
        cases = [({'name': '   '}, 'name'), ({'rollno': ''}, 'rollno'), ({'rollno': '0123'}, 'rollno'),
                 ({'rollno': '1234567890'}, 'rollno'), ({'rollno': '../../etc'}, 'rollno'),
                 ({'student_id': 'ab'}, 'student_id'), ({'class_name': 'PG'}, 'class_name'),
                 ({'name': 'A' * 300}, 'name'),
                 ({'password': ' ' * 10, 'confirm_password': ' ' * 10}, 'password'),
                 ({'password': '4501', 'confirm_password': '4501'}, 'password'),
                 ({'password': 'ST4501xx', 'confirm_password': 'ST4501xx'}, None),
                 ({'password': '  st4501  ', 'confirm_password': '  st4501  '}, 'password'),
                 ({'confirm_password': 'different'}, 'confirm_password')]
        for changes, field in cases:
            with self.subTest(changes=changes):
                _, errors = clean_registration_fields(self.form(**changes))
                self.assertEqual(list(errors), [field] if field else [])

    def test_registration_errors_keep_values_but_never_passwords(self):
        self.patch(appmod, 'get_connection', side_effect=AssertionError('DB must not be queried'))
        resp = self.client.post('/register', data=self.form(rollno='12a', password='secret-pass-1',
                                                             confirm_password='other-pass-1'))
        self.assertEqual(resp.status_code, 302)
        html = self.client.get('/register').get_data(as_text=True)
        self.assertIn('value="12a"', html)
        self.assertIn('value="ST4501"', html)
        self.assertIn('value="Asha Rao"', html)
        self.assertIn('<option value="FY" selected>', html)
        self.assertIn('id="rollno-error">Roll number must contain digits only', html)
        self.assertIn('id="confirm_password-error">Passwords do not match!', html)
        self.assertIn('aria-invalid="true"', html)
        self.assertNotIn('secret-pass-1', html)
        self.assertIn('Please correct the highlighted fields', html)       # toast
        again = self.client.get('/register').get_data(as_text=True)           # shown once
        self.assertNotIn('value="12a"', again)

    def test_failed_login_keeps_username_only(self):
        self.patch(appmod, 'get_connection', new=Conn(rows={'FROM teachers': []}))
        for url, field, error in [('/teacher', 'username', 'Invalid credentials'),
                                  ('/admin', 'username', 'Invalid credentials'),
                                  ('/student', 'rollno', 'Invalid Roll No or Password')]:
            with self.subTest(url=url):
                value = '4501' if field == 'rollno' else 'someone'
                resp = self.client.post(url, data={field: value, 'password': 'pw-not-echoed'})
                html = resp.get_data(as_text=True)
                self.assertIn(error, html)
                self.assertIn(f'value="{value}"', html)
                self.assertNotIn('pw-not-echoed', html)
                self.assertIn('role="alert"', html)
                self.assertEqual(resp.status_code, 401)          # the same for every role
        resp = self.client.post('/teacher', data={'username': '"><script>x</script>', 'password': 'p'})
        self.assertNotIn('<script>x</script>', resp.get_data(as_text=True))

    def test_uploaded_frames_are_validated_before_use(self):
        self.patch(appmod.face_engine, 'load_model', return_value=object())
        self.patch(appmod, 'get_connection', new=Conn())
        self.patch(appmod.class_sessions, 'get_session', return_value=session_row())
        import io
        for files, problem in [([], 'allow camera access'),
                               ([(io.BytesIO(b'GIF89a not a jpeg'), '../../evil.php')], 'could not be read'),
                               ([(io.BytesIO(b'\x00' * 10), 'x.jpg')] * 31, 'Too many images')]:
            with self.subTest(problem=problem):
                resp = self.client.post('/make_attendance', content_type='multipart/form-data',
                                        data={'class_name': 'FY', 'session_id': '5', 'frames': files})
                self.assertEqual(resp.status_code, 400)
                self.assertIn(problem, resp.get_data(as_text=True))


# ---------------------------------------------------------------- notifications
class NotificationTests(Base):
    def test_toasts_have_kind_role_and_dismiss(self):
        with appmod.app.test_request_context('/'):
            from flask import flash, render_template
            flash('Class started successfully.', 'success')
            flash('Something failed.', 'danger')
            flash('Heads up.', 'warning')
            html = render_template('_notifications.html')
        self.assertIn('class="toast toast-success" role="status" data-autohide="1"', html)
        self.assertIn('class="toast toast-error" role="alert" data-autohide="0"', html)
        self.assertIn('class="toast toast-warning" role="alert" data-autohide="0"', html)
        self.assertEqual(html.count('aria-label="Dismiss notification"'), 3)

    @unittest.skipUnless(shutil.which('node'), 'node not installed')
    def test_scripts_parse(self):
        for script in ['notifications.js', 'teacher_dashboard.js']:
            with self.subTest(script=script):
                result = subprocess.run(['node', '--check', os.path.join('static', 'js', script)],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)


# ---------------------------------------------------------------- real database (optional)
HOST = os.environ.get('FA_TEST_DB_HOST', '127.0.0.1')
PORT = os.environ.get('FA_TEST_DB_PORT')
USER = os.environ.get('FA_TEST_DB_USER', 'root')
PASSWORD = os.environ.get('FA_TEST_DB_PASSWORD', '')
DB_NAME = f'fa_sessions_{os.getpid()}_test'


def server(database=None, **kw):
    return mysql.connector.connect(host=HOST, port=int(PORT), user=USER, password=PASSWORD, database=database, **kw)


def migrate(number, *args):
    script = {'003': 'migrations/003_data_integrity.py', '004': 'migrations/004_class_sessions.py'}[number]
    return subprocess.run([sys.executable, script, '--host', HOST, '--port', PORT, '--user', USER,
                           '--database', DB_NAME, *args],
                          capture_output=True, text=True, cwd=PROJECT_ROOT,
                          env=dict(os.environ, DB_MIGRATION_PASSWORD=PASSWORD))


@unittest.skipUnless(PORT, 'set FA_TEST_DB_PORT to run DB integration tests')
class ClassSessionDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from tests.test_db_integration import run_sql_file
        from passwords import hash_password
        assert DB_NAME.endswith('_test')
        conn = server()
        cur = conn.cursor()
        cur.execute(f'CREATE DATABASE `{DB_NAME}` CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci')
        cur.execute(f'USE `{DB_NAME}`')
        run_sql_file(cur, os.path.join(PROJECT_ROOT, 'face_attendance.sql'))
        run_sql_file(cur, os.path.join(PROJECT_ROOT, 'migrations', '001_widen_password_columns.sql'))
        cur.execute('DELETE FROM attendance')
        cur.execute('DELETE FROM students')
        cur.execute('DELETE FROM teachers')
        cur.executemany("INSERT INTO teachers (id, username, password, class_name) VALUES (%s, %s, %s, %s)",
                        [(1, 'fy_a', hash_password('Teach-A-123'), 'FY'), (2, 'fy_b', hash_password('Teach-B-123'), 'FY'),
                         (3, 'ty_a', hash_password('Teach-C-123'), 'TY')])
        cur.executemany("INSERT INTO students (rollno, name, class_name, student_id) VALUES (%s, %s, %s, %s)",
                        [('101', 'Asha', 'FY', 'S101'), ('102', 'Bala', 'FY', 'S102'), ('103', 'Chitra', 'FY', 'S103'),
                         ('301', 'Tara', 'TY', 'S301')])
        cur.execute("INSERT INTO attendance (rollno, name, class_name, date, time) VALUES "
                    "('101', 'Asha', 'FY', '2025-07-26', '09:00:00')")   # history from before sessions
        conn.commit()
        cur.close()
        conn.close()
        for number in ('003', '004'):
            result = migrate(number, '--apply')
            assert result.returncode == 0, result.stdout + result.stderr

    @classmethod
    def tearDownClass(cls):
        conn = server()
        conn.cursor().execute(f'DROP DATABASE IF EXISTS `{DB_NAME}`')   # throwaway DB created above
        conn.close()

    def setUp(self):
        appmod.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        appmod.limiter.enabled = False
        p = mock.patch.object(appmod, 'get_connection', lambda: server(DB_NAME))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(appmod.face_engine, 'load_model', return_value=object())
        p.start()
        self.addCleanup(p.stop)
        conn = server(DB_NAME)
        cur = conn.cursor()
        cur.execute('DELETE FROM attendance WHERE session_id IS NOT NULL')
        cur.execute('DELETE FROM class_sessions')
        conn.commit()
        conn.close()

    def q(self, sql, params=()):
        conn = server(DB_NAME)
        cur = conn.cursor()
        cur.execute(sql, params)
        rows = cur.fetchall()
        conn.close()
        return rows

    def teacher(self, username, password):
        client = appmod.app.test_client()
        resp = client.post('/teacher', data={'username': username, 'password': password})
        assert resp.status_code == 302, resp.get_data(as_text=True)
        return client

    def student_marks(self, rollno, session_id, class_name='FY'):
        with mock.patch.object(appmod, 'decode_frames', return_value=['f']), \
                mock.patch.object(appmod, 'identify_from_frames', return_value=(rollno, None)):
            return appmod.app.test_client().post('/make_attendance',
                                                 data={'class_name': class_name, 'session_id': str(session_id)})

    def test_complete_class_workflow(self):
        kiosk = appmod.app.test_client()
        # Before the class starts: no camera, no attendance
        resp = kiosk.get('/make_attendance?class_name=FY')
        self.assertEqual(resp.status_code, 409)
        self.assertIn('Class Not Started', resp.get_data(as_text=True))

        # Teacher A logs in and starts the class
        a = self.teacher('fy_a', 'Teach-A-123')
        self.assertEqual(a.post('/teacher/class/start', data={'class_name': 'FY'}).status_code, 302)
        (sid, status, teacher_id, ended_at), = self.q("SELECT id, status, teacher_id, ended_at FROM class_sessions")
        self.assertEqual((status, teacher_id, ended_at), ('ACTIVE', 1, None))
        html = a.get('/teacher_dashboard').get_data(as_text=True)
        self.assertIn('Class started successfully', html)
        self.assertIn('>ACTIVE<', html)

        # Refresh / log out: the session stays ACTIVE
        a.get('/logout')
        self.assertEqual(self.q("SELECT status FROM class_sessions WHERE id = %s", (sid,)), [('ACTIVE',)])
        a = self.teacher('fy_a', 'Teach-A-123')

        # Students: camera page, marked once, duplicate refused, other class refused
        self.assertIn(f'name="session_id" value="{sid}"', kiosk.get('/make_attendance?class_name=FY').get_data(as_text=True))
        self.assertIn('Asha', self.student_marks('101', sid).get_data(as_text=True))
        self.assertEqual(self.student_marks('102', sid).status_code, 200)
        self.assertIn('already', self.student_marks('101', sid).get_data(as_text=True).lower())
        self.assertEqual(self.student_marks('301', sid).status_code, 403)
        self.assertEqual(self.q("SELECT rollno FROM attendance WHERE session_id = %s ORDER BY rollno", (sid,)),
                         [('101',), ('102',)])

        # Teacher B (same class) may not end A's session; teacher C (TY) may not start FY
        b = self.teacher('fy_b', 'Teach-B-123')
        self.assertEqual(b.post(f'/teacher/class/{sid}/end').status_code, 403)
        self.assertEqual(b.post('/teacher/class/start', data={'class_name': 'FY'}).status_code, 302)   # warning only
        self.assertEqual(self.q("SELECT COUNT(*) FROM class_sessions"), [(1,)])
        c = self.teacher('ty_a', 'Teach-C-123')
        self.assertEqual(c.post('/teacher/class/start', data={'class_name': 'FY'}).status_code, 403)

        # A ends the class: summary numbers, attendance locked, history kept
        resp = a.post(f'/teacher/class/{sid}/end')
        self.assertTrue(resp.headers['Location'].endswith(f'/teacher/sessions/{sid}'))
        html = a.get(resp.headers['Location']).get_data(as_text=True)
        for text in ['data-stat="total">3<', 'data-stat="present">2<', 'data-stat="absent">1<',
                     'data-stat="percentage">66.67%<', 'Class ended successfully']:
            self.assertIn(text, html)
        (status, ended_at, ended_by), = self.q("SELECT status, ended_at, ended_by FROM class_sessions WHERE id = %s", (sid,))
        self.assertEqual((status, ended_by), ('ENDED', 'teacher:fy_a'))
        self.assertIsNotNone(ended_at)

        resp = self.student_marks('103', sid)
        self.assertEqual(resp.status_code, 409)
        self.assertIn('Class Session Ended', resp.get_data(as_text=True))
        ended_page = kiosk.get('/make_attendance?class_name=FY').get_data(as_text=True)
        self.assertIn('Class Session Ended', ended_page)
        self.assertIn('<span>Ended by</span><strong>fy_a</strong>', ended_page)
        self.assertEqual(self.q("SELECT status FROM class_sessions WHERE id = %s", (sid,)), [('ENDED',)])   # not reopened
        self.assertEqual(self.q("SELECT COUNT(*) FROM attendance WHERE session_id = %s", (sid,)), [(2,)])
        self.assertEqual(self.q("SELECT COUNT(*) FROM attendance WHERE session_id IS NULL"), [(1,)])     # history kept

        # Ending twice changes nothing; a new session the same day accepts the same student again
        a.post(f'/teacher/class/{sid}/end')
        self.assertEqual(self.q("SELECT ended_at FROM class_sessions WHERE id = %s", (sid,)), [(ended_at,)])
        a.post('/teacher/class/start', data={'class_name': 'FY'})
        (sid2,), = self.q("SELECT id FROM class_sessions WHERE status = 'ACTIVE'")
        self.assertIn('Asha', self.student_marks('101', sid2).get_data(as_text=True))

        # The administrator can end any session
        admin = appmod.app.test_client()
        with admin.session_transaction() as sess:
            sess['admin_username'] = 'hod'
        self.assertIn('fy_a', admin.get('/admin/dashboard').get_data(as_text=True))
        admin.post(f'/admin/sessions/{sid2}/end')
        self.assertEqual(self.q("SELECT status, ended_by FROM class_sessions WHERE id = %s", (sid2,)),
                         [('ENDED', 'admin:hod')])

    def test_concurrent_start_creates_one_session(self):
        results, errors = [], []
        barrier = threading.Barrier(10)

        def worker(teacher_id):
            conn = server(DB_NAME)
            try:
                barrier.wait()
                results.append(class_sessions.start_session(conn, teacher_id, 'FY', datetime.now())[1])
            except Exception as e:  # pragma: no cover - reported below
                errors.append(e)
            finally:
                conn.close()
        threads = [threading.Thread(target=worker, args=(1 + i % 2,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results, key=str), [None] + ['already_active'] * 9)
        self.assertEqual(self.q("SELECT COUNT(*) FROM class_sessions WHERE class_name = 'FY' AND status = 'ACTIVE'"),
                         [(1,)])

    def test_concurrent_attendance_creates_one_row(self):
        conn = server(DB_NAME)
        session, _ = class_sessions.start_session(conn, 1, 'FY', datetime.now() - timedelta(seconds=1))
        conn.close()
        student = {'rollno': '102', 'name': 'Bala', 'class_name': 'FY'}
        results, errors = [], []
        barrier = threading.Barrier(10)

        def worker():
            c = server(DB_NAME)
            try:
                barrier.wait()
                results.append(class_sessions.record_attendance(c, student, session['id'], datetime.now()))
            except Exception as e:  # pragma: no cover - reported below
                errors.append(e)
            finally:
                c.close()
        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), ['already'] * 9 + ['marked'])
        self.assertEqual(self.q("SELECT COUNT(*) FROM attendance WHERE rollno = '102' AND session_id = %s",
                                (session['id'],)), [(1,)])

    def test_end_waits_for_in_flight_attendance_and_locks_later_ones(self):
        conn = server(DB_NAME)
        session, _ = class_sessions.start_session(conn, 1, 'FY', datetime.now() - timedelta(seconds=1))
        conn.close()
        # An attendance request holds the session row lock...
        inflight = server(DB_NAME)
        cur = inflight.cursor()
        cur.execute("SELECT id FROM class_sessions WHERE id = %s FOR UPDATE", (session['id'],))
        cur.fetchall()
        ended = {}

        def end():
            c = server(DB_NAME)
            ended['result'] = class_sessions.end_session(c, session['id'], datetime.now(), 'teacher:fy_a', teacher_id=1)[1]
            c.close()
        t = threading.Thread(target=end)
        t.start()
        t.join(1.0)
        self.assertTrue(t.is_alive(), 'End Class must wait for the in-flight attendance')
        # ...and completes its insert; only then can the session end
        cur.execute("INSERT INTO attendance (rollno, name, class_name, date, time, session_id) "
                    "VALUES ('103', 'Chitra', 'FY', CURRENT_DATE, CURRENT_TIME, %s)", (session['id'],))
        inflight.commit()
        inflight.close()
        t.join(10)
        self.assertIsNone(ended['result'])
        c = server(DB_NAME)
        self.assertEqual(class_sessions.record_attendance(c, {'rollno': '101', 'name': 'Asha', 'class_name': 'FY'},
                                                          session['id'], datetime.now()), 'session_ended')
        c.close()
        self.assertEqual(self.q("SELECT rollno FROM attendance WHERE session_id = %s", (session['id'],)), [('103',)])

    def test_database_rules(self):
        conn = server(DB_NAME)
        cur = conn.cursor()
        cur.execute("INSERT INTO class_sessions (session_uid, class_name, teacher_id, status, started_at, created_at, updated_at) "
                    "VALUES ('r1', 'TY', 3, 'ACTIVE', NOW(), NOW(), NOW())")
        conn.commit()
        for sql, errno in [
            ("INSERT INTO class_sessions (session_uid, class_name, teacher_id, status, started_at, created_at, updated_at) "
             "VALUES ('r2', 'TY', 3, 'ACTIVE', NOW(), NOW(), NOW())", 1062),                    # second ACTIVE session
            ("INSERT INTO class_sessions (session_uid, class_name, teacher_id, status, started_at, created_at, updated_at) "
             "VALUES ('r3', 'SY', 99, 'ACTIVE', NOW(), NOW(), NOW())", 1452),                   # unknown teacher
            ("UPDATE class_sessions SET status = 'ENDED' WHERE session_uid = 'r1'", 4025),      # ENDED needs ended_at
            ("UPDATE class_sessions SET status = 'ENDED', ended_at = started_at - INTERVAL 1 HOUR "
             "WHERE session_uid = 'r1'", 4025),                                                  # end before start
            ("INSERT INTO attendance (rollno, name, class_name, date, time, session_id) "
             "VALUES ('301', 'Tara', 'TY', CURRENT_DATE, CURRENT_TIME, 999999)", 1452),          # unknown session
        ]:
            with self.subTest(errno=errno, sql=sql[:50]):
                with self.assertRaises(mysql.connector.Error) as ctx:
                    cur.execute(sql)
                self.assertEqual(ctx.exception.errno, errno)
                conn.rollback()
        conn.close()

    def test_migration_script_is_idempotent_and_guarded(self):
        self.assertIn('already applied', migrate('004', '--apply').stdout)
        result = subprocess.run([sys.executable, 'migrations/004_class_sessions.py', '--port', PORT,
                                 '--database', 'face_attendance'], capture_output=True, text=True, cwd=PROJECT_ROOT)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('does not look like a test database', result.stderr + result.stdout)


if __name__ == '__main__':
    unittest.main()
