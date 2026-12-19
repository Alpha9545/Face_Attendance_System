"""Shared helpers for tests that drive /register without a camera or the real face folders.
(Not a test module: no "test_" prefix.)"""
import contextlib
import os
import shutil
import tempfile
from unittest import mock

import cv2

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_FACES = os.path.join(PROJECT_ROOT, 'static', 'faces')


def student_crops(rollno=None, count=20):
    """Real registration crops (read-only) of one student, repeated to `count` if needed."""
    if rollno is None:
        rollno = next(d for d in sorted(os.listdir(REAL_FACES))
                      if len(os.listdir(os.path.join(REAL_FACES, d))) >= 20)
    folder = os.path.join(REAL_FACES, rollno)
    files = sorted(os.listdir(folder), key=lambda f: int(os.path.splitext(f)[0]))
    crops = [cv2.imread(os.path.join(folder, f)) for f in files]
    crops = [c for c in crops if c is not None]
    return (crops * ((count // len(crops)) + 1))[:count]


@contextlib.contextmanager
def fake_registration(appmod, crops=None, problem=None, duplicate_face=None, retrain_ok=True):
    """Patch the uploaded-frame decoding, duplicate-face check and retraining; point all face
    folders at a temp dir.
    Yields the temp dir paths (faces, staging, archive)."""
    tmp = tempfile.mkdtemp()
    dirs = {key: os.path.join(tmp, key) for key in ('faces', 'staging', 'archive', 'trainer')}
    os.makedirs(dirs['faces'])
    old = {key: appmod.app.config[key] for key in
           ('FACES_DIR', 'FACE_STAGING_DIR', 'FACE_ARCHIVE_DIR', 'TRAINER_DIR')}
    appmod.app.config.update(FACES_DIR=dirs['faces'], FACE_STAGING_DIR=dirs['staging'],
                             FACE_ARCHIVE_DIR=dirs['archive'], TRAINER_DIR=dirs['trainer'])
    samples = student_crops() if crops is None else crops
    try:
        with mock.patch.object(appmod, 'registration_crops',
                               return_value=([] if problem else samples, problem)) as capture, \
                mock.patch.object(appmod, 'is_face_already_registered', return_value=duplicate_face), \
                mock.patch.object(appmod, 'retrain_model', return_value=retrain_ok) as retrain:
            yield {'dirs': dirs, 'capture': capture, 'retrain': retrain}
    finally:
        appmod.app.config.update(old)
        shutil.rmtree(tmp, ignore_errors=True)
