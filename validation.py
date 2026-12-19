"""Server-side input validation. The browser checks the same rules, but those are
trivially bypassed, so nothing from a form is trusted until it passes here."""
import os
import re
from datetime import datetime, timedelta

CLASSES = ('FY', 'SY', 'TY')

# Roll number doubles as the face folder name and the LBPH label (a 32-bit int),
# so: digits only, no leading zero (05950 and 5950 would share a label), max 9 digits.
ROLLNO_RE = re.compile(r'[1-9][0-9]{0,8}')
STUDENT_ID_RE = re.compile(r'[A-Za-z0-9]{4,10}')
NAME_RE = re.compile(r'[A-Za-z ]{2,50}')

PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128
USERNAME_MAX_LENGTH = 50      # admin.username / teachers.username are varchar(50)
LOGIN_PASSWORD_MAX_LENGTH = 256

FACES_DIR = 'static/faces'  # same spelling the app always used, so stored image_path values stay consistent


def is_valid_rollno(value):
    return isinstance(value, str) and ROLLNO_RE.fullmatch(value) is not None


MAX_FIELD_INPUT = 200   # anything longer is cut before validation (and rejected by the rules)


def clean_registration_fields(form):
    """Return (data, field_errors): normalised values and {field name: message}."""
    rollno = (form.get('rollno') or '').strip()[:MAX_FIELD_INPUT]
    student_id = (form.get('student_id') or '').strip()[:MAX_FIELD_INPUT]
    name = ' '.join((form.get('name') or '')[:MAX_FIELD_INPUT].split())  # trim and collapse inner spaces
    class_name = (form.get('class_name') or '').strip()[:MAX_FIELD_INPUT]
    password = form.get('password') or ''
    confirm_password = form.get('confirm_password') or ''

    errors = {}
    if not rollno:
        errors['rollno'] = 'Roll number is required. Roll number must contain digits only (up to 9, not starting with 0).'
    elif not is_valid_rollno(rollno):
        errors['rollno'] = 'Roll number must contain digits only (up to 9, not starting with 0).'
    if not STUDENT_ID_RE.fullmatch(student_id):
        errors['student_id'] = 'Student ID must be 4-10 letters or digits.'
    if not NAME_RE.fullmatch(name) or sum(c.isalpha() for c in name) < 2:
        errors['name'] = 'Name must be 2-50 characters and contain only letters and spaces.'
    if class_name not in CLASSES:
        errors['class_name'] = 'Please select a valid class (FY, SY or TY).'
    if len(password) < PASSWORD_MIN_LENGTH:
        errors['password'] = f'Password must be at least {PASSWORD_MIN_LENGTH} characters.'
    elif len(password) > PASSWORD_MAX_LENGTH:
        errors['password'] = f'Password must be at most {PASSWORD_MAX_LENGTH} characters.'
    elif not password.strip():
        errors['password'] = 'Password cannot be only spaces.'
    elif password.strip().lower() in {rollno.lower(), student_id.lower()}:
        errors['password'] = 'Password must not be your roll number or student ID.'
    if password != confirm_password:
        errors['confirm_password'] = 'Passwords do not match!'

    data = {'rollno': rollno, 'student_id': student_id, 'name': name,
            'class_name': class_name, 'password': password}
    return data, errors


def clean_registration(form):
    """Return (data, errors). `data` holds normalised values; `errors` is a list of messages."""
    data, errors = clean_registration_fields(form)
    return data, list(errors.values())


def clean_login(form, account_field):
    """Return (account, password) or None if the input cannot possibly be valid."""
    account = (form.get(account_field) or '').strip()
    password = form.get('password') or ''
    if not account or not password or len(password) > LOGIN_PASSWORD_MAX_LENGTH:
        return None
    if account_field == 'rollno' and not is_valid_rollno(account):
        return None
    if account_field == 'username' and len(account) > USERNAME_MAX_LENGTH:
        return None
    return account, password


def clean_attendance_filters(args):
    """Admin dashboard / CSV filters. Invalid values are dropped (treated as 'no filter')."""
    class_name = args.get('class_name') or ''
    date = args.get('date') or ''
    if class_name not in CLASSES:
        class_name = ''
    try:
        datetime.strptime(date, '%Y-%m-%d')
    except ValueError:
        date = ''
    return class_name, date


MAX_RANGE_DAYS = 366
DATE_PRESETS = ('today', 'last7', 'last30', 'month', 'custom')


def _parse_date(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None


def clean_date_range(args, today):
    """Teacher dashboard / export date range. Returns a dict with:
      start, end   the dates to show (this month when the request is invalid)
      preset       which preset button is active
      error        message for the user, or None
      start_input, end_input  what the date fields should show (the user's own values
                   are kept after an error so they can correct them)

    Presets: today, last7, last30, month (default), custom. A request with start/end and
    no preset is custom; the old ?filter=today link means the today preset."""
    preset = args.get('range') or ''
    raw_start = (args.get('start') or '').strip()[:10]
    raw_end = (args.get('end') or '').strip()[:10]
    if not preset:
        if args.get('filter') == 'today':
            preset = 'today'
        elif raw_start or raw_end:
            preset = 'custom'
        else:
            preset = 'month'

    error = None
    start = end = None
    if preset == 'today':
        start = end = today
    elif preset == 'last7':
        start, end = today - timedelta(days=6), today
    elif preset == 'last30':
        start, end = today - timedelta(days=29), today
    elif preset == 'month':
        start, end = today.replace(day=1), today
    elif preset == 'custom':
        start, end = _parse_date(raw_start), _parse_date(raw_end)
        if not raw_start or not raw_end:
            error = 'Please choose both a start date and an end date.'
        elif start is None or end is None:
            error = 'Please enter valid dates (YYYY-MM-DD).'
        elif start > end:
            error = 'The start date cannot be after the end date.'
        elif end > today:
            error = 'The end date cannot be in the future.'
        elif (end - start).days + 1 > MAX_RANGE_DAYS:
            error = f'Please choose a range of at most {MAX_RANGE_DAYS} days.'
    else:
        error = 'Unknown date range.'

    if error:
        start, end = today.replace(day=1), today
        return {'start': start, 'end': end, 'preset': 'month' if preset != 'custom' else 'custom',
                'error': error, 'start_input': raw_start, 'end_input': raw_end}
    return {'start': start, 'end': end, 'preset': preset, 'error': None,
            'start_input': start.isoformat(), 'end_input': end.isoformat()}


def face_folder_for(rollno, base_dir=FACES_DIR):
    """Path of a student's face folder; refuses anything that would escape base_dir."""
    if not is_valid_rollno(rollno):
        raise ValueError(f'invalid roll number {rollno!r}')
    base = os.path.realpath(base_dir)
    folder = os.path.realpath(os.path.join(base, rollno))
    if os.path.dirname(folder) != base:
        raise ValueError(f'face folder for {rollno!r} escapes {base_dir}')
    return os.path.join(base_dir, rollno)
