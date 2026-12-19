"""Phase 4: server-side input validation and directory-traversal protection.
DB and camera are mocked.

Run from the project root:  python -m unittest discover tests
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)

import app as appmod  # noqa: E402
from validation import (clean_registration, clean_login, clean_attendance_filters,  # noqa: E402
                        face_folder_for, is_valid_rollno)

VALID = {'rollno': '5999', 'student_id': 'abc123', 'name': 'Asha Patil', 'class_name': 'TY',
         'password': 'longenough1', 'confirm_password': 'longenough1'}

TRAVERSAL_ROLLNOS = ['../../templates', '..\\..\\templates', 'C:\\Windows\\Temp\\x', '/etc/passwd',
                     '5950/../../x', '..', '.', '5950\x00', '59\n50']


def with_field(**changes):
    form = dict(VALID)
    form.update(changes)
    return form


class RegistrationValidatorTests(unittest.TestCase):
    def test_valid_input_passes_and_is_normalised(self):
        data, errors = clean_registration(with_field(name='  Asha    Patil ', rollno=' 5999 '))
        self.assertEqual(errors, [])
        self.assertEqual(data['name'], 'Asha Patil')
        self.assertEqual(data['rollno'], '5999')

    def test_surrounding_whitespace_is_trimmed_to_a_safe_value(self):
        data, errors = clean_registration(with_field(rollno='5950\n', class_name=' FY '))
        self.assertEqual(errors, [])
        self.assertEqual((data['rollno'], data['class_name']), ('5950', 'FY'))
        self.assertEqual(face_folder_for(data['rollno']), os.path.join('static/faces', '5950'))
        with self.assertRaises(ValueError):
            face_folder_for('5950\n')  # untrimmed value is never used as a path

    def test_existing_students_formats_pass(self):
        for rollno, sid in [('5950', '1452563'), ('58881', '65151'), ('5960', '1591654686')]:
            self.assertEqual(clean_registration(with_field(rollno=rollno, student_id=sid))[1], [])

    def test_invalid_rollnos(self):
        for rollno in ['', '0123', '0', 'A12', '12 34', '1234567890', '-5', '5.0', '١٢٣', *TRAVERSAL_ROLLNOS]:
            with self.subTest(rollno=rollno):
                errors = clean_registration(with_field(rollno=rollno))[1]
                self.assertTrue(any('Roll number' in e for e in errors))

    def test_invalid_student_ids(self):
        for sid in ['', 'abc', 'abcdefghijk', 'ab-12', "1'; DROP TABLE students;--", 'ab c1']:
            with self.subTest(sid=sid):
                self.assertTrue(any('Student ID' in e for e in clean_registration(with_field(student_id=sid))[1]))

    def test_invalid_names(self):
        for name in ['', 'A', '   ', 'J0hn', '<script>alert(1)</script>', '=HYPERLINK("x")', 'a' * 51, 'Ann-Marie']:
            with self.subTest(name=name):
                self.assertTrue(any('Name' in e for e in clean_registration(with_field(name=name))[1]))

    def test_invalid_classes(self):
        for cls in ['', 'XY', 'fy', 'F Y', "FY' OR '1'='1"]:
            with self.subTest(cls=cls):
                self.assertTrue(any('class' in e for e in clean_registration(with_field(class_name=cls))[1]))

    def test_password_rules(self):
        short = clean_registration(with_field(password='1234567', confirm_password='1234567'))[1]
        self.assertTrue(any('at least 8' in e for e in short))
        long_pw = 'x' * 129
        self.assertTrue(any('at most' in e for e in clean_registration(with_field(password=long_pw, confirm_password=long_pw))[1]))
        self.assertIn('Passwords do not match!', clean_registration(with_field(confirm_password='different1'))[1])
        self.assertEqual(clean_registration(with_field(password='x' * 128, confirm_password='x' * 128))[1], [])

    def test_missing_fields_report_errors_instead_of_crashing(self):
        data, errors = clean_registration({})
        self.assertGreaterEqual(len(errors), 5)


class LoginAndFilterValidatorTests(unittest.TestCase):
    def test_clean_login(self):
        self.assertEqual(clean_login({'rollno': ' 5950 ', 'password': 'p'}, 'rollno'), ('5950', 'p'))
        self.assertEqual(clean_login({'username': 'hod', 'password': 'p'}, 'username'), ('hod', 'p'))
        for form, field in [({}, 'rollno'), ({'rollno': '5950'}, 'rollno'), ({'rollno': '', 'password': 'p'}, 'rollno'),
                            ({'rollno': '../x', 'password': 'p'}, 'rollno'),
                            ({'username': 'u' * 51, 'password': 'p'}, 'username'),
                            ({'username': 'hod', 'password': 'p' * 257}, 'username')]:
            with self.subTest(form=form):
                self.assertIsNone(clean_login(form, field))

    def test_attendance_filters(self):
        self.assertEqual(clean_attendance_filters({'class_name': 'FY', 'date': '2025-07-26'}), ('FY', '2025-07-26'))
        for args in [{'class_name': 'None', 'date': 'None'}, {'class_name': "FY' OR 1=1", 'date': '2025-13-01'},
                     {'date': "2025-07-26' OR '1'='1"}, {'date': '26-07-2025'}, {}]:
            with self.subTest(args=args):
                self.assertEqual(clean_attendance_filters(args), ('', ''))


class FaceFolderTests(unittest.TestCase):
    def test_valid_rollno_stays_inside_faces_dir(self):
        folder = face_folder_for('5950')
        self.assertEqual(folder, os.path.join('static/faces', '5950'))
        base = os.path.realpath('static/faces')
        self.assertEqual(os.path.dirname(os.path.realpath(folder)), base)

    def test_traversal_attempts_are_refused(self):
        for rollno in TRAVERSAL_ROLLNOS:
            with self.subTest(rollno=rollno):
                with self.assertRaises(ValueError):
                    face_folder_for(rollno)

    def test_is_valid_rollno_rejects_non_strings(self):
        for value in [None, 5950, b'5950']:
            self.assertFalse(is_valid_rollno(value))


class RouteValidationTests(unittest.TestCase):
    def setUp(self):
        appmod.app.config['TESTING'] = True
        appmod.app.config['WTF_CSRF_ENABLED'] = False
        appmod.limiter.enabled = False
        self.client = appmod.app.test_client()
        self.no_db = mock.Mock(side_effect=AssertionError('DB must not be queried'))
        self.no_camera = mock.Mock(side_effect=AssertionError('camera must not open'))

    def test_traversal_rollno_rejected_before_db_camera_or_filesystem(self):
        for rollno in TRAVERSAL_ROLLNOS:
            with self.subTest(rollno=rollno):
                with mock.patch.object(appmod, 'get_connection', self.no_db), \
                        mock.patch.object(appmod.cv2, 'VideoCapture', self.no_camera), \
                        mock.patch.object(appmod.os, 'makedirs') as makedirs:
                    resp = self.client.post('/register', data=with_field(rollno=rollno))
                self.assertEqual(resp.status_code, 302)
                makedirs.assert_not_called()

    def test_registration_errors_are_shown_to_the_user(self):
        with mock.patch.object(appmod, 'get_connection', self.no_db):
            self.client.post('/register', data=with_field(rollno='A12', name='J0hn', class_name='XY'))
        page = self.client.get('/register').get_data(as_text=True)
        self.assertIn('Roll number must contain digits only', page)
        self.assertIn('Name must be 2-50 characters', page)
        self.assertIn('valid class', page)

    def test_missing_fields_do_not_cause_400_or_500(self):
        with mock.patch.object(appmod, 'get_connection', self.no_db):
            resp = self.client.post('/register', data={})
        self.assertEqual(resp.status_code, 302)

    def test_logins_reject_invalid_input_without_db(self):
        cases = [('/student', {'rollno': '../../x', 'password': 'p'}, 'Invalid Roll No or Password'),
                 ('/student', {}, 'Invalid Roll No or Password'),
                 ('/teacher', {'username': 'u' * 51, 'password': 'p'}, 'Invalid credentials'),
                 ('/teacher', {}, 'Invalid credentials'),
                 ('/admin', {'username': 'hod', 'password': 'p' * 300}, 'Invalid credentials'),
                 ('/admin', {}, 'Invalid credentials')]
        with mock.patch.object(appmod, 'get_connection', self.no_db):
            for url, form, message in cases:
                with self.subTest(url=url, form=list(form)):
                    resp = self.client.post(url, data=form)
                    self.assertIn(resp.status_code, (200, 401))
                    self.assertIn(message, resp.get_data(as_text=True))

    def test_invalid_dashboard_filters_are_ignored(self):
        executed = []

        class Cursor:
            def execute(self, q, p=()):
                executed.append(p)

            def fetchone(self):
                return {'total_students': 0, 'total_teachers': 0, 'count': 0}

            def fetchall(self):
                return []

            def close(self):
                pass

        class Conn:
            def cursor(self, **kw):
                return Cursor()

            def close(self):
                pass

        with self.client.session_transaction() as sess:
            sess['admin_username'] = 'hod'
        with mock.patch.object(appmod, 'get_connection', Conn):
            resp = self.client.get("/admin/dashboard?class_name=XX&date=2025-99-99")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(executed[0], ())
            executed.clear()
            self.client.get('/admin/download?class_name=FY&date=2025-07-26')
            self.assertEqual(executed[0], ('FY', '2025-07-26'))


class TrainModelRobustnessTest(unittest.TestCase):
    def test_non_numeric_folder_is_skipped_not_fatal(self):
        src_faces = os.path.join(PROJECT_ROOT, 'static', 'faces')
        samples = [d for d in sorted(os.listdir(src_faces))
                   if is_valid_rollno(d) and os.path.isdir(os.path.join(src_faces, d))]
        if not samples:
            self.skipTest('needs face images of a registered student in static/faces (not in git)')
        sample = samples[0]
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        os.makedirs(os.path.join(tmp, 'static', 'faces'))
        shutil.copytree(os.path.join(src_faces, sample), os.path.join(tmp, 'static', 'faces', sample))
        os.makedirs(os.path.join(tmp, 'static', 'faces', 'A12'))
        for f in ('train_model.py', 'validation.py', 'face_engine.py'):
            shutil.copy(os.path.join(PROJECT_ROOT, f), tmp)

        result = subprocess.run([sys.executable, 'train_model.py'], cwd=tmp, capture_output=True,
                                text=True, encoding='utf-8', errors='replace',
                                env=dict(os.environ, PYTHONIOENCODING='utf-8'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Skipping folder 'A12'", result.stdout)
        with open(os.path.join(tmp, 'trainer', 'label_map.json')) as f:
            self.assertEqual(json.load(f), {sample: sample})


if __name__ == '__main__':
    unittest.main()
