from flask import Flask, render_template, request, redirect, url_for, session, send_file, flash, g, abort
import cv2
import os
import secrets
import logging
import shutil
import numpy as np
import uuid
from datetime import datetime, timedelta
from db_config import get_connection as open_connection
from dotenv import load_dotenv
from flask_wtf.csrf import CSRFProtect, CSRFError
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.exceptions import HTTPException
import mysql.connector
import io
import csv
from functools import wraps
from passwords import hash_password, find_matching_account, MIN_PASSWORD_COLUMN_LENGTH
from validation import (clean_registration, clean_registration_fields, clean_login, clean_attendance_filters, clean_date_range,
                        face_folder_for, FACES_DIR, CLASSES)
import class_sessions
from class_sessions import record_attendance
from attendance_report import (build_matrix, page_of_dates, today_summary, NO_CLASS,
                               DATES_PER_PAGE, LOW_ATTENDANCE_THRESHOLD)
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
import face_engine
from train_model import train as train_faces

load_dotenv()

app = Flask(__name__)

# ------------------ Configuration (from environment / .env) ------------------
app.secret_key = os.environ.get('SECRET_KEY')
if not app.secret_key:
    # Safe fallback: random per process, so sessions reset on every restart.
    app.secret_key = secrets.token_hex(32)
    logging.getLogger(__name__).warning(
        'SECRET_KEY is not set; using a random key. Logins will not survive a restart. '
        'Set SECRET_KEY in .env (see .env.example).')

# Session cookie hardening (cookie not readable by JS, not sent on cross-site POSTs)
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# Only send the cookie over HTTPS once the site is served over HTTPS
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('SESSION_COOKIE_SECURE') == '1'

# Behind a reverse proxy (nginx, IIS, Caddy) that terminates HTTPS, trust its
# X-Forwarded-For/-Proto headers so rate limits see real client IPs and HTTPS is detected.
# Only enable when a proxy is really in front, otherwise clients could spoof their IP.
if os.environ.get('TRUST_PROXY') == '1':
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


# ------------------ Security Headers ------------------
@app.after_request
def security_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('Referrer-Policy', 'same-origin')
    # Only this site may use the camera; no microphone or location access at all
    response.headers.setdefault('Permissions-Policy', 'camera=(self), microphone=(), geolocation=()')
    return response


# ------------------ Error Pages ------------------
# Every error is shown with templates/error.html: a clear title, a plain explanation and a
# next step. Technical details (tracebacks, SQL, paths) are only ever logged.
HTTP_ERRORS = {
    400: ('Bad Request', 'The request could not be processed. Please go back, reload the page and try again.',
          'fa-circle-exclamation', 'error'),
    401: ('Sign-in Required', 'You need to sign in to view this page.', 'fa-user-lock', 'warning'),
    403: ('Access Forbidden', 'You do not have permission to view this page.', 'fa-ban', 'error'),
    404: ('Page Not Found', 'The page you are looking for does not exist or has been moved.', 'fa-compass', 'info'),
    405: ('Method Not Allowed', 'This page cannot be used that way. Please use the buttons and forms in the application.',
          'fa-hand', 'warning'),
    408: ('Request Timeout', 'The request took too long. Please check your connection and try again.',
          'fa-clock', 'warning'),
    409: ('Conflict', 'The request conflicts with the current state of the system. Please reload the page and try again.',
          'fa-code-merge', 'warning'),
    413: ('File Too Large', 'The upload was too large. Please reload the page and try again.',
          'fa-file-circle-exclamation', 'warning'),
    429: ('Too Many Requests', 'Too many login attempts or requests from this device. Please wait a few minutes and try again.',
          'fa-gauge-high', 'warning'),
    500: ('Internal Server Error', 'Something went wrong on our side. The problem has been logged; please try again later.',
          'fa-triangle-exclamation', 'error'),
    503: ('Service Unavailable', 'The service is temporarily unavailable. Please try again later.',
          'fa-plug-circle-exclamation', 'error'),
}

# Application-specific states: (status, title, message, icon, tone)
APP_ERRORS = {
    'class_not_started': (409, 'Class Not Started',
                          'Your teacher has not started the class yet. Please wait until the teacher starts the '
                          'session before marking attendance.', 'fa-hourglass-start', 'warning'),
    'class_ended': (409, 'Class Session Ended',
                    'This class session has been closed by your teacher. Attendance marking is no longer available.',
                    'fa-lock', 'locked'),
    'session_not_found': (404, 'Session Not Found',
                          'This class session could not be found. Please choose your class again.',
                          'fa-calendar-xmark', 'info'),
    'unauthorized_class': (403, 'Unauthorized Class Access', 'You are not authorised for this class.',
                           'fa-user-shield', 'error'),
    'invalid_date_range': (400, 'Invalid Date Range', 'Please choose a valid date range.', 'fa-calendar-days', 'warning'),
    'invalid_student': (400, 'Invalid Student Information',
                        'Your student record could not be verified. Please contact your teacher or the administrator.',
                        'fa-id-card', 'error'),
    'invalid_class': (400, 'Invalid Class', 'Please choose your class from the list.', 'fa-users-slash', 'warning'),
    'database_unavailable': (503, 'Database Connection Failed',
                             'The database is currently unavailable. Please try again later or contact the administrator.',
                             'fa-database', 'error'),
    'sessions_unavailable': (503, 'Class Sessions Not Set Up',
                             'Attendance is temporarily unavailable because the database has not been updated for '
                             'class sessions yet. Please contact the administrator.', 'fa-screwdriver-wrench', 'error'),
    'recognition_unavailable': (503, 'Face Recognition Not Ready',
                                'Face recognition is not ready: the recognition model is missing or out of date. '
                                'Please ask the administrator to retrain it.', 'fa-face-meh', 'error'),
    'csrf': (400, 'Form Expired',
             'Your form session expired or the request was not trusted. Please go back, reload the page and try again.',
             'fa-rotate', 'warning'),
}


def action(label, url, icon):
    return {'label': label, 'url': url, 'icon': icon}


def default_actions():
    actions = []
    if 'teacher_username' in session:
        actions.append(action('Back to Dashboard', url_for('teacher_dashboard'), 'fa-gauge-high'))
    elif 'admin_username' in session:
        actions.append(action('Back to Dashboard', url_for('admin_dashboard'), 'fa-gauge-high'))
    actions.append(action('Return Home', url_for('home'), 'fa-house'))
    return actions


def error_page(kind, message=None, title=None, details=None, hint=None, actions=None, status=None):
    """Render the shared error page. `kind` is an HTTP status code or an APP_ERRORS key."""
    if kind in APP_ERRORS:
        code, default_title, default_message, icon, tone = APP_ERRORS[kind]
    else:
        code = kind if kind in HTTP_ERRORS else 500
        default_title, default_message, icon, tone = HTTP_ERRORS[code]
    status = status or code
    return render_template('error.html', status=status, title=title or default_title,
                           message=message or default_message, icon=icon, tone=tone, details=details,
                           hint=hint, actions=actions if actions is not None else default_actions()), status


@app.template_filter('duration')
def format_duration(seconds):
    """Seconds -> '1 h 05 min' / '12 min' / 'less than a minute' (same wording as the live JS timer)."""
    seconds = max(0, int(seconds or 0))
    hours, minutes = seconds // 3600, seconds % 3600 // 60
    if hours:
        return f"{hours} h {minutes:02d} min"
    if minutes:
        return f"{minutes} min"
    return 'less than a minute'


@app.errorhandler(HTTPException)
def handle_http_error(e):
    if e.code not in HTTP_ERRORS:
        return e
    body, status = error_page(e.code)
    response = app.make_response((body, status))
    if 'Allow' in e.get_response().headers:   # 405 must say which methods are allowed
        response.headers['Allow'] = e.get_response().headers['Allow']
    return response


@app.errorhandler(500)
def handle_server_error(e):
    logging.getLogger(__name__).error('Unhandled error: %s', getattr(e, 'original_exception', e))
    return error_page(500)


# ------------------ CSRF Protection ------------------
csrf = CSRFProtect(app)


@app.errorhandler(CSRFError)
def handle_csrf_error(e):
    return error_page('csrf')


# ------------------ Login Rate Limiting ------------------
limiter = Limiter(get_remote_address, app=app, storage_uri=os.environ.get('RATELIMIT_STORAGE_URI', 'memory://'))


def login_account_key():
    # Per account per IP, so a whole class sharing one lab IP is not locked out together
    account = request.form.get('username') or request.form.get('rollno') or ''
    return f"{get_remote_address()}:{account.strip().lower()}"


# Brute force on one account: 5 attempts/minute, 20/hour. Spraying from one IP: 60/minute.
login_limits = [
    limiter.limit('5 per minute;20 per hour', key_func=login_account_key, methods=['POST']),
    limiter.limit('60 per minute', methods=['POST']),
]


def rate_limit_login(view):
    for limit in login_limits:
        view = limit(view)
    return view


@app.errorhandler(429)
def handle_rate_limit(e):
    return error_page(429)


# ------------------ Database Connection ------------------
def get_connection():
    """One connection per request, closed automatically at the end of the request
    even if the view raises (views may still close it themselves)."""
    conn = g.get('db_conn')
    if conn is None or not conn.is_connected():
        conn = open_connection()
        g.db_conn = conn
    return conn


@app.teardown_appcontext
def close_connection(exc):
    conn = g.pop('db_conn', None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


@app.errorhandler(mysql.connector.Error)
def handle_db_error(e):
    logging.getLogger(__name__).exception('Database error')
    return error_page('database_unavailable')


@app.errorhandler(class_sessions.SessionsUnavailable)
def handle_sessions_unavailable(e):
    logging.getLogger(__name__).warning('Class sessions unavailable (apply migration 004): %s', e)
    return error_page('sessions_unavailable')


# ------------------ Admin Access Control ------------------
def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if 'admin_username' not in session:
            return redirect(url_for('admin_login'))
        response = app.make_response(view(*args, **kwargs))
        # Stop the browser caching admin data (back button after logout)
        response.headers['Cache-Control'] = 'no-store'
        return response
    return wrapped

# ------------------ Keep face images private ------------------
# Face images live under static/faces, which Flask would serve to anyone. Refuse them in
# the static file handler itself (normalised and case-insensitive, since Windows paths are).
_serve_static = app.view_functions['static']


def static_without_faces(filename):
    parts = os.path.normpath(filename).replace('\\', '/').lower().strip('/').split('/')
    if parts and parts[0] in ('faces', '..'):
        abort(404)
    return _serve_static(filename=filename)  # Flask's static view only accepts keywords


app.view_functions['static'] = static_without_faces


@app.route('/')
def home():
    return render_template('welcome.html')

ER_DUP_ENTRY = 1062  # MySQL/MariaDB duplicate key error
# Attendance is recorded by class_sessions.record_attendance (imported above): only into an
# ACTIVE session of the student's own class, once per session.


# ------------------ Face Frames (captured in the browser, posted with the form) ------------------
REQUIRED_SAMPLES = 20           # frames the registration page captures
MIN_SAMPLES = 10                # fewer usable samples than this -> registration is refused
ATTENDANCE_FRAMES = 10          # frames the attendance page captures
MAX_UPLOAD_FRAMES = 30          # hard cap per request
MAX_FRAME_BYTES = 2 * 1024 * 1024
MIN_FRAME_SIDE, MAX_FRAME_SIDE = 120, 2000

app.config.setdefault('FACES_DIR', FACES_DIR)
app.config.setdefault('TRAINER_DIR', face_engine.TRAINER_DIR)
app.config.setdefault('FACE_STAGING_DIR', os.path.join('instance', 'face_staging'))
app.config.setdefault('FACE_ARCHIVE_DIR', os.path.join('instance', 'face_archive'))
# Whole request limit (Flask answers 413 above this); 30 webcam JPEGs are ~1-3 MB.
# Assigned, not setdefault: Flask predefines this key as None (= unlimited).
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024

FRAME_PROBLEMS = {
    'no_frames': 'No camera images were received. Please allow camera access in your browser and try again.',
    'too_many_frames': 'Too many images were sent. Please reload the page and try again.',
    'invalid_image': 'The camera images could not be read. Please reload the page and try again.',
    'no_face': 'No face was detected. Look straight at the camera in good light and try again.',
    'multiple_faces': 'More than one face was detected. Please make sure only you are in front of the camera.',
    'not_recognized': 'Your face was not recognised. Please try again; if you are a new student, register first.',
}


class FrameError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def decode_frames(files):
    """Decode uploaded JPEG/PNG frames into OpenCV images, rejecting anything else.
    The browser's claimed content type is ignored; only a successful decode counts."""
    files = [f for f in files if f and f.filename]
    if not files:
        raise FrameError('no_frames')
    if len(files) > MAX_UPLOAD_FRAMES:
        raise FrameError('too_many_frames')
    frames = []
    for f in files:
        data = f.read(MAX_FRAME_BYTES + 1)
        if not data or len(data) > MAX_FRAME_BYTES:
            raise FrameError('invalid_image')
        img = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            raise FrameError('invalid_image')
        h, w = img.shape[:2]
        if not (MIN_FRAME_SIDE <= w <= MAX_FRAME_SIDE and MIN_FRAME_SIDE <= h <= MAX_FRAME_SIDE):
            raise FrameError('invalid_image')
        frames.append(img)
    return frames


def faces_from_frames(frames):
    """One face crop per frame that shows exactly one face.
    Returns (crops, None) or ([], 'no_face' | 'multiple_faces')."""
    crops, problems = [], []
    for frame in frames:
        crop, problem = face_engine.crop_single_face(frame)
        if crop is not None:
            crops.append(crop)
        else:
            problems.append(problem)
    if crops:
        return crops, None
    return [], ('multiple_faces' if 'multiple_faces' in problems else 'no_face')


def identify_from_frames(model, frames):
    """Return (rollno, None) when enough frames agree on one registered person,
    else (None, 'no_face' | 'multiple_faces' | 'not_recognized')."""
    crops, problem = faces_from_frames(frames)
    if problem:
        return None, problem
    rollno = face_engine.decide_identity([model.predict(c) for c in crops])
    return (rollno, None) if rollno else (None, 'not_recognized')


@app.errorhandler(413)
def handle_too_large(e):
    return error_page(413)


def recognition_unavailable(reason):
    app.logger.warning('Face recognition unavailable: %s', reason)
    return error_page('recognition_unavailable')


def attendance_page(class_session, problem=None, status=200):
    """Camera page for an ACTIVE class session (the session travels with the posted frames)."""
    return render_template('mark_attendance.html', step='camera', frame_count=ATTENDANCE_FRAMES,
                           class_session=class_session,
                           message=FRAME_PROBLEMS.get(problem),
                           message_type='warning' if problem in ('no_face', 'multiple_faces') else 'danger',
                           show_register=problem == 'not_recognized'), status


def choose_class_actions(class_name=None):
    actions = []
    if class_name:
        actions.append(action('Check Again', url_for('make_attendance', class_name=class_name), 'fa-rotate-right'))
    actions.append(action('Choose Class', url_for('make_attendance'), 'fa-users'))
    actions.append(action('Return Home', url_for('home'), 'fa-house'))
    return actions


def class_closed_page(state, class_name, class_session=None):
    """Attendance is not possible: the class has not started, or its session has ended."""
    if state == 'ended':
        details = [('Class', class_name)]
        if class_session and class_session.get('ended_at'):
            details.append(('Session ended', class_session['ended_at'].strftime('%d-%m-%Y %H:%M')))
        if class_session and class_session.get('ended_by'):
            role, _, who = class_session['ended_by'].partition(':')
            # Teachers are named (students see the name on the camera page anyway); admins are not
            details.append(('Ended by', who if role == 'teacher' and who else 'Administrator'))
        return error_page('class_ended', details=details, actions=choose_class_actions(class_name))
    return error_page('class_not_started', details=[('Class', class_name)],
                      hint='This page does not open the camera until the class is active.',
                      actions=choose_class_actions(class_name))


# Flow: choose class (GET, no DB) -> GET ?class_name=X: the server checks that class X has
# an ACTIVE session and only then serves the camera page -> POST frames + session id: the
# session is checked again, the face identified, the student's class verified, and the
# attendance written under a lock on the session row (class_sessions.record_attendance).
# Attendance can never be marked by simply following a link (POST + CSRF token).
@app.route('/make_attendance', methods=['GET', 'POST'])
@limiter.limit('30 per minute', methods=['POST'])
def make_attendance():
    try:
        model = face_engine.load_model(app.config['TRAINER_DIR'])
    except face_engine.ModelUnavailable as e:
        return recognition_unavailable(e)

    if request.method == 'GET':
        class_name = request.args.get('class_name')
        if class_name is None:
            return render_template('mark_attendance.html', step='choose', classes=CLASSES)
        if class_name not in CLASSES:
            return error_page('invalid_class', actions=choose_class_actions())
        conn = get_connection()
        cursor = conn.cursor(dictionary=True, buffered=True)
        state, class_session = class_sessions.attendance_state(cursor, class_name, datetime.now())
        cursor.close()
        conn.close()
        if state != 'active':
            return class_closed_page(state, class_name, class_session)
        return attendance_page(class_session)

    # ---- POST: validate the session fields before any expensive work ----
    class_name = request.form.get('class_name', '')
    session_id = request.form.get('session_id', '')
    if class_name not in CLASSES or not session_id.isdigit() or len(session_id) > 10:
        return error_page('session_not_found', status=400,
                          message='This attendance page is out of date. Please choose your class again.',
                          actions=choose_class_actions())

    conn = get_connection()
    cursor = conn.cursor(dictionary=True, buffered=True)
    class_session = class_sessions.get_session(cursor, int(session_id))
    if not class_session:
        cursor.close()
        return error_page('session_not_found', actions=choose_class_actions())
    if class_session['class_name'] != class_name:
        cursor.close()
        return error_page('unauthorized_class', message='This attendance page does not belong to the selected class.',
                          actions=choose_class_actions())
    if class_session['status'] != class_sessions.ACTIVE:
        cursor.close()
        return class_closed_page('ended', class_name, class_session)

    try:
        frames = decode_frames(request.files.getlist('frames'))
    except FrameError as e:
        cursor.close()
        return attendance_page(class_session, e.code, 400)

    rollno, problem = identify_from_frames(model, frames)
    if problem:
        cursor.close()
        return attendance_page(class_session, problem, 200 if problem == 'not_recognized' else 422)

    cursor.execute("SELECT * FROM students WHERE rollno = %s", (rollno,))
    student = cursor.fetchone()
    cursor.close()
    if not student:
        # Recognised by the model but no student record (e.g. student deleted): treat as unknown
        return attendance_page(class_session, 'not_recognized')
    if student.get('class_name') not in CLASSES:
        return error_page('invalid_student', actions=choose_class_actions())
    if student['class_name'] != class_session['class_name']:
        return error_page('unauthorized_class',
                          message=f"This session is for class {class_session['class_name']}. You are not "
                                  "registered in this class, so attendance cannot be marked here.",
                          actions=choose_class_actions())

    now = datetime.now()
    outcome = record_attendance(conn, student, class_session['id'], now)
    conn.close()

    if outcome == 'already':
        # (No flash here: this page states it already, and a flash would resurface later.)
        return render_template('attendance_already.html', name=student['name'], rollno=student['rollno'],
                               class_name=student['class_name'], date=now.date())
    if outcome == 'marked':
        return render_template('attendance_success.html', name=student['name'], rollno=student['rollno'],
                               class_name=student['class_name'], date=now.date(), time=now.strftime("%H:%M:%S"))
    if outcome == 'session_ended':
        # The teacher ended the class while this student's frames were being processed
        cursor = get_connection().cursor(dictionary=True, buffered=True)
        ended = class_sessions.get_session(cursor, class_session['id'])
        cursor.close()
        return class_closed_page('ended', class_name, ended)
    if outcome == 'wrong_class':
        return error_page('unauthorized_class', actions=choose_class_actions())
    if outcome == 'session_not_started':
        return class_closed_page('not_started', class_name)
    return error_page('session_not_found', actions=choose_class_actions())

def password_column_ready(cursor):
    cursor.execute("""
        SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'students' AND COLUMN_NAME = 'password'
    """)
    row = cursor.fetchone()
    return bool(row) and (row[0] or 0) >= MIN_PASSWORD_COLUMN_LENGTH


def is_face_already_registered(crops):
    """Return the roll number of an existing student with this face, else None.
    Uses the trained model (no retraining per registration). With no usable model
    (e.g. the very first student) there is nothing to compare against."""
    try:
        model = face_engine.load_model(app.config['TRAINER_DIR'])
    except face_engine.ModelUnavailable as e:
        app.logger.warning('Duplicate-face check skipped: %s', e)
        return None
    return face_engine.find_registered_face(model, crops)


def complete_registration(conn, data, crops):
    """Store a new student and their face images together, or neither.

    Images are written to a private staging folder first; the student row is inserted,
    the folder is moved into place, and only then is the transaction committed. Any
    failure undoes both, so no student exists without face images (or vice versa).
    Returns 'ok', 'too_few_samples', 'face_exists:<rollno>' or 'duplicate'.
    """
    crops = face_engine.consistent_samples(crops)
    if len(crops) < MIN_SAMPLES:
        return 'too_few_samples'
    existing = is_face_already_registered(crops)
    if existing:
        return f'face_exists:{existing}'

    staging = os.path.join(app.config['FACE_STAGING_DIR'], f"{data['rollno']}-{uuid.uuid4().hex}")
    os.makedirs(staging)
    final = face_folder_for(data['rollno'], app.config['FACES_DIR'])
    moved = False
    cursor = conn.cursor()
    try:
        for i, crop in enumerate(crops, start=1):
            if not cv2.imwrite(os.path.join(staging, f"{i}.jpg"), crop):
                raise OSError(f'could not write face image {i}')
        try:
            cursor.execute("""
                INSERT INTO students (rollno, student_id, name, class_name, password, image_path)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (data['rollno'], data['student_id'], data['name'], data['class_name'],
                  hash_password(data['password']), final))
        except mysql.connector.IntegrityError as e:
            if e.errno == ER_DUP_ENTRY:
                conn.rollback()
                return 'duplicate'
            raise
        if os.path.exists(final):
            # Leftover images from an earlier, deleted registration: keep them, out of the way
            archive = os.path.join(app.config['FACE_ARCHIVE_DIR'],
                                   f"{data['rollno']}-{datetime.now():%Y%m%d%H%M%S}")
            os.makedirs(app.config['FACE_ARCHIVE_DIR'], exist_ok=True)
            shutil.move(final, archive)
            app.logger.warning('Archived old face folder %s to %s', final, archive)
        os.replace(staging, final)
        moved = True
        conn.commit()
        return 'ok'
    except Exception:
        conn.rollback()
        if moved:
            shutil.rmtree(final, ignore_errors=True)
        raise
    finally:
        cursor.close()
        shutil.rmtree(staging, ignore_errors=True)


def retrain_model():
    try:
        train_faces(app.config['FACES_DIR'], app.config['TRAINER_DIR'], log=app.logger.warning)
        return True
    except Exception:
        app.logger.exception('Retraining the face model failed')
        return False



def registration_crops(files):
    """Decode the uploaded registration frames and crop the face from each.
    Returns (crops, None) or ([], problem code from FRAME_PROBLEMS)."""
    try:
        frames = decode_frames(files)
    except FrameError as e:
        return [], e.code
    return faces_from_frames(frames)


@app.route('/register', methods=['GET', 'POST'])
@limiter.limit('10 per minute', methods=['POST'])
def register():
    if request.method == 'POST':
        # Validate data on the server (browser checks can be bypassed)
        data, field_errors = clean_registration_fields(request.form)
        if field_errors:
            # Shown next to each field after the redirect; valid values are kept (never passwords)
            flash('Please correct the highlighted fields and try again.', 'danger')
            session['register_form'] = {k: data[k][:100] for k in ('rollno', 'student_id', 'name', 'class_name')}
            session['register_errors'] = field_errors
            return redirect(url_for('register'))
        rollno = data['rollno']
        student_id = data['student_id']
        name = data['name']
        class_name = data['class_name']

        # Face images captured by the browser, checked before touching the database
        crops, problem = registration_crops(request.files.getlist('frames'))
        if problem:
            return render_template('student_exists_face.html', rollno=rollno,
                                   message=FRAME_PROBLEMS[problem]), 422

        # Database connection
        conn = get_connection()
        cursor = conn.cursor()

        # Refuse to store a password hash the column would silently truncate
        if not password_column_ready(cursor):
            cursor.close()
            conn.close()
            flash('Registration is temporarily unavailable: the database needs the password migration '
                  '(migrations/001_widen_password_columns.sql). Please contact the administrator.', 'danger')
            return redirect(url_for('register'))

        # Check if student_id already exists
        cursor.execute("SELECT * FROM students WHERE student_id = %s", (student_id,))
        if cursor.fetchone():
            cursor.close()
            conn.close()
            return render_template('student_exists.html', rollno=rollno, student_id=student_id,
                                   message=f"A student with ID {student_id} is already registered.")

        # Check if roll number already exists
        cursor.execute("SELECT * FROM students WHERE rollno = %s", (rollno,))
        if cursor.fetchone():
            cursor.close()
            conn.close()
            return render_template('student_exists.html', rollno=rollno,
                                   message=f"A student with Roll No {rollno} is already registered.")

        cursor.close()

        # Store student + images together, or nothing. Someone may have registered the same
        # roll number/ID since the checks above: the UNIQUE keys (migration 003) reject
        # that, and we show the same "already registered" page.
        outcome = complete_registration(conn, data, crops)
        conn.close()
        if outcome == 'too_few_samples':
            return render_template('student_exists_face.html', rollno=rollno,
                                   message=f"Not enough clear face images were captured (need {MIN_SAMPLES}). "
                                           "Please make sure only you are in front of the camera, in good light, and try again.")
        if outcome.startswith('face_exists:'):
            return render_template('student_exists.html', rollno=rollno, message="This face is already registered.")
        if outcome == 'duplicate':
            return render_template('student_exists.html', rollno=rollno, student_id=student_id,
                                   message=f"A student with Roll No {rollno} or ID {student_id} is already registered.")

        training_ok = retrain_model()

        return render_template('Registration_Success.html', name=name, student_id=student_id, rollno=rollno,
                               class_name=class_name, training_ok=training_ok)

    return render_template('register.html', frame_count=REQUIRED_SAMPLES,
                           form=session.pop('register_form', {}), field_errors=session.pop('register_errors', {}))



def student_attendance_stats(cursor, class_name, records):
    """Attendance rate = days present / days the class took attendance, counted from the
    student's first recorded day (so students who joined late are not penalised).
    Duplicate rows for one day count once."""
    present_dates = {r['date'] for r in records}
    if not present_dates:
        return {'present_days': 0, 'class_days': 0, 'attendance_rate': 0.0}
    cursor.execute("""
        SELECT COUNT(DISTINCT a.date) AS class_days
        FROM attendance a
        JOIN students s ON a.rollno = s.rollno
        WHERE s.class_name = %s AND a.date >= %s
    """, (class_name, min(present_dates)))
    class_days = max(cursor.fetchone()['class_days'], len(present_dates))
    return {'present_days': len(present_dates), 'class_days': class_days,
            'attendance_rate': round(100 * len(present_dates) / class_days, 1)}


def login_failed(template, message, account, status=401):
    """Show the login form again with the error and the account name kept (never the password).
    401 for every role, so failed logins look the same to clients and monitoring."""
    return render_template(template, error=message, account=(account or '').strip()[:100]), status


# ------------------ Student Login Route ------------------
@app.route('/student', methods=['GET', 'POST'])
@rate_limit_login
def student_login():
    if request.method == 'POST':
        credentials = clean_login(request.form, 'rollno')
        if credentials is None:
            return login_failed('student_login.html', 'Invalid Roll No or Password', request.form.get('rollno'))
        rollno, password = credentials

        conn = get_connection()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT * FROM students WHERE rollno = %s", (rollno,))
        student = find_matching_account(cursor.fetchall(), password)

        if student:
            cursor.execute("SELECT date, time FROM attendance WHERE rollno = %s ORDER BY date DESC, time DESC", (rollno,))
            records = cursor.fetchall()
            stats = student_attendance_stats(cursor, student['class_name'], records)
            cursor.close()
            conn.close()
            return render_template("student_attendance.html", name=student['name'], rollno=rollno, student_id=student['student_id'], records=records, class_name=student['class_name'], **stats)
        else:
            cursor.close()
            conn.close()
            return login_failed('student_login.html', 'Invalid Roll No or Password', rollno)

    return render_template("student_login.html")


# ------------------ Teacher Route ------------------
@app.route('/teacher', methods=['GET', 'POST'])
@rate_limit_login
def teacher_login():
    if request.method == 'POST':
        credentials = clean_login(request.form, 'username')
        if credentials is None:
            return login_failed('teacher_login.html', 'Invalid credentials', request.form.get('username'))
        username, password = credentials
        conn = get_connection()
        cursor = conn.cursor(dictionary=True)

        # Authenticate teacher
        cursor.execute("SELECT * FROM teachers WHERE username=%s", (username,))
        teacher = find_matching_account(cursor.fetchall(), password)

        if teacher:
            # Start a fresh session so no earlier session state (e.g. admin) carries over
            session.clear()
            session['teacher_username'] = username
            session['teacher_class'] = teacher['class_name']
            session['teacher_id'] = teacher.get('id')
            cursor.close()
            conn.close()
            return redirect(url_for('teacher_dashboard'))

        cursor.close()
        conn.close()
        return login_failed('teacher_login.html', 'Invalid credentials', username)

    return render_template('teacher_login.html')


# ------------------ Teacher Access Control ------------------
def teacher_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if 'teacher_username' not in session:
            return redirect(url_for('teacher_login'))
        response = app.make_response(view(*args, **kwargs))
        # Stop the browser caching class attendance (back button after logout)
        response.headers['Cache-Control'] = 'no-store'
        return response
    return wrapped


# The class always comes from the teacher's session, never from the request, so a teacher
# only ever sees their own class. Attendance belongs to a class through the students
# table (the same join every other page uses).
def class_students(cursor, class_name):
    cursor.execute("SELECT rollno, name FROM students WHERE class_name = %s ORDER BY rollno + 0, rollno",
                   (class_name,))
    return cursor.fetchall()


def class_present_pairs(cursor, class_name, start, end):
    """(rollno, date) of every student of the class who attended on a day in start..end.
    DISTINCT: several rows for one student on one day (possible before migration 003)
    count once. One query for the whole range, never one per student or per date."""
    cursor.execute("""
        SELECT DISTINCT a.rollno, a.date
        FROM attendance a
        JOIN students s ON a.rollno = s.rollno
        WHERE s.class_name = %s AND a.date BETWEEN %s AND %s
    """, (class_name, start, end))
    return [(row['rollno'], row['date']) for row in cursor.fetchall()]


def load_class_matrix(class_name, start, end):
    conn = get_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        students = class_students(cursor, class_name)
        pairs = class_present_pairs(cursor, class_name, start, end)
        held = class_sessions.session_dates(cursor, class_name, start, end)
    finally:
        cursor.close()
    return build_matrix(students, pairs, start, end, extra_class_days=held)


def selected_range_or_error():
    """Date range of an export/report request: (selection, None) or (None, 400 response)."""
    selection = clean_date_range(request.args, datetime.now().date())
    if selection['error']:
        return None, error_page('invalid_date_range', message=selection['error'])
    return selection, None


@app.route('/teacher_dashboard')
@teacher_required
def teacher_dashboard():
    username = session['teacher_username']
    class_name = session['teacher_class']
    # The app's date (the same clock that records attendance), never the database's
    today = datetime.now().date()
    selection = clean_date_range(request.args, today)
    start, end = selection['start'], selection['end']

    conn = get_connection()
    cursor = conn.cursor(dictionary=True)
    students = class_students(cursor, class_name)
    pairs = class_present_pairs(cursor, class_name, start, end)
    # Today's distinct present students (plain date comparison, so the index is used)
    today_pairs = pairs if start <= today <= end else class_present_pairs(cursor, class_name, today, today)
    present_today = len({rollno for rollno, day in today_pairs if day == today})

    # Check-in log with exact times, for the same range
    cursor.execute("""
        SELECT a.rollno, s.name, a.date, a.time
        FROM attendance a
        JOIN students s ON a.rollno = s.rollno
        WHERE s.class_name = %s AND a.date BETWEEN %s AND %s
        ORDER BY a.date DESC, a.time DESC
    """, (class_name, start, end))
    records = cursor.fetchall()

    # Class session panel (works without migration 004: it then explains what is missing)
    held = class_sessions.session_dates(cursor, class_name, start, end)
    sessions_ready, active, live, recent = True, None, None, []
    try:
        active = class_sessions.active_session(cursor, class_name)
        if active:
            live = class_sessions.session_summary(cursor, active, datetime.now())
        recent = class_sessions.recent_sessions(cursor, class_name)
    except class_sessions.SessionsUnavailable:
        sessions_ready = False
    teacher_id = logged_in_teacher_id(cursor)
    cursor.close()
    conn.close()

    matrix = build_matrix(students, pairs, start, end, extra_class_days=held)
    first, last, page, pages = page_of_dates(len(matrix['dates']), request.args.get('page'))

    return render_template('teacher_dashboard.html',
                           username=username,
                           class_name=class_name,
                           today=today,
                           selection=selection,
                           range_args={'start': start.isoformat(), 'end': end.isoformat()},
                           students=students,
                           records=records,
                           matrix=matrix,
                           today_stats=today_summary(len(students), present_today),
                           page_first=first, page_last=last, page=page, pages=pages,
                           low_threshold=LOW_ATTENDANCE_THRESHOLD,
                           sessions_ready=sessions_ready, active_session=active, live=live,
                           recent_sessions=recent, owns_active=bool(active) and active['teacher_id'] == teacher_id,
                           now=datetime.now())


def logged_in_teacher_id(cursor):
    """The teacher's id (stored at login; looked up once for logins from before it was stored)."""
    if session.get('teacher_id') is None:
        cursor.execute("SELECT id FROM teachers WHERE username = %s", (session['teacher_username'],))
        row = cursor.fetchone()
        session['teacher_id'] = row.get('id') if row else None
    return session['teacher_id']


def load_teacher(cursor):
    """The logged-in teacher's row from the database: the authority on which class they may manage."""
    cursor.execute("SELECT id, username, class_name FROM teachers WHERE username = %s",
                   (session['teacher_username'],))
    return cursor.fetchone()


# ------------------ Class Sessions (teacher) ------------------
@app.route('/teacher/class/start', methods=['POST'])
@teacher_required
def teacher_start_class():
    conn = get_connection()
    cursor = conn.cursor(dictionary=True, buffered=True)
    teacher = load_teacher(cursor)
    cursor.close()
    if not teacher:
        session.clear()
        return redirect(url_for('teacher_login'))
    requested = request.form.get('class_name', '')
    if requested not in CLASSES or requested != teacher['class_name'] or requested != session.get('teacher_class'):
        return error_page('unauthorized_class',
                          message='You can only start a class you are assigned to. If your class assignment '
                                  'changed, please log out and log in again.')
    class_session, problem = class_sessions.start_session(conn, teacher['id'], teacher['class_name'], datetime.now())
    if problem == 'already_active':
        flash(f"A class session is already active for class {teacher['class_name']} "
              f"(started by {class_session['teacher_name'] or 'another teacher'} at "
              f"{class_session['started_at']:%H:%M}).", 'warning')
    else:
        session['teacher_id'] = teacher['id']
        flash(f"Class started successfully. Students of class {teacher['class_name']} can now mark attendance.",
              'success')
    return redirect(url_for('teacher_dashboard') + '#session')


@app.route('/teacher/class/<int:session_id>/end', methods=['POST'])
@teacher_required
def teacher_end_class(session_id):
    conn = get_connection()
    cursor = conn.cursor(dictionary=True, buffered=True)
    teacher = load_teacher(cursor)
    cursor.close()
    if not teacher:
        session.clear()
        return redirect(url_for('teacher_login'))
    class_session, problem = class_sessions.end_session(conn, session_id, datetime.now(),
                                                        f"teacher:{teacher['username']}", teacher_id=teacher['id'])
    if problem == 'not_found':
        return error_page('session_not_found', message='This class session could not be found.')
    if problem == 'not_owner':
        return error_page('unauthorized_class',
                          message='This class session was started by another teacher. Only that teacher or an '
                                  'administrator can end it.')
    if problem == 'already_ended':
        flash('This class session has already ended.', 'info')
    else:
        flash('Class ended successfully. Attendance for this session is now locked.', 'success')
    return redirect(url_for('teacher_session_summary', session_id=session_id))


@app.route('/teacher/sessions/<int:session_id>')
@teacher_required
def teacher_session_summary(session_id):
    conn = get_connection()
    cursor = conn.cursor(dictionary=True, buffered=True)
    class_session = class_sessions.get_session(cursor, session_id)
    if not class_session:
        cursor.close()
        return error_page('session_not_found', message='This class session could not be found.')
    if class_session['class_name'] != session['teacher_class']:
        cursor.close()
        return error_page('unauthorized_class', message='This class session belongs to another class.')
    now = datetime.now()
    summary = class_sessions.session_summary(cursor, class_session, now)
    teacher_id = logged_in_teacher_id(cursor)
    cursor.close()
    conn.close()
    return render_template('session_summary.html', username=session['teacher_username'],
                           class_session=class_session, summary=summary, now=now,
                           can_end=class_session['status'] == class_sessions.ACTIVE
                           and class_session['teacher_id'] == teacher_id)


# ------------------ Teacher Exports ------------------
@app.route('/teacher/export/students')
@teacher_required
def teacher_export_students():
    class_name = session['teacher_class']
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT rollno, name, student_id FROM students WHERE class_name = %s ORDER BY rollno + 0",
                   (class_name,))
    rows = cursor.fetchall()
    cursor.close()
    conn.close()
    return csv_response(['Roll No', 'Name', 'Student ID'], rows, f'students_{class_name}.csv')


@app.route('/teacher/export/attendance')
@teacher_required
def teacher_export_attendance():
    """Raw check-in log: everything, ?filter=today, or ?start=&end= (validated)."""
    class_name = session['teacher_class']
    today_only = request.args.get('filter') == 'today'
    query = """
        SELECT a.rollno, s.name, a.date, a.time
        FROM attendance a
        JOIN students s ON a.rollno = s.rollno
        WHERE s.class_name = %s
    """
    params = [class_name]
    suffix = ''
    if today_only:
        query += " AND a.date = %s"
        params.append(datetime.now().date())
        suffix = f"_{datetime.now():%Y-%m-%d}"
    elif request.args.get('start') or request.args.get('end'):
        selection, error = selected_range_or_error()
        if error:
            return error
        query += " AND a.date BETWEEN %s AND %s"
        params += [selection['start'], selection['end']]
        suffix = f"_{selection['start']}_to_{selection['end']}"
    query += " ORDER BY a.date DESC, a.time DESC"
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(query, tuple(params))
    rows = cursor.fetchall()
    cursor.close()
    conn.close()
    return csv_response(['Roll No', 'Name', 'Date', 'Time'], rows, f'attendance_{class_name}{suffix}.csv')


def matrix_table(matrix):
    """Header and rows of the attendance matrix for CSV/Excel. Days without a class are blank."""
    header = (['Roll No', 'Student Name'] + [d.isoformat() for d in matrix['dates']]
              + ['Total Present', 'Total Absent', 'Attendance %'])
    rows = [[r['rollno'], r['name']] + ['' if s == NO_CLASS else s for s in r['statuses']]
            + [r['present'], r['absent'], '' if r['percentage'] is None else r['percentage']]
            for r in matrix['rows']]
    return header, rows


def matrix_filename(class_name, selection, extension):
    return f"attendance_matrix_{class_name}_{selection['start']}_to_{selection['end']}.{extension}"


@app.route('/teacher/export/matrix.csv')
@teacher_required
def teacher_export_matrix_csv():
    selection, error = selected_range_or_error()
    if error:
        return error
    class_name = session['teacher_class']
    header, rows = matrix_table(load_class_matrix(class_name, selection['start'], selection['end']))
    return csv_response(header, rows, matrix_filename(class_name, selection, 'csv'))


XLSX_STATUS_FILLS = {'P': 'C8EBD3', 'A': 'F8CFCB', '': 'E5E7EB'}


def xlsx_response(class_name, selection, matrix, filename):
    header, rows = matrix_table(matrix)
    summary = matrix['summary']
    wb = Workbook()
    ws = wb.active
    ws.title = 'Attendance'
    ws.append(['Attendance Matrix'])
    ws.append(['Class', class_name])
    ws.append(['Date range', f"{selection['start']:%d-%m-%Y} to {selection['end']:%d-%m-%Y}"])
    ws.append(['Class days', summary['class_days']])
    ws.append(['Average attendance %', '' if summary['average'] is None else summary['average']])
    ws.append([])
    ws['A1'].font = Font(bold=True, size=14)

    header_row = ws.max_row + 1
    ws.append(header)
    for cell in ws[header_row]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill('solid', fgColor='DDE3EA')
        cell.alignment = Alignment(horizontal='center')
    first_status_col, last_status_col = 3, 2 + len(matrix['dates'])
    for row in rows:
        ws.append(row)
        for col in range(first_status_col, last_status_col + 1):
            cell = ws.cell(ws.max_row, col)
            cell.fill = PatternFill('solid', fgColor=XLSX_STATUS_FILLS[cell.value or ''])
            cell.alignment = Alignment(horizontal='center')
    # Text stays text: a stored name such as "=HYPERLINK(...)" must never become a formula
    for sheet_row in ws.iter_rows():
        for cell in sheet_row:
            if isinstance(cell.value, str):
                cell.data_type = 's'

    ws.freeze_panes = ws.cell(header_row + 1, first_status_col)
    ws.column_dimensions['A'].width = 10
    ws.column_dimensions['B'].width = 28
    for col in range(first_status_col, last_status_col + 4):
        ws.column_dimensions[get_column_letter(col)].width = 11 if col <= last_status_col else 14
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name=filename,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/teacher/export/matrix.xlsx')
@teacher_required
def teacher_export_matrix_xlsx():
    selection, error = selected_range_or_error()
    if error:
        return error
    class_name = session['teacher_class']
    matrix = load_class_matrix(class_name, selection['start'], selection['end'])
    return xlsx_response(class_name, selection, matrix, matrix_filename(class_name, selection, 'xlsx'))


@app.route('/teacher/report')
@teacher_required
def teacher_report():
    """Printable attendance report: the whole range, split into blocks of dates."""
    selection, error = selected_range_or_error()
    if error:
        return error
    class_name = session['teacher_class']
    matrix = load_class_matrix(class_name, selection['start'], selection['end'])
    blocks = [(i, min(i + DATES_PER_PAGE, len(matrix['dates'])))
              for i in range(0, len(matrix['dates']), DATES_PER_PAGE)]
    return render_template('teacher_report.html', username=session['teacher_username'],
                           class_name=class_name, selection=selection, matrix=matrix, blocks=blocks,
                           generated=datetime.now(), low_threshold=LOW_ATTENDANCE_THRESHOLD)


# ------------------ Admin Route ------------------
@app.route('/admin', methods=['GET', 'POST'])
@rate_limit_login
def admin_login():
    if request.method == 'POST':
        credentials = clean_login(request.form, 'username')
        if credentials is None:
            return login_failed('admin_login.html', 'Invalid credentials', request.form.get('username'))
        username, password = credentials
        conn = get_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM admin WHERE username=%s", (username,))
        admin = find_matching_account(cursor.fetchall(), password)
        cursor.close()
        conn.close()
        if admin:
            # Start a fresh session so no earlier session state carries over
            session.clear()
            session['admin_username'] = admin['username']
            return redirect(url_for('admin_dashboard'))
        return login_failed('admin_login.html', 'Invalid credentials', username)
    return render_template('admin_login.html')


@app.route('/admin/dashboard')
@admin_required
def admin_dashboard():
    class_name, date = clean_attendance_filters(request.args)

    conn = get_connection()
    cursor = conn.cursor(dictionary=True)

    query = """
        SELECT a.rollno, s.name, s.class_name, a.date, a.time
        FROM attendance a
        JOIN students s ON a.rollno = s.rollno
        WHERE 1=1
    """
    values = []

    if class_name:
        query += " AND s.class_name = %s"
        values.append(class_name)
    if date:
        query += " AND a.date = %s"
        values.append(date)

    query += " ORDER BY a.date DESC, a.time DESC"
    cursor.execute(query, tuple(values))
    records = cursor.fetchall()

    cursor.execute("SELECT COUNT(*) AS total_students FROM students")
    result = cursor.fetchone()
    total = result['total_students']

    cursor.execute("SELECT COUNT(*) AS total_teachers FROM teachers")
    res = cursor.fetchone()
    total_t = res['total_teachers']

    # Today's count
    # Distinct registered students present today (duplicates and orphan rows excluded,
    # so "absent" below can never go negative)
    cursor.execute("""
        SELECT COUNT(DISTINCT a.rollno) AS count
        FROM attendance a
        JOIN students s ON a.rollno = s.rollno
        WHERE a.date = %s
    """, (datetime.now().date(),))
    count = cursor.fetchone()['count']

    # Count for pie (count is distinct registered students, so this cannot go negative;
    # max() is a guard in case students are deleted mid-day)
    absent = max(total - count, 0)


    # Count for Chart
    cursor.execute("SELECT s.class_name, COUNT(*) as total FROM attendance a JOIN students s ON a.rollno = s.rollno GROUP BY s.class_name")
    counts = cursor.fetchall()
    fy = sy = ty = 0
    for c in counts:
        if c['class_name'] == 'FY':
            fy = c['total']
        elif c['class_name'] == 'SY':
            sy = c['total']
        elif c['class_name'] == 'TY':
            ty = c['total']

    # Active class sessions (None = migration 004 not applied yet)
    try:
        active_sessions = class_sessions.all_active_sessions(cursor)
    except class_sessions.SessionsUnavailable:
        active_sessions = None

    cursor.close()
    conn.close()

    return render_template('admin_dashboard.html', records=records, fy=fy, sy=sy, ty=ty, total=total, total_t=total_t,
                           count=count, absent=absent, active_sessions=active_sessions, now=datetime.now())


@app.route('/admin/sessions/<int:session_id>/end', methods=['POST'])
@admin_required
def admin_end_session(session_id):
    """Administrators may end any teacher's session (e.g. one a teacher forgot to end)."""
    conn = get_connection()
    class_session, problem = class_sessions.end_session(conn, session_id, datetime.now(),
                                                        f"admin:{session['admin_username']}", teacher_id=None)
    if problem == 'not_found':
        return error_page('session_not_found', message='This class session could not be found.')
    if problem == 'already_ended':
        flash('This class session had already ended.', 'info')
    else:
        flash(f"Class session for {class_session['class_name']} ended. Attendance for it is now locked.", 'success')
    return redirect(url_for('admin_dashboard') + '#sessions')


# ------------------ CSV Export ------------------
CSV_FORMULA_PREFIXES = ('=', '+', '-', '@', '\t', '\r')


def csv_cell(value):
    """Format one CSV value. Text that a spreadsheet would run as a formula (CSV/formula
    injection) gets a leading apostrophe; MySQL TIME values (timedelta) become HH:MM:SS."""
    if value is None:
        return ''
    if isinstance(value, timedelta):
        seconds = int(value.total_seconds())
        return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
    text = str(value)
    if text.startswith(CSV_FORMULA_PREFIXES):
        return "'" + text
    return text


def csv_response(header, rows, filename):
    si = io.StringIO()
    cw = csv.writer(si)
    cw.writerow(header)
    for row in rows:
        values = row.values() if isinstance(row, dict) else row
        cw.writerow([csv_cell(v) for v in values])
    output = io.BytesIO(si.getvalue().encode('utf-8'))
    return send_file(output, mimetype='text/csv', as_attachment=True, download_name=filename)


# ------------------ CVS download Route ------------------
@app.route('/admin/download')
@admin_required
def admin_download():
    class_name, date = clean_attendance_filters(request.args)

    conn = get_connection()
    cursor = conn.cursor()
    query = """
        SELECT a.rollno, s.name, s.class_name, a.date, a.time
        FROM attendance a
        JOIN students s ON a.rollno = s.rollno
        WHERE 1=1
    """
    values = []
    if class_name:
        query += " AND s.class_name = %s"
        values.append(class_name)
    if date:
        query += " AND a.date = %s"
        values.append(date)

    query += " ORDER BY a.date DESC, a.time DESC"  # same order as the dashboard table
    cursor.execute(query, tuple(values))
    rows = cursor.fetchall()
    cursor.close()
    conn.close()

    return csv_response(['Roll No', 'Name', 'Class', 'Date', 'Time'], rows, 'attendance.csv')



@app.route('/admin/chart')
@admin_required
def admin_chart():
    conn = get_connection()
    cursor = conn.cursor()

    # Get attendance count per class
    cursor.execute("""
        SELECT s.class_name, COUNT(a.id) as attendance_count
        FROM attendance a
        JOIN students s ON a.rollno = s.rollno
        GROUP BY s.class_name
    """)
    data = cursor.fetchall()
    cursor.close()
    conn.close()

    class_names = [row[0] for row in data]
    counts = [row[1] for row in data]

    return render_template("admin_chart.html", class_names=class_names, counts=counts)



@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('home'))  # or 'home' or any other route


if __name__ == '__main__':
    # Debug mode (interactive debugger = remote code execution) only when explicitly enabled
    app.run(debug=os.environ.get('FLASK_DEBUG') == '1')


