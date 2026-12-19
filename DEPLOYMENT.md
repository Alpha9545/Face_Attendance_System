# Deployment Guide

How to install, configure, run and maintain the Face Recognition Attendance System.
Works on Windows and Linux (Python 3.10–3.12, MySQL 8 or MariaDB 10.4+).

## 1. Install

```bash
python -m venv venv
venv\Scripts\activate          # Windows
source venv/bin/activate       # Linux
pip install -r requirements.txt
```

No C compiler or system MySQL libraries are needed. OpenCV is the *headless*
contrib build: the server never opens a camera or a window (the camera runs in the
browser), and LBPH face recognition needs `cv2.face` from the contrib build.

## 2. Configure

Copy `.env.example` to `.env` and fill it in. `.env` is git-ignored — never commit it.

| Setting | Purpose |
|---|---|
| `SECRET_KEY` | Signs login cookies. Required in production. Generate: `python -c "import secrets; print(secrets.token_hex(32))"` |
| `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME` | Database connection. Use a dedicated DB user with only SELECT/INSERT/UPDATE on this database, not `root`. |
| `FLASK_DEBUG` | Keep `0`. `1` enables the interactive debugger (remote code execution). |
| `SESSION_COOKIE_SECURE` | `1` once the site is served over HTTPS. |
| `TRUST_PROXY` | `1` only when an HTTPS reverse proxy is in front (see §5). |
| `HOST`, `PORT`, `THREADS` | Where `python wsgi.py` listens. |
| `RATELIMIT_STORAGE_URI` | `memory://` for one process; `redis://…` for several. |
| `FACE_*_THRESHOLD`, `FACE_MIN_VOTES` | Recognition strictness (see §7). |

## 3. Database

New installation:

```bash
mysql -u <admin-user> -p -e "CREATE DATABASE face_attendance CHARACTER SET utf8mb4"
mysql -u <admin-user> -p face_attendance < face_attendance.sql
mysql -u <admin-user> -p face_attendance < migrations/001_widen_password_columns.sql
DB_MIGRATION_PASSWORD=... python migrations/002_hash_passwords.py --database face_attendance --production --apply
DB_MIGRATION_PASSWORD=... python migrations/003_data_integrity.py --database face_attendance --production --archive-duplicates --apply
DB_MIGRATION_PASSWORD=... python migrations/004_class_sessions.py --database face_attendance --production --apply
```

Then **change the seeded admin and teacher passwords** — `face_attendance.sql` ships
with weak demo passwords.

Upgrading an existing database: run the same migrations in order. Always:

1. back up first: `mysqldump --single-transaction -u <user> -p face_attendance > backup.sql`
2. run each script **without `--apply`** first (dry run) and read what it will do
3. try it on a copy (`face_attendance_test`) before the real database

Every migration has a rollback (`*_rollback.sql`, or `--rollback` on the scripts).
Migration 003 never deletes rows: duplicates/orphans are moved to `attendance_archive`.

Migration 004 (class sessions) adds the `class_sessions` table and `attendance.session_id`;
existing attendance rows are kept unchanged (`session_id` NULL). It needs migration 003 and
MariaDB 10.2.1+ / MySQL 8.0.16+. Until it is applied the app still runs, but attendance
marking shows "Class Sessions Not Set Up" and teachers cannot start a class. Its rollback
refuses to run while a student has two rows on one day (a class that met twice) unless
`--archive-duplicates` is given. Roll back 004 before rolling back 003.

## 4. Train the face model

```bash
python train_model.py
```

Needed once after installation or after upgrading from the old face pipeline (the app
refuses an out-of-date model with "Face recognition is not ready"). Registration
retrains automatically afterwards. Warnings name students whose images are unusable.

## 5. Run

Development (never on a reachable network):

```bash
python app.py
```

Production — refuses to start without `SECRET_KEY` or with `FLASK_DEBUG=1`:

```bash
python wsgi.py                                  # Waitress, Windows or Linux
gunicorn -w 1 --threads 8 -b 127.0.0.1:8000 wsgi:application   # Linux alternative
```

**HTTPS is required.** Browsers only allow camera access on HTTPS pages (or
`http://localhost` on the same computer). Put a reverse proxy in front that terminates
HTTPS and forwards to `127.0.0.1:8000`, then set `TRUST_PROXY=1` and
`SESSION_COOKIE_SECURE=1`. Example (nginx):

```nginx
server {
    listen 443 ssl;
    server_name attendance.example.edu;
    ssl_certificate     /etc/ssl/certs/attendance.pem;
    ssl_certificate_key /etc/ssl/private/attendance.key;
    client_max_body_size 16m;            # registration uploads 20 webcam frames
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Host $host;
    }
}
```

Run one process (Waitress threads, or gunicorn `-w 1`): login rate limits are kept in
memory per process. For several worker processes use Redis via `RATELIMIT_STORAGE_URI`.

## 6. Tests

```bash
python -m unittest discover tests
```

Database integration tests run only against a test server and only create/drop their
own `fa_*_test` databases:

```bash
FA_TEST_DB_PORT=3306 FA_TEST_DB_USER=... FA_TEST_DB_PASSWORD=... python -m unittest discover tests
```

## 7. Face recognition maintenance

- Re-measure accuracy as students are added and tune `FACE_MATCH_THRESHOLD`:
  `python scripts/evaluate_recognizer.py` (read-only). Pick a value between the highest
  "genuine" distance and the lowest "impostor" distance.
- Students with few usable images (see `train_model.py` warnings) should re-register.
- There is no liveness check: a photo of a registered student held up to the camera
  may be accepted. Supervise attendance where that matters.

## 8. Data protection

- `static/faces/` holds biometric data (face images). The app refuses to serve it, but
  back it up securely, restrict filesystem access, and do not commit it to git.
- `instance/` holds staging files and archived face folders; also git-ignored.
- Database backups contain password hashes and personal data — store them securely.
- `attendance_archive` keeps rows removed by migration 003; drop it only when no longer needed.
