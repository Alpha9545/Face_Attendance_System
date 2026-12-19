"""Shared face pipeline for training, attendance and duplicate checks.

Everything that feeds the LBPH recognizer goes through `prepare()` so training and
prediction always see faces processed the same way (same size, same lighting
normalisation). Keeps OpenCV's LBPH recogniser; no new models or dependencies.
"""
import json
import os
import threading
from collections import Counter

import cv2
import numpy as np

# Bump when prepare() changes: models trained with another version are refused,
# because their distances are not comparable (retrain with `python train_model.py`).
PREPROCESS_VERSION = 2

FACE_SIZE = (200, 200)          # stored crops and model input
MIN_FACE_PIXELS = 80            # ignore tiny/background faces

# LBPH distances (lower = more similar). Defaults chosen with
# scripts/evaluate_recognizer.py on the 8 registered students (Dec 2026):
#   genuine max 26.9, impostor min 55.0  -> 45 accepts all genuine, no impostors
#   (the old pipeline at the old threshold of 80 accepted 97% of impostors)
#   same-person sample spread p95 44.6, different person min 82.4 -> consistency 70
# Re-run the script after more students register; override via environment.
MATCH_THRESHOLD = float(os.environ.get('FACE_MATCH_THRESHOLD', '45'))
DUPLICATE_THRESHOLD = float(os.environ.get('FACE_DUPLICATE_THRESHOLD', '45'))
CONSISTENCY_THRESHOLD = float(os.environ.get('FACE_CONSISTENCY_THRESHOLD', '70'))
MIN_VOTES = int(os.environ.get('FACE_MIN_VOTES', '3'))

TRAINER_DIR = 'trainer'
MODEL_FILE = 'trainer.yml'
LABEL_MAP_FILE = 'label_map.json'
MODEL_INFO_FILE = 'model_info.json'

_cascade = None


class ModelUnavailable(Exception):
    """The trained recogniser is missing, corrupted or out of date."""


def cascade():
    global _cascade
    if _cascade is None:
        c = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml')
        if c.empty():
            raise RuntimeError('OpenCV face detector (Haar cascade) could not be loaded')
        _cascade = c
    return _cascade


def to_gray(img):
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img


def detect_faces(img):
    gray = to_gray(img)
    faces = cascade().detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5,
                                       minSize=(MIN_FACE_PIXELS, MIN_FACE_PIXELS))
    return [tuple(int(v) for v in f) for f in faces]


def crop_single_face(frame):
    """Return (200x200 colour crop, None) if exactly one face is visible,
    else (None, 'no_face' | 'multiple_faces')."""
    faces = detect_faces(frame)
    if not faces:
        return None, 'no_face'
    if len(faces) > 1:
        return None, 'multiple_faces'
    x, y, w, h = faces[0]
    return cv2.resize(frame[y:y + h, x:x + w], FACE_SIZE), None


def prepare(face_crop):
    """Model input: grayscale, 200x200, histogram-equalised (less sensitive to lighting)."""
    gray = to_gray(face_crop)
    if gray.shape[:2] != FACE_SIZE[::-1]:
        gray = cv2.resize(gray, FACE_SIZE)
    return cv2.equalizeHist(gray)


def face_from_stored_image(img):
    """Stored registration images are already 200x200 face crops: use them as-is
    (re-detecting a face inside a face crop loses samples). Anything else is treated
    as a photo and the largest detected face is used."""
    if img is None:
        return None
    if img.shape[:2] == FACE_SIZE[::-1]:
        return prepare(img)
    faces = detect_faces(img)
    if not faces:
        return None
    x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
    return prepare(img[y:y + h, x:x + w])


def new_recognizer():
    return cv2.face.LBPHFaceRecognizer_create()


def consistent_samples(crops, threshold=CONSISTENCY_THRESHOLD):
    """Drop captured samples that do not look like the same person as the majority
    (e.g. someone else stepping into the frame). Uses LBPH's own histogram distance
    to the medoid sample (the one most similar to all the others)."""
    if len(crops) < 3:
        return list(crops)
    rec = new_recognizer()
    rec.train([prepare(c) for c in crops], np.arange(len(crops), dtype=np.int32))
    hists = rec.getHistograms()
    n = len(hists)
    dist = np.zeros((n, n))
    for i in range(n):
        for j in range(i + 1, n):
            dist[i, j] = dist[j, i] = cv2.compareHist(hists[i], hists[j], cv2.HISTCMP_CHISQR_ALT)
    medoid = int(np.argmin(np.median(dist, axis=1)))
    return [c for i, c in enumerate(crops) if i == medoid or dist[medoid, i] <= threshold]


def decide_identity(predictions, threshold=MATCH_THRESHOLD, min_votes=MIN_VOTES):
    """Accept a person only after `min_votes` frames agree under the threshold and no
    other person is matched as often. predictions: iterable of (label, distance)."""
    accepted = [label for label, distance in predictions if label is not None and distance < threshold]
    if not accepted:
        return None
    ranked = Counter(accepted).most_common(2)
    label, votes = ranked[0]
    if votes < min_votes:
        return None
    if len(ranked) > 1 and ranked[1][1] * 2 >= votes:
        return None  # ambiguous between two people
    return label


class FaceModel:
    def __init__(self, recognizer, label_map, info):
        self.recognizer = recognizer
        self.label_map = label_map
        self.info = info

    def predict(self, face_crop):
        """Return (rollno or None, distance)."""
        label, distance = self.recognizer.predict(prepare(face_crop))
        return self.label_map.get(str(label)), float(distance)


_model_lock = threading.Lock()
_model_cache = {'key': None, 'model': None}


def _paths(trainer_dir):
    return tuple(os.path.join(trainer_dir, f) for f in (MODEL_FILE, LABEL_MAP_FILE, MODEL_INFO_FILE))


def load_model(trainer_dir=TRAINER_DIR):
    """Load the trained model once and reuse it until the files change.
    Raises ModelUnavailable with a human-readable reason."""
    model_path, map_path, info_path = _paths(trainer_dir)
    missing = [os.path.basename(p) for p in (model_path, map_path, info_path) if not os.path.isfile(p)]
    if missing:
        raise ModelUnavailable(f"trained model files missing: {', '.join(missing)}")
    key = tuple((os.path.getmtime(p), os.path.getsize(p)) for p in (model_path, map_path, info_path))
    with _model_lock:
        if _model_cache['key'] == key:
            return _model_cache['model']
        try:
            with open(info_path, encoding='utf-8') as f:
                info = json.load(f)
            with open(map_path, encoding='utf-8') as f:
                label_map = json.load(f)
        except (OSError, ValueError) as e:
            raise ModelUnavailable(f'model metadata unreadable: {e}')
        if info.get('preprocess_version') != PREPROCESS_VERSION:
            raise ModelUnavailable('model was trained with an older face pipeline; retrain it')
        if not isinstance(label_map, dict) or not label_map or \
                not all(isinstance(k, str) and isinstance(v, str) for k, v in label_map.items()):
            raise ModelUnavailable('label map is empty or malformed')
        recognizer = new_recognizer()
        try:
            recognizer.read(model_path)
        except cv2.error as e:
            raise ModelUnavailable(f'trained model file is corrupted: {e.msg if hasattr(e, "msg") else e}')
        model = FaceModel(recognizer, label_map, info)
        _model_cache.update(key=key, model=model)
        return model


def find_registered_face(model, crops, threshold=DUPLICATE_THRESHOLD):
    """Return the roll number whose face clearly matches most of these samples, else None."""
    if model is None or not crops:
        return None
    predictions = [model.predict(c) for c in crops]
    return decide_identity(predictions, threshold=threshold, min_votes=max(1, (len(crops) + 1) // 2))
