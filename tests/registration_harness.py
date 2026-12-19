"""Shared helpers for tests that drive /register without a camera or the real face folders.
(Not a test module: no "test_" prefix.)"""
import contextlib
import os
import shutil
import tempfile
from unittest import mock

import cv2
import numpy as np

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_FACES = os.path.join(PROJECT_ROOT, 'static', 'faces')


def real_students(min_images=20):
    """Roll numbers with at least `min_images` real face images in static/faces. Face images
    are personal data and are not in git, so a fresh clone has none."""
    if not os.path.isdir(REAL_FACES):
        return []
    return [d for d in sorted(os.listdir(REAL_FACES))
            if os.path.isdir(os.path.join(REAL_FACES, d))
            and len(os.listdir(os.path.join(REAL_FACES, d))) >= min_images]


def synthetic_crops(count=20):
    """Stand-in face crops for tests that stub out every face check (no real faces needed)."""
    image = np.random.RandomState(0).randint(0, 256, (200, 200, 3), dtype=np.uint8)
    return [image.copy() for _ in range(count)]


def student_crops(rollno=None, count=20):
    """Real registration crops (read-only) of one student, repeated to `count` if needed."""
    if rollno is None:
        rollno = real_students()[0]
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
    if crops is None:
        crops = student_crops() if real_students() else synthetic_crops()
    samples = crops
    try:
        with mock.patch.object(appmod, 'registration_crops',
                               return_value=([] if problem else samples, problem)) as capture, \
                mock.patch.object(appmod, 'is_face_already_registered', return_value=duplicate_face), \
                mock.patch.object(appmod, 'retrain_model', return_value=retrain_ok) as retrain:
            yield {'dirs': dirs, 'capture': capture, 'retrain': retrain}
    finally:
        appmod.app.config.update(old)
        shutil.rmtree(tmp, ignore_errors=True)
