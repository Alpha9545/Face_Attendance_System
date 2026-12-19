"""Date-wise attendance matrix (students x dates) for the teacher dashboard and its exports.

Pure functions, no database access: the caller passes the class's students and the
(rollno, date) pairs that have an attendance record, and gets back the matrix with totals.

Counting rules (the same ones the student page uses, see app.student_attendance_stats):
  * A "class day" is a date on which the class took attendance (at least one of its
    students has a record) or on which a class session was held (migration 004), even if
    nobody attended it. There are no timetable, holiday or leave tables, so any other date
    (Sunday, holiday, no lecture) is shown as "no class", never absent.
  * On a class day a student without a record is absent.
  * Several records for one student on one day count once.
"""
from datetime import timedelta

PRESENT = 'P'
ABSENT = 'A'
NO_CLASS = '-'

LOW_ATTENDANCE_THRESHOLD = 75.0   # percentage below which a student is highlighted
DATES_PER_PAGE = 31               # date columns shown at once on the dashboard


def roll_sort_key(rollno):
    """Numeric order for roll numbers (2 before 10); anything non-numeric sorts last."""
    text = str(rollno or '')
    return (0, int(text), text) if text.isdigit() else (1, 0, text)


def dates_between(start, end):
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def percentage(part, whole):
    return round(100 * part / whole, 2) if whole else None


def build_matrix(students, present_pairs, start, end, extra_class_days=()):
    """students: iterable of {'rollno', 'name'}; present_pairs: iterable of (rollno, date);
    extra_class_days: dates the class met (sessions) whether or not anyone attended.

    Records for unknown roll numbers or dates outside start..end are ignored, so they can
    never inflate a total. Returns a dict with dates, class_days, rows and summary."""
    students = sorted(students, key=lambda s: roll_sort_key(s['rollno']))
    known = {s['rollno'] for s in students}
    present = {}
    for rollno, day in present_pairs:
        if rollno in known and start <= day <= end:
            present.setdefault(rollno, set()).add(day)

    dates = dates_between(start, end)
    class_days = set().union(*present.values()) if present else set()
    class_days |= {d for d in extra_class_days if start <= d <= end}
    rows = []
    for student in students:
        days = present.get(student['rollno'], set())
        statuses = [PRESENT if d in days else ABSENT if d in class_days else NO_CLASS for d in dates]
        pct = percentage(len(days), len(class_days))
        rows.append({
            'rollno': student['rollno'],
            'name': student['name'],
            'statuses': statuses,
            'present': len(days),
            'absent': len(class_days) - len(days),
            'percentage': pct,
            'low': pct is not None and pct < LOW_ATTENDANCE_THRESHOLD,
        })

    daily_present = [sum(1 for r in present.values() if d in r) for d in dates]
    total_present = sum(r['present'] for r in rows)
    summary = {
        'students': len(rows),
        'class_days': len(class_days),
        'total_present': total_present,
        'total_absent': sum(r['absent'] for r in rows),
        # Every student has the same number of class days, so this equals the mean percentage
        'average': percentage(total_present, len(rows) * len(class_days)),
        'low_count': sum(1 for r in rows if r['low']),
    }
    return {'dates': dates, 'class_days': sorted(class_days), 'rows': rows,
            'daily_present': daily_present, 'summary': summary}


def page_of_dates(total_dates, page, per_page=DATES_PER_PAGE):
    """Return (first index, end index, page, pages) of the date columns to display.
    Out-of-range or invalid page numbers are clamped to the nearest valid page."""
    pages = max(1, -(-total_dates // per_page))
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 1
    page = min(max(page, 1), pages)
    first = (page - 1) * per_page
    return first, min(first + per_page, total_dates), page, pages


def today_summary(total_students, present_today):
    present_today = min(present_today, total_students)
    return {'present': present_today,
            'absent': total_students - present_today,
            'percentage': percentage(present_today, total_students)}
