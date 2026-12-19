"""Measure LBPH recognition quality on the registered faces (read-only).

  python scripts/evaluate_recognizer.py [--faces static/faces]

For every student, even-numbered images train the model and odd-numbered images test it.
  * genuine:  test images vs a model containing everyone -> right person? how close?
  * impostor: test images vs a model WITHOUT that student -> how close does a stranger get?
A good threshold accepts genuine distances and rejects impostor distances.
Compares the original pipeline ("old") with face_engine.prepare() ("new").

Caveat: registration photos are taken in one sitting, so genuine distances here are
optimistic compared with a different day / different lighting.
"""
import argparse
import os
import re
import sys

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import face_engine  # noqa: E402
from validation import is_valid_rollno  # noqa: E402

OLD_CASCADE = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml')


def old_train_input(img):
    """Original train_model.py: re-detect a face inside the stored crop, no resize."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    faces = OLD_CASCADE.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5)
    if len(faces) == 0:
        return None
    x, y, w, h = faces[0]
    return gray[y:y + h, x:x + w]


def old_predict_input(img):
    """Original make_attendance: grayscale face crop as detected, no normalisation."""
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


PIPELINES = {
    'old': (old_train_input, old_predict_input),
    'new': (face_engine.face_from_stored_image, face_engine.face_from_stored_image),
}


def load(faces_dir):
    data = {}
    for rollno in sorted(os.listdir(faces_dir)):
        folder = os.path.join(faces_dir, rollno)
        if not (os.path.isdir(folder) and is_valid_rollno(rollno)):
            continue
        files = sorted(os.listdir(folder), key=lambda f: int(re.sub(r'\D', '', f) or 0))
        imgs = [cv2.imread(os.path.join(folder, f)) for f in files]
        data[rollno] = [i for i in imgs if i is not None]
    return data


def train(samples):
    faces, labels = zip(*samples)
    rec = face_engine.new_recognizer()
    rec.train(list(faces), np.array(labels, dtype=np.int32))
    return rec


def evaluate(data, pipeline):
    train_fn, predict_fn = PIPELINES[pipeline]
    split = {r: (imgs[0::2], imgs[1::2]) for r, imgs in data.items()}
    train_set = {r: [(f, int(r)) for f in map(train_fn, tr) if f is not None] for r, (tr, _) in split.items()}
    usable = [r for r in data if train_set[r] and split[r][1]]
    full = train([s for r in usable for s in train_set[r]])

    genuine, correct, total = [], 0, 0
    impostor = []
    for r in usable:
        tests = [predict_fn(t) for t in split[r][1]]
        tests = [t for t in tests if t is not None]
        for t in tests:
            label, dist = full.predict(t)
            total += 1
            correct += label == int(r)
            if label == int(r):
                genuine.append(dist)
        others = [s for o in usable if o != r for s in train_set[o]]
        if others:
            without = train(others)
            impostor += [without.predict(t)[1] for t in tests]
    return {
        'students': len(usable),
        'train_samples': sum(len(train_set[r]) for r in usable),
        'accuracy': correct / total if total else 0.0,
        'genuine': np.array(genuine),
        'impostor': np.array(impostor),
    }


def consistency_distances(data):
    """Histogram distance between samples of the same person vs different people."""
    same, diff = [], []
    rollnos = list(data)
    for r in rollnos:
        crops = data[r][:10]
        if len(crops) < 2:
            continue
        other = next((data[o][0] for o in rollnos if o != r and data[o]), None)
        group = crops + ([other] if other is not None else [])
        rec = face_engine.new_recognizer()
        rec.train([face_engine.prepare(c) for c in group], np.arange(len(group), dtype=np.int32))
        h = rec.getHistograms()
        for i in range(len(crops)):
            for j in range(i + 1, len(crops)):
                same.append(cv2.compareHist(h[i], h[j], cv2.HISTCMP_CHISQR_ALT))
            if other is not None:
                diff.append(cv2.compareHist(h[i], h[-1], cv2.HISTCMP_CHISQR_ALT))
    return np.array(same), np.array(diff)


def pct(a, q):
    return f"{np.percentile(a, q):6.1f}" if len(a) else '   n/a'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--faces', default='static/faces')
    args = parser.parse_args()
    data = load(args.faces)
    print(f"Students: {len(data)}  images: {sum(map(len, data.values()))}  "
          f"per student: { {r: len(v) for r, v in data.items()} }\n")

    for name in PIPELINES:
        r = evaluate(data, name)
        g, i = r['genuine'], r['impostor']
        print(f"[{name}] students={r['students']} train_samples={r['train_samples']} "
              f"rank-1 accuracy={r['accuracy']:.1%}")
        print(f"   genuine  distance  p50={pct(g, 50)} p95={pct(g, 95)} max={g.max() if len(g) else 0:6.1f}")
        print(f"   impostor distance  min={i.min() if len(i) else 0:6.1f} p5={pct(i, 5)} p50={pct(i, 50)}")
        print("   threshold  accept-genuine  accept-impostor(false accept)")
        for t in (40, 45, 50, 55, 60, 65, 70, 75, 80):
            print(f"      {t:3d}        {np.mean(g < t) if len(g) else 0:6.1%}         "
                  f"{np.mean(i < t) if len(i) else 0:6.1%}")
        print()

    same, diff = consistency_distances(data)
    print(f"[capture consistency] same-person p95={pct(same, 95)} max={same.max():.1f} | "
          f"different-person min={diff.min():.1f} p5={pct(diff, 5)}")


if __name__ == '__main__':
    main()
