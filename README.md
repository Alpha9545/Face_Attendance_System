# 🎓 Face Recognition Attendance System

A web-based attendance system for colleges, built with **Flask**, **OpenCV** and **MySQL/MariaDB**.
A teacher starts a class, students mark attendance by looking at a camera, and the teacher
ends the class. Attendance is locked after that, and teachers get reports and exports.

Repository: <https://github.com/Alpha9545/Face_Attendance_System>

---

## ✨ Features

**Students**
- Register with roll number, student ID, name, class and password; 20 face images are captured in the browser
- Mark attendance by face recognition, only while their class is in session
- Log in to see their own attendance history and attendance rate

**Teachers**
- **Start Class / End Class**: students can mark attendance only while the session is active. Ending asks for confirmation, then shows a session summary (present, absent, percentage)
- A session stays active after logout or a closed browser, until the teacher (or an admin) ends it
- **Date-wise attendance matrix** (students × dates) with presets (Today, Last 7/30 days, This month, custom range), totals, percentages and low-attendance highlighting
- Search, sort, **Excel and CSV export**, print and a printable report
- Check-in log with exact times, and a student list export

**Administrators**
- Attendance overview across all classes, filters and CSV export
- See and end any active class session

**Security**
- Hashed passwords, CSRF protection, login rate limiting and security headers
- Server-side validation on every form; face images are never served publicly
- Database rules (one active session per class, one attendance per student per session) that stay correct under simultaneous requests

---

## 🧰 Requirements

| | |
|---|---|
| Python | **3.10, 3.11 or 3.12** (3.13 is not tested) |
| Database | **MariaDB 10.4+** (e.g. XAMPP) or **MySQL 8.0.16+** |
| Browser | Chrome, Edge or Firefox with a webcam |
| OS | Windows or Linux |

No C compiler is needed. The camera runs in the browser, so the server needs no camera.

> **Camera access needs `http://localhost` or HTTPS.** Browsers block the camera on plain
> `http://` addresses other than localhost. To use the app from other computers, serve it
> over HTTPS (see [DEPLOYMENT.md](DEPLOYMENT.md)).

---

## 🚀 Installation (step by step)

### 1. Get the code

```bash
git clone https://github.com/Alpha9545/Face_Attendance_System.git
cd Face_Attendance_System
```

### 2. Create a virtual environment and install packages

**Windows (Command Prompt):**
```bat
py -3.12 -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
```

**Linux / macOS:**
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 3. Start the database

With **XAMPP**: open the XAMPP Control Panel and start **MySQL**. The default port is
`3306`; if you changed it (e.g. to `3307`), use your port everywhere below.

### 4. Create the database and apply the migrations

Run these from the project folder with the virtual environment active. On Windows with
XAMPP the MySQL client is `C:\xampp\mysql\bin\mysql.exe`; replace `mysql` below with that
full path if `mysql` is not on your PATH. Add `-p` if your root user has a password.

```bash
mysql -u root -P 3306 -e "CREATE DATABASE face_attendance CHARACTER SET utf8mb4"
mysql -u root -P 3306 face_attendance < face_attendance.sql
mysql -u root -P 3306 face_attendance < migrations/001_widen_password_columns.sql

python migrations/002_hash_passwords.py   --port 3306 --database face_attendance --production --apply
python migrations/003_data_integrity.py   --port 3306 --database face_attendance --production --archive-duplicates --apply
python migrations/004_class_sessions.py   --port 3306 --database face_attendance --production --apply
```

(Instead of the first three lines you can create the database in **phpMyAdmin**, import
`face_attendance.sql`, then import `migrations/001_widen_password_columns.sql`.)

The migration scripts read the database password from the `DB_MIGRATION_PASSWORD`
environment variable (empty by default, which matches XAMPP's root user). Each script
does a dry run if you leave out `--apply`, and has a `--rollback` option.

### 5. Configure the app

Copy `.env.example` to `.env` and edit it:

```bash
copy .env.example .env        # Windows
cp .env.example .env          # Linux / macOS
```

The important settings:

```ini
SECRET_KEY=<paste a random value>      # python -c "import secrets; print(secrets.token_hex(32))"
DB_HOST=localhost
DB_PORT=3306                           # your MySQL port
DB_USER=root
DB_PASSWORD=
DB_NAME=face_attendance
FLASK_DEBUG=0
```

`.env` holds secrets and is git-ignored. Never commit it.

### 6. Run

```bash
python app.py
```

Open **http://localhost:5000** in your browser.

For real use, run the production server instead. It refuses to start without a `SECRET_KEY`:

```bash
python wsgi.py                # http://127.0.0.1:8000 (HOST/PORT in .env)
```

---

## 🔑 First login and accounts

`face_attendance.sql` creates demo accounts:

| Role | Username | Password | Class |
|---|---|---|---|
| Admin | `hod` | `admin` | all |
| Teacher | `fyt` | `123` | FY |
| Teacher | `syt` | `123` | SY |
| Teacher | `tyt` | `123` | TY |

**Change these passwords before real use.** There is no password-change page yet, so
generate a hash and update the row:

```bash
python -c "from passwords import hash_password; print(hash_password('YourNewStrongPassword'))"
```

```sql
UPDATE teachers SET password = '<paste the hash>' WHERE username = 'tyt';
UPDATE admin    SET password = '<paste the hash>' WHERE username = 'hod';
```

Students create their own accounts on the **Register** page.

---

## 📋 How to use it

1. **Register students:** open *Register*, fill in the form and press *Capture Face & Register*.
   Allow camera access; 20 images are captured, and the face model is retrained automatically.
2. **Teacher starts the class:** log in at *Teacher*, then press **Start Class** on the dashboard.
3. **Students mark attendance:** open *Mark attendance* (`/make_attendance`), choose the class,
   look at the camera and press **Mark Attendance**. If the class has not started, or has
   ended, the page says so and the camera does not open.
4. **Teacher ends the class:** press **End Class** and confirm. The session summary shows
   who was present and absent, and no more attendance can be marked for that session.
5. **Reports:** on the teacher dashboard pick a date range to see the attendance matrix,
   then export it to Excel or CSV, print it, or open the printable report.
6. **Students** log in at *Student* to see their attendance history.

The first time (before any student has registered) the attendance page says
"Face recognition is not ready". It works as soon as the first student registers. You can
also train the model by hand at any time:

```bash
python train_model.py
```

---

## 🧪 Running the tests

```bash
python -m unittest discover tests      # or, if you install pytest: python -m pytest
```

Database integration tests (they create and drop their own `fa_*_test` databases and
touch nothing else) run when you point them at a server:

```bash
# Windows (Command Prompt)
set FA_TEST_DB_PORT=3306
python -m unittest discover tests

# Linux / macOS
FA_TEST_DB_PORT=3306 python -m unittest discover tests
```

---

## 🗂️ Project structure

```
Face_Attendance_System/
├── app.py                  # Flask app: routes, error pages, exports
├── class_sessions.py       # Start/end class, attendance locking (database logic)
├── attendance_report.py    # Date-wise attendance matrix calculations
├── face_engine.py          # Face detection and LBPH recognition
├── train_model.py          # Trains the face model from static/faces
├── validation.py           # Server-side form and date validation
├── passwords.py            # Password hashing
├── db_config.py            # Database connection (settings from .env)
├── wsgi.py                 # Production server (Waitress)
├── face_attendance.sql     # Database schema and demo accounts
├── migrations/             # 001–004 migration scripts and rollbacks
├── templates/              # HTML pages (Jinja2)
├── static/                 # CSS and JavaScript; static/faces holds face images (not in git)
├── trainer/                # Trained face model (generated, not in git)
├── scripts/                # Recognition accuracy tool
├── tests/                  # Automated tests
├── requirements.txt
├── .env.example            # Settings template
└── DEPLOYMENT.md           # Production setup, HTTPS, upgrades, maintenance
```

---

## 🛠️ Troubleshooting

| Problem | Fix |
|---|---|
| `did not find executable at ...python.exe` when running `python app.py` | The virtual environment was made with a Python that has since been removed. Delete the `venv` folder and repeat step 2. |
| "The database is currently unavailable" | MySQL isn't running, or `DB_PORT` / `DB_PASSWORD` in `.env` are wrong. Check XAMPP, and check the port (3306 or 3307). |
| "Class Sessions Not Set Up" | Migration 004 hasn't been applied. Run step 4. |
| "Face recognition is not ready" | No student has registered yet, or the model is out of date. Register a student or run `python train_model.py`. |
| Camera does not start | Open the site as `http://localhost:5000` (not by IP address), allow camera access in the browser, and close other apps using the webcam. |
| "Class Not Started" for students | The teacher has to press **Start Class** first. |
| Logins reset after restarting | Set `SECRET_KEY` in `.env`. |

---

## 🔒 Privacy

Face images are biometric personal data. They are stored in `static/faces/` (never
served by the app, and excluded from git), and the trained model is stored in `trainer/`.
Back them up securely and delete a student's folder when they leave. See
[DEPLOYMENT.md](DEPLOYMENT.md) for production and data-protection notes.

---

## 👤 Author

[Alpha9545](https://github.com/Alpha9545) on GitHub
