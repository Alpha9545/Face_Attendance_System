"""Phase 6: face pipeline, model loading, training and registration integrity.

Uses the registered face crops in static/faces READ-ONLY; models are trained into temp
folders, never into trainer/. No camera needed (frames are synthesised from real crops).
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

import cv2
import numpy as np

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_ROOT)

import app as appmod  # noqa: E402
import face_engine  # noqa: E402
import train_model  # noqa: E402
from registration_harness import REAL_FACES, real_students, student_crops  # noqa: E402

STUDENTS = real_students()
if len(STUDENTS) < 3:
    # Face images are personal data and are not in git: these tests need a local copy
    raise unittest.SkipTest('needs face images of at least 3 registered students in static/faces')
A, B, C = STUDENTS[:3]   # three fully registered students


def detectable(crops):
    return [c for c in crops if face_engine.detect_faces(canvas([c]))]


def canvas(crops, size=(480, 800)):
    """A camera-like frame with the given face crops pasted side by side."""
    frame = np.full((*size, 3), 90, dtype=np.uint8)
    for i, crop in enumerate(crops):
        x = 60 + i * 340
        frame[140:340, x:x + 200] = crop
    return frame


def train_into(tmp, rollnos):
    faces = os.path.join(tmp, 'faces')
    for r in rollnos:
        shutil.copytree(os.path.join(REAL_FACES, r), os.path.join(faces, r))
    trainer = os.path.join(tmp, 'trainer')
    info = train_model.train(faces, trainer, log=lambda *_: None)
    return faces, trainer, info


class PipelineTests(unittest.TestCase):
    def test_crop_single_face(self):
        face = detectable(student_crops(A))[0]
        crop, problem = face_engine.crop_single_face(canvas([face]))
        self.assertIsNone(problem)
        self.assertEqual(crop.shape, (200, 200, 3))
        self.assertEqual(face_engine.crop_single_face(canvas([]))[1], 'no_face')

    def test_two_people_in_frame_are_refused(self):
        a = detectable(student_crops(A))[0]
        b = detectable(student_crops(B))[0]
        self.assertEqual(face_engine.crop_single_face(canvas([a, b]))[1], 'multiple_faces')

    def test_prepare_is_consistent_and_normalised(self):
        crop = student_crops(A)[0]
        p1, p2 = face_engine.prepare(crop), face_engine.prepare(crop)
        self.assertEqual(p1.shape, (200, 200))
        self.assertEqual(p1.dtype, np.uint8)
        self.assertTrue(np.array_equal(p1, p2))
        self.assertEqual(face_engine.prepare(cv2.resize(crop, (120, 120))).shape, (200, 200))
        # Lighting normalisation: a much darker copy maps to a similar model input
        darker = (crop * 0.5).astype(np.uint8)
        self.assertLess(np.mean(np.abs(face_engine.prepare(darker).astype(int) - p1.astype(int))), 20)

    def test_consistency_filter_drops_another_persons_face(self):
        crops = student_crops(A, 12) + [student_crops(B)[0]]
        kept = face_engine.consistent_samples(crops)
        self.assertEqual(len(kept), 12)
        self.assertFalse(any(c is crops[-1] for c in kept))

    def test_consistency_filter_drops_non_face_sample(self):
        # Real case: static/faces/5904/4.jpg is a window, not a face
        bad = os.path.join(REAL_FACES, '5904', '4.jpg')
        if not os.path.exists(bad):
            self.skipTest('5904/4.jpg not present')
        crops = student_crops(A, 10) + [cv2.imread(bad)]
        self.assertEqual(len(face_engine.consistent_samples(crops)), 10)

    def test_decide_identity(self):
        d = face_engine.decide_identity
        self.assertIsNone(d([]))
        self.assertIsNone(d([('5950', 20), ('5950', 21)]))                       # too few votes
        self.assertEqual(d([('5950', 20)] * 3), '5950')
        self.assertIsNone(d([('5950', 80)] * 5))                                  # too far
        self.assertIsNone(d([('5950', 20)] * 3 + [('5902', 20)] * 2))             # ambiguous
        self.assertEqual(d([('5950', 20)] * 5 + [('5902', 20)] * 1), '5950')
        self.assertIsNone(d([(None, 10)] * 5))


class ModelLoadingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.faces, self.trainer, self.info = train_into(self.tmp, [A, B])

    def test_trained_model_files_and_info(self):
        self.assertEqual(sorted(os.listdir(self.trainer)), ['label_map.json', 'model_info.json', 'trainer.yml'])
        self.assertEqual(self.info['preprocess_version'], face_engine.PREPROCESS_VERSION)
        self.assertEqual(self.info['students'], 2)

    def test_missing_files(self):
        os.remove(os.path.join(self.trainer, 'label_map.json'))
        with self.assertRaisesRegex(face_engine.ModelUnavailable, 'missing'):
            face_engine.load_model(self.trainer)

    def test_corrupted_model_file(self):
        with open(os.path.join(self.trainer, 'trainer.yml'), 'w') as f:
            f.write('%YAML:1.0\nthis is not a model\n')
        with self.assertRaisesRegex(face_engine.ModelUnavailable, 'corrupted'):
            face_engine.load_model(self.trainer)

    def test_truncated_model_file(self):
        path = os.path.join(self.trainer, 'trainer.yml')
        with open(path, 'rb') as f:
            data = f.read()
        with open(path, 'wb') as f:
            f.write(data[:len(data) // 3])
        with self.assertRaises(face_engine.ModelUnavailable):
            face_engine.load_model(self.trainer)

    def test_malformed_label_map_and_info(self):
        with open(os.path.join(self.trainer, 'label_map.json'), 'w') as f:
            f.write('{not json')
        with self.assertRaisesRegex(face_engine.ModelUnavailable, 'unreadable'):
            face_engine.load_model(self.trainer)
        with open(os.path.join(self.trainer, 'label_map.json'), 'w') as f:
            json.dump([], f)
        with self.assertRaisesRegex(face_engine.ModelUnavailable, 'malformed'):
            face_engine.load_model(self.trainer)

    def test_old_pipeline_model_is_refused(self):
        path = os.path.join(self.trainer, 'model_info.json')
        with open(path) as f:
            info = json.load(f)
        info['preprocess_version'] = 1
        with open(path, 'w') as f:
            json.dump(info, f)
        with self.assertRaisesRegex(face_engine.ModelUnavailable, 'retrain'):
            face_engine.load_model(self.trainer)

    def test_model_is_cached_and_reloaded_after_retraining(self):
        m1 = face_engine.load_model(self.trainer)
        self.assertIs(face_engine.load_model(self.trainer), m1)
        time.sleep(1.1)  # make sure modification times differ
        shutil.copytree(os.path.join(REAL_FACES, C), os.path.join(self.faces, C))
        train_model.train(self.faces, self.trainer, log=lambda *_: None)
        m2 = face_engine.load_model(self.trainer)
        self.assertIsNot(m2, m1)
        self.assertIn(C, m2.label_map.values())


class RecognitionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        _, cls.trainer, _ = train_into(cls.tmp, [A, B])
        cls.model = face_engine.load_model(cls.trainer)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def test_registered_students_are_recognised(self):
        for r in (A, B):
            self.assertEqual(face_engine.find_registered_face(self.model, student_crops(r, 10)), r)

    def test_stranger_is_not_matched_to_anyone(self):
        # C is not in the model: the old threshold (80) would have accepted most such faces
        self.assertIsNone(face_engine.find_registered_face(self.model, student_crops(C, 10)))
        predictions = [self.model.predict(c) for c in student_crops(C, 10)]
        self.assertIsNone(face_engine.decide_identity(predictions))

    def test_identifies_from_browser_frames(self):
        frames = [canvas([c]) for c in detectable(student_crops(A, 10))]
        self.assertEqual(appmod.identify_from_frames(self.model, frames), (A, None))

    def test_stranger_frames_are_not_recognised(self):
        frames = [canvas([c]) for c in detectable(student_crops(C, 10))]
        self.assertEqual(appmod.identify_from_frames(self.model, frames), (None, 'not_recognized'))

    def test_frames_with_two_people_are_ignored(self):
        a, c = detectable(student_crops(A))[0], detectable(student_crops(C))[0]
        self.assertEqual(appmod.identify_from_frames(self.model, [canvas([a, c])] * 5), (None, 'multiple_faces'))
        self.assertEqual(appmod.identify_from_frames(self.model, [canvas([])] * 5), (None, 'no_face'))


def jpeg(img):
    return cv2.imencode('.jpg', img)[1].tobytes()


def upload(frames):
    from io import BytesIO
    return [(BytesIO(jpeg(f) if isinstance(f, np.ndarray) else f), f'frame{i}.jpg')
            for i, f in enumerate(frames)]


class FrameDecodingTests(unittest.TestCase):
    def files(self, payloads):
        from werkzeug.datastructures import FileStorage
        from io import BytesIO
        return [FileStorage(BytesIO(p), filename=f'f{i}.jpg') for i, p in enumerate(payloads)]

    def test_valid_frames_decode(self):
        frames = appmod.decode_frames(self.files([jpeg(canvas([]))] * 3))
        self.assertEqual(len(frames), 3)
        self.assertEqual(frames[0].shape, (480, 800, 3))

    def test_rejections(self):
        too_big_pixels = np.zeros((2100, 2100, 3), dtype=np.uint8)
        cases = {
            'no_frames': [],
            'too_many_frames': [jpeg(canvas([]))] * (appmod.MAX_UPLOAD_FRAMES + 1),
            'invalid_image': [b'<?php echo 1; ?>'],
        }
        for code, payloads in cases.items():
            with self.subTest(code=code):
                with self.assertRaises(appmod.FrameError) as ctx:
                    appmod.decode_frames(self.files(payloads))
                self.assertEqual(ctx.exception.code, code)
        for payload in [jpeg(np.zeros((50, 50, 3), dtype=np.uint8)), jpeg(too_big_pixels),
                        b'\xff\xd8' + b'0' * (appmod.MAX_FRAME_BYTES + 10)]:
            with self.assertRaises(appmod.FrameError):
                appmod.decode_frames(self.files([payload]))

    def test_registration_crops_only_from_single_face_frames(self):
        a, b = detectable(student_crops(A))[:1], detectable(student_crops(B))[:1]
        files = self.files([jpeg(canvas(a)), jpeg(canvas(a + b))] * 10)
        crops, problem = appmod.registration_crops(files)
        self.assertIsNone(problem)
        self.assertEqual(len(crops), 10)
        self.assertEqual(len(face_engine.consistent_samples(crops)), 10)  # all the one person


class Cursor:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, query, params=()):
        self.conn.executed.append(query)
        if self.conn.insert_error and query.lstrip().startswith('INSERT'):
            raise self.conn.insert_error

    def close(self):
        pass


class Conn:
    def __init__(self, insert_error=None, commit_error=None):
        self.insert_error, self.commit_error = insert_error, commit_error
        self.executed, self.committed, self.rolled_back = [], False, False

    def cursor(self, **kw):
        return Cursor(self)

    def commit(self):
        if self.commit_error:
            raise self.commit_error
        self.committed = True

    def rollback(self):
        self.rolled_back = True


class CompleteRegistrationTests(unittest.TestCase):
    DATA = {'rollno': '4321', 'student_id': 'abcd9', 'name': 'New Student', 'class_name': 'FY',
            'password': 'longenough1'}

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dirs = {k: os.path.join(self.tmp, k) for k in ('faces', 'staging', 'archive', 'trainer')}
        os.makedirs(self.dirs['faces'])
        old = {k: appmod.app.config[k] for k in ('FACES_DIR', 'FACE_STAGING_DIR', 'FACE_ARCHIVE_DIR', 'TRAINER_DIR')}
        appmod.app.config.update(FACES_DIR=self.dirs['faces'], FACE_STAGING_DIR=self.dirs['staging'],
                                 FACE_ARCHIVE_DIR=self.dirs['archive'], TRAINER_DIR=self.dirs['trainer'])
        self.addCleanup(appmod.app.config.update, old)
        self.final = os.path.join(self.dirs['faces'], '4321')
        self.ctx = appmod.app.app_context()
        self.ctx.push()
        self.addCleanup(self.ctx.pop)

    def staging_empty(self):
        return not os.path.isdir(self.dirs['staging']) or os.listdir(self.dirs['staging']) == []

    def test_success_stores_row_and_images_together(self):
        conn = Conn()
        self.assertEqual(appmod.complete_registration(conn, self.DATA, student_crops(A)), 'ok')
        self.assertTrue(conn.committed)
        self.assertEqual(len(os.listdir(self.final)), 20)
        self.assertTrue(self.staging_empty())

    def test_too_few_samples_stores_nothing(self):
        conn = Conn()
        result = appmod.complete_registration(conn, self.DATA, student_crops(A, appmod.MIN_SAMPLES - 1))
        self.assertEqual(result, 'too_few_samples')
        self.assertEqual(conn.executed, [])
        self.assertFalse(os.path.exists(self.final))

    def test_intruder_samples_are_not_saved(self):
        crops = student_crops(A, 15) + student_crops(B, 2)
        self.assertEqual(appmod.complete_registration(Conn(), self.DATA, crops), 'ok')
        self.assertEqual(len(os.listdir(self.final)), 15)

    def test_existing_face_is_refused(self):
        _, trainer, _ = train_into(os.path.join(self.tmp, 'm'), [A])
        appmod.app.config['TRAINER_DIR'] = trainer
        conn = Conn()
        self.assertEqual(appmod.complete_registration(conn, self.DATA, student_crops(A)), f'face_exists:{A}')
        self.assertEqual(conn.executed, [])
        self.assertFalse(os.path.exists(self.final))

    def test_duplicate_row_leaves_no_images(self):
        err = appmod.mysql.connector.IntegrityError(msg='dup', errno=appmod.ER_DUP_ENTRY)
        conn = Conn(insert_error=err)
        self.assertEqual(appmod.complete_registration(conn, self.DATA, student_crops(A)), 'duplicate')
        self.assertTrue(conn.rolled_back)
        self.assertFalse(os.path.exists(self.final))
        self.assertTrue(self.staging_empty())

    def test_failed_commit_removes_images_too(self):
        conn = Conn(commit_error=appmod.mysql.connector.OperationalError('lost connection'))
        with self.assertRaises(appmod.mysql.connector.OperationalError):
            appmod.complete_registration(conn, self.DATA, student_crops(A))
        self.assertTrue(conn.rolled_back)
        self.assertFalse(os.path.exists(self.final))
        self.assertTrue(self.staging_empty())

    def test_leftover_folder_from_old_registration_is_archived_not_mixed(self):
        os.makedirs(self.final)
        for i in range(1, 4):
            cv2.imwrite(os.path.join(self.final, f'{i}.jpg'), student_crops(B)[0])
        self.assertEqual(appmod.complete_registration(Conn(), self.DATA, student_crops(A)), 'ok')
        self.assertEqual(len(os.listdir(self.final)), 20)
        archived = os.listdir(self.dirs['archive'])
        self.assertEqual(len(archived), 1)
        self.assertEqual(len(os.listdir(os.path.join(self.dirs['archive'], archived[0]))), 3)


class TrainingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_empty_faces_dir_keeps_existing_model(self):
        _, trainer, _ = train_into(self.tmp, [A])
        before = {f: os.path.getmtime(os.path.join(trainer, f)) for f in os.listdir(trainer)}
        empty = os.path.join(self.tmp, 'empty')
        os.makedirs(empty)
        with self.assertRaises(train_model.TrainingError):
            train_model.train(empty, trainer, log=lambda *_: None)
        self.assertEqual(before, {f: os.path.getmtime(os.path.join(trainer, f)) for f in os.listdir(trainer)})

    def test_no_temp_files_left_and_non_face_sample_skipped(self):
        faces = os.path.join(self.tmp, 'faces')
        shutil.copytree(os.path.join(REAL_FACES, A), os.path.join(faces, A))
        cv2.imwrite(os.path.join(faces, A, '99.jpg'), np.full((200, 200, 3), 230, dtype=np.uint8))
        with open(os.path.join(faces, A, 'broken.jpg'), 'wb') as f:
            f.write(b'not an image')
        messages = []
        info = train_model.train(faces, os.path.join(self.tmp, 'trainer'), log=messages.append)
        self.assertEqual(info['per_student'][A], 20)
        self.assertTrue(any('1 unreadable, 1 not consistent' in m for m in messages), messages)
        self.assertFalse([f for f in os.listdir(os.path.join(self.tmp, 'trainer')) if '.tmp' in f])


class FaceImagePrivacyTests(unittest.TestCase):
    def test_face_images_are_not_served(self):
        client = appmod.app.test_client()
        real = next(f for f in os.listdir(os.path.join(REAL_FACES, A)))
        for url in [f'/static/faces/{A}/{real}', f'/static/FACES/{A}/{real}', f'/static/Faces/{A}/{real}',
                    f'/static/./faces/{A}/{real}', f'/static/nav/../faces/{A}/{real}',
                    f'/static/faces%2F{A}%2F{real}', f'/static/faces%5C{A}%5C{real}',
                    '/static/faces/', '/static/faces']:
            with self.subTest(url=url):
                resp = client.get(url)
                self.assertNotEqual(resp.status_code, 200)
                self.assertNotEqual(resp.mimetype, 'image/jpeg')

    def test_other_static_files_still_served(self):
        resp = appmod.app.test_client().get('/static/nav.css')
        self.assertEqual(resp.status_code, 200)
        resp.close()


class AttendanceDb:
    """Minimal fake DB for /make_attendance: one student, one ACTIVE FY class session
    (id 5), records inserts."""

    SESSION = {'id': 5, 'session_uid': 'u' * 32, 'class_name': 'FY', 'teacher_id': 1, 'teacher_name': 'fyt',
               'status': 'ACTIVE', 'started_at': datetime.now() - timedelta(hours=1), 'ended_at': None,
               'ended_by': None}

    def __init__(self, rollno):
        self.rollno, self.inserted = rollno, []

    def __call__(self):
        return self

    def cursor(self, **kw):
        db = self

        class Cur:
            def execute(self, q, p=()):
                self.q, self.p = q, p
                if q.lstrip().startswith('INSERT INTO attendance'):
                    db.inserted.append(p)

            def fetchone(self):
                if 'FROM students' in self.q and self.p[0] == db.rollno:
                    return {'rollno': db.rollno, 'name': 'Student', 'class_name': 'FY'}
                if 'FROM class_sessions' in self.q and (self.p in ((5,), ('FY',))):
                    return dict(db.SESSION)
                return None

            def close(self):
                pass
        return Cur()

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


class AttendanceRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        _, cls.trainer, _ = train_into(cls.tmp, [A, B])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def setUp(self):
        appmod.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        appmod.limiter.enabled = False
        self.client = appmod.app.test_client()
        patcher = mock.patch.dict(appmod.app.config, TRAINER_DIR=self.trainer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, frames, db=None):
        db = db or AttendanceDb(A)
        with mock.patch.object(appmod, 'get_connection', db):
            resp = self.client.post('/make_attendance',
                                    data={'frames': upload(frames), 'class_name': 'FY', 'session_id': '5'},
                                    content_type='multipart/form-data')
        return resp, db

    def test_get_shows_camera_page_and_marks_nothing(self):
        with mock.patch.object(appmod, 'get_connection', side_effect=AssertionError('no DB on GET')):
            chooser = self.client.get('/make_attendance')
        self.assertEqual(chooser.status_code, 200)
        self.assertNotIn('id="camera"', chooser.get_data(as_text=True))
        db = AttendanceDb(A)
        with mock.patch.object(appmod, 'get_connection', db):
            resp = self.client.get('/make_attendance?class_name=FY')
        self.assertEqual(db.inserted, [])
        html = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('id="camera"', html)
        self.assertIn('js/face_capture.js', html)
        self.assertIn(f'const FRAME_COUNT = {appmod.ATTENDANCE_FRAMES};', html)

    def test_registered_student_is_marked_from_uploaded_frames(self):
        resp, db = self.post([canvas([c]) for c in detectable(student_crops(A, 10))])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(db.inserted), 1)
        self.assertEqual(db.inserted[0][0], A)

    def test_stranger_is_not_marked_and_offered_registration(self):
        resp, db = self.post([canvas([c]) for c in detectable(student_crops(C, 10))])
        html = resp.get_data(as_text=True)
        self.assertEqual(db.inserted, [])
        self.assertIn('not recognised', html)
        self.assertIn('Register here', html)

    def test_no_frames_or_bad_frames(self):
        resp, db = self.post([])
        self.assertEqual(resp.status_code, 400)
        self.assertIn('allow camera access', resp.get_data(as_text=True))
        resp, db = self.post([b'not an image'])
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(db.inserted, [])

    def test_two_people_get_a_retry_message(self):
        a, b = detectable(student_crops(A))[0], detectable(student_crops(B))[0]
        resp, db = self.post([canvas([a, b])] * 5)
        self.assertEqual(resp.status_code, 422)
        self.assertIn('More than one face', resp.get_data(as_text=True))
        self.assertEqual(db.inserted, [])

    def test_post_requires_csrf_token(self):
        appmod.app.config['WTF_CSRF_ENABLED'] = True
        self.addCleanup(appmod.app.config.__setitem__, 'WTF_CSRF_ENABLED', False)
        resp, db = self.post([canvas([c]) for c in detectable(student_crops(A, 10))])
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(db.inserted, [])

    def test_oversized_upload_is_refused(self):
        resp, db = self.post([b'\xff' * (17 * 1024 * 1024)])
        self.assertEqual(resp.status_code, 413)
        self.assertEqual(db.inserted, [])

    def test_missing_model_gives_friendly_503(self):
        empty = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, empty, True)
        appmod.app.config['TRAINER_DIR'] = empty
        for resp in (self.client.get('/make_attendance'), self.post([canvas([])])[0]):
            self.assertEqual(resp.status_code, 503)
            self.assertIn('Face recognition is not ready', resp.get_data(as_text=True))


class RegisterRouteFramesTests(unittest.TestCase):
    FORM = {'rollno': '4321', 'student_id': 'abcd9', 'name': 'New Student', 'class_name': 'FY',
            'password': 'longenough1', 'confirm_password': 'longenough1'}

    def setUp(self):
        appmod.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        appmod.limiter.enabled = False
        self.client = appmod.app.test_client()

    def test_register_page_includes_browser_capture(self):
        html = self.client.get('/register').get_data(as_text=True)
        self.assertIn('js/face_capture.js', html)
        self.assertIn('name="frames"', html)
        self.assertIn(f'const FRAME_COUNT = {appmod.REQUIRED_SAMPLES};', html)
        self.assertNotIn('face_data', html)  # the old handler read an element that never existed

    def test_registration_with_uploaded_frames_stores_faces(self):
        from registration_harness import fake_registration
        from test_attendance_logic import Conn
        frames = [canvas([c]) for c in detectable(student_crops(A, 20))]
        with fake_registration(appmod) as h, mock.patch.object(appmod, 'get_connection', lambda: Conn()):
            # The harness fakes frame decoding; use the real decoder here so uploads are processed
            with mock.patch.object(appmod, 'registration_crops', REAL_REGISTRATION_CROPS):
                resp = self.client.post('/register', data={**self.FORM, 'frames': upload(frames)},
                                        content_type='multipart/form-data')
            stored = os.listdir(os.path.join(h['dirs']['faces'], '4321'))
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        self.assertGreaterEqual(len(stored), appmod.MIN_SAMPLES)
        h['retrain'].assert_called_once()

    def test_registration_without_frames_stores_nothing(self):
        with mock.patch.object(appmod, 'get_connection', side_effect=AssertionError('no DB')):
            resp = self.client.post('/register', data=self.FORM)
        self.assertEqual(resp.status_code, 422)
        self.assertIn('allow camera access', resp.get_data(as_text=True))


REAL_REGISTRATION_CROPS = appmod.registration_crops


if __name__ == '__main__':
    unittest.main()
