import json
import os
import sys
from datetime import datetime

import numpy as np

import face_engine
from validation import is_valid_rollno

import cv2

DATA_DIR = 'static/faces'
MIN_SAMPLES_WARNING = 10


class TrainingError(Exception):
    pass


def _write_atomically(path, write):
    """Write to a temporary file next to `path`, then swap it in, so the app never
    reads a half-written model. The temp name keeps the extension (OpenCV uses it)."""
    root, ext = os.path.splitext(path)
    tmp = f"{root}.tmp{ext}"
    write(tmp)
    os.replace(tmp, path)


def train(data_dir=DATA_DIR, trainer_dir=face_engine.TRAINER_DIR, log=print):
    """Train the LBPH model from every student's face folder. Returns a stats dict.
    Raises TrainingError (and leaves any existing model untouched) if nothing is usable."""
    faces, ids, label_map, per_student = [], [], {}, {}

    # Loop through each student folder (named by roll number)
    for folder_name in sorted(os.listdir(data_dir)):
        folder_path = os.path.join(data_dir, folder_name)
        if not os.path.isdir(folder_path):
            continue

        # One stray folder (e.g. "A12") used to crash training for everyone; skip it instead
        if not is_valid_rollno(folder_name):
            log(f"⚠️ Skipping folder '{folder_name}': not a valid roll number")
            continue

        crops, unreadable = [], 0
        for img_name in sorted(os.listdir(folder_path)):
            img = cv2.imread(os.path.join(folder_path, img_name))
            if img is None:
                unreadable += 1
                continue
            crops.append(img)

        # Stored crops are used directly (re-detecting inside a crop lost samples);
        # samples that do not look like the same person as the rest are left out
        kept = face_engine.consistent_samples(crops)
        samples = [f for f in (face_engine.face_from_stored_image(c) for c in kept) if f is not None]
        dropped = len(crops) - len(samples)
        if dropped or unreadable:
            log(f"⚠️ {folder_name}: using {len(samples)} of {len(crops) + unreadable} images "
                f"({unreadable} unreadable, {dropped} not consistent with the others)")
        if not samples:
            log(f"⚠️ {folder_name}: no usable face images; this student cannot be recognised")
            continue
        if len(samples) < MIN_SAMPLES_WARNING:
            log(f"⚠️ {folder_name}: only {len(samples)} usable images; recognition may be unreliable. "
                "Consider registering this student's face again.")

        label_id = int(folder_name)  # Using roll number as unique ID
        label_map[str(label_id)] = folder_name  # map ID to roll number
        per_student[folder_name] = len(samples)
        faces.extend(samples)
        ids.extend([label_id] * len(samples))

    if not faces:
        raise TrainingError('no usable face images found; the existing model was left unchanged')

    # Train model
    recognizer = face_engine.new_recognizer()
    recognizer.train(faces, np.array(ids, dtype=np.int32))
    os.makedirs(trainer_dir, exist_ok=True)

    info = {
        'preprocess_version': face_engine.PREPROCESS_VERSION,
        'trained_at': datetime.now().isoformat(timespec='seconds'),
        'students': len(label_map),
        'samples': len(faces),
        'per_student': per_student,
    }
    _write_atomically(os.path.join(trainer_dir, face_engine.MODEL_FILE), recognizer.save)

    def dump(obj):
        def write(path):
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(obj, f)
        return write
    _write_atomically(os.path.join(trainer_dir, face_engine.LABEL_MAP_FILE), dump(label_map))
    _write_atomically(os.path.join(trainer_dir, face_engine.MODEL_INFO_FILE), dump(info))
    return info


if __name__ == '__main__':
    try:
        stats = train()
    except TrainingError as e:
        print(f"❌ Training failed: {e}")
        sys.exit(1)
    print(f"✅ Training complete: {stats['students']} students, {stats['samples']} face samples. "
          "Model and label map saved.")
