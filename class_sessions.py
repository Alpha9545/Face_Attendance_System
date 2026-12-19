"""Class sessions: a teacher starts a class, students mark attendance while it is ACTIVE,
the teacher (or an administrator) ends it. Needs migration 004 (class_sessions table and
attendance.session_id).

Concurrency (InnoDB):
  * Start: the UNIQUE index on class_sessions.active_class lets the database accept only
    one ACTIVE session per class, however many "Start Class" requests race.
  * End and attendance both lock the session row (SELECT ... FOR UPDATE), so an attendance
    insert either commits before the session ends or sees it ENDED. Nothing slips in after.
  * One attendance row per student per session: UNIQUE (rollno, session_id).

All times come from the app's clock (datetime.now()), like attendance.date/time always have.
"""
import uuid
from datetime import timedelta

import mysql.connector

ACTIVE, ENDED = 'ACTIVE', 'ENDED'
ER_DUP_ENTRY = 1062
ER_NO_SUCH_TABLE = 1146
ER_BAD_FIELD = 1054

SESSION_COLUMNS = """
    cs.id, cs.session_uid, cs.class_name, cs.teacher_id, t.username AS teacher_name,
    cs.status, cs.started_at, cs.ended_at, cs.ended_by
"""
SESSION_FROM = "FROM class_sessions cs LEFT JOIN teachers t ON t.id = cs.teacher_id"


class SessionsUnavailable(Exception):
    """The database has no class_sessions table / attendance.session_id yet (migration 004)."""


def _schema_guard(error):
    if getattr(error, 'errno', None) in (ER_NO_SUCH_TABLE, ER_BAD_FIELD):
        raise SessionsUnavailable(str(error)) from error
    raise error


def _rollback(conn):
    try:
        conn.rollback()
    except Exception:
        pass


def active_session(cursor, class_name):
    try:
        cursor.execute(f"SELECT {SESSION_COLUMNS} {SESSION_FROM} "
                       "WHERE cs.class_name = %s AND cs.status = 'ACTIVE' ORDER BY cs.id DESC LIMIT 1",
                       (class_name,))
        return cursor.fetchone()
    except mysql.connector.Error as e:
        _schema_guard(e)


def get_session(cursor, session_id):
    try:
        cursor.execute(f"SELECT {SESSION_COLUMNS} {SESSION_FROM} WHERE cs.id = %s", (session_id,))
        return cursor.fetchone()
    except mysql.connector.Error as e:
        _schema_guard(e)


def latest_session_on(cursor, class_name, day):
    """The most recent session of the class that started on `day` (for "class ended" messages)."""
    try:
        cursor.execute(f"SELECT {SESSION_COLUMNS} {SESSION_FROM} "
                       "WHERE cs.class_name = %s AND cs.started_at >= %s AND cs.started_at < %s "
                       "ORDER BY cs.started_at DESC, cs.id DESC LIMIT 1",
                       (class_name, day, day + timedelta(days=1)))
        return cursor.fetchone()
    except mysql.connector.Error as e:
        _schema_guard(e)


def attendance_state(cursor, class_name, now):
    """('active', session) | ('ended', session ended today) | ('not_started', None)."""
    session = active_session(cursor, class_name)
    if session:
        return 'active', session
    latest = latest_session_on(cursor, class_name, now.date())
    if latest:
        return 'ended', latest
    return 'not_started', None


def start_session(conn, teacher_id, class_name, now):
    """Returns (session, None) or (existing active session, 'already_active')."""
    cursor = conn.cursor(dictionary=True, buffered=True)
    try:
        _rollback(conn)   # fresh transaction: no stale snapshot from earlier reads
        existing = active_session(cursor, class_name)
        if existing:
            return existing, 'already_active'
        try:
            cursor.execute("""
                INSERT INTO class_sessions (session_uid, class_name, teacher_id, status, started_at, created_at, updated_at)
                VALUES (%s, %s, %s, 'ACTIVE', %s, %s, %s)
            """, (uuid.uuid4().hex, class_name, teacher_id, now, now, now))
            new_id = cursor.lastrowid
            conn.commit()
        except mysql.connector.IntegrityError as e:
            _rollback(conn)
            if e.errno != ER_DUP_ENTRY:
                raise
            # Another request started this class a moment ago: the database kept only one
            return active_session(cursor, class_name), 'already_active'
        except mysql.connector.Error as e:
            _rollback(conn)
            _schema_guard(e)
        return get_session(cursor, new_id), None
    finally:
        cursor.close()


def end_session(conn, session_id, now, ended_by, teacher_id=None):
    """End an ACTIVE session. teacher_id=None means an administrator (may end any session).
    Returns (session, None) or (session or None, 'not_found' | 'not_owner' | 'already_ended')."""
    cursor = conn.cursor(dictionary=True, buffered=True)
    try:
        _rollback(conn)
        try:
            cursor.execute("SELECT id, teacher_id, status, started_at FROM class_sessions WHERE id = %s FOR UPDATE",
                           (session_id,))
            row = cursor.fetchone()
            if not row:
                _rollback(conn)
                return None, 'not_found'
            if teacher_id is not None and row['teacher_id'] != teacher_id:
                _rollback(conn)
                return get_session(cursor, session_id), 'not_owner'
            if row['status'] != ACTIVE:
                _rollback(conn)
                return get_session(cursor, session_id), 'already_ended'
            ended_at = max(now, row['started_at'])   # never before the start, even if the clock moved back
            cursor.execute("UPDATE class_sessions SET status = 'ENDED', ended_at = %s, ended_by = %s, updated_at = %s "
                           "WHERE id = %s AND status = 'ACTIVE'", (ended_at, ended_by[:80], now, session_id))
            if cursor.rowcount != 1:
                _rollback(conn)
                return get_session(cursor, session_id), 'already_ended'
            conn.commit()
        except mysql.connector.Error as e:
            _rollback(conn)
            _schema_guard(e)
        return get_session(cursor, session_id), None
    finally:
        cursor.close()


def record_attendance(conn, student, session_id, now):
    """Mark the student present in the session, re-checking the session under a row lock.
    Returns 'marked' or 'already', or a refusal: 'session_not_found', 'session_ended',
    'session_not_started' (starts in the future), 'wrong_class'."""
    cursor = conn.cursor(dictionary=True, buffered=True)
    try:
        try:
            # Locks the session row: End Class waits for this insert, or this sees ENDED.
            # (A locking read sees the latest committed row even inside an older transaction;
            # the duplicate check below may read an older snapshot, which is why the UNIQUE
            # key, not that check, is the guarantee.)
            cursor.execute("SELECT id, class_name, status, started_at FROM class_sessions WHERE id = %s FOR UPDATE",
                           (session_id,))
            session = cursor.fetchone()
            refusal = None
            if not session:
                refusal = 'session_not_found'
            elif session['status'] != ACTIVE:
                refusal = 'session_ended'
            elif session['started_at'] > now:
                refusal = 'session_not_started'
            elif session['class_name'] != student['class_name']:
                refusal = 'wrong_class'
            if refusal:
                _rollback(conn)
                return refusal
            cursor.execute("SELECT 1 FROM attendance WHERE rollno = %s AND session_id = %s",
                           (student['rollno'], session_id))
            if cursor.fetchone():
                _rollback(conn)
                return 'already'
            try:
                cursor.execute("""
                    INSERT INTO attendance (rollno, name, class_name, date, time, session_id)
                    VALUES (%s, %s, %s, %s, %s, %s)
                """, (student['rollno'], student['name'], student['class_name'],
                      now.date(), now.strftime("%H:%M:%S"), session_id))
                conn.commit()
            except mysql.connector.IntegrityError as e:
                _rollback(conn)
                if e.errno == ER_DUP_ENTRY:
                    return 'already'   # UNIQUE (rollno, session_id): a concurrent request won
                raise
            return 'marked'
        except mysql.connector.IntegrityError:
            raise
        except mysql.connector.Error as e:
            _rollback(conn)
            _schema_guard(e)
    finally:
        cursor.close()


def session_summary(cursor, session, now):
    """Totals and present/absent lists for one session (students of the session's class)."""
    try:
        cursor.execute("SELECT rollno, name FROM students WHERE class_name = %s ORDER BY rollno + 0, rollno",
                       (session['class_name'],))
        students = cursor.fetchall()
        cursor.execute("SELECT rollno, MIN(time) AS time FROM attendance WHERE session_id = %s GROUP BY rollno",
                       (session['id'],))
        marked = {row['rollno']: row['time'] for row in cursor.fetchall()}
    except mysql.connector.Error as e:
        _schema_guard(e)
    present = [dict(s, time=marked[s['rollno']]) for s in students if s['rollno'] in marked]
    absent = [s for s in students if s['rollno'] not in marked]
    end = session['ended_at'] or now
    total = len(students)
    return {
        'total': total,
        'present': len(present),
        'absent': len(absent),
        'percentage': round(100 * len(present) / total, 2) if total else None,
        'duration_seconds': max(0, int((end - session['started_at']).total_seconds())),
        'present_students': present,
        'absent_students': absent,
    }


def recent_sessions(cursor, class_name, limit=8):
    try:
        cursor.execute(f"""
            SELECT {SESSION_COLUMNS}, COUNT(DISTINCT a.rollno) AS present
            {SESSION_FROM}
            LEFT JOIN attendance a ON a.session_id = cs.id
            WHERE cs.class_name = %s
            GROUP BY cs.id
            ORDER BY cs.started_at DESC, cs.id DESC
            LIMIT %s
        """, (class_name, limit))
        return cursor.fetchall()
    except mysql.connector.Error as e:
        _schema_guard(e)


def all_active_sessions(cursor):
    try:
        cursor.execute(f"""
            SELECT {SESSION_COLUMNS}, COUNT(DISTINCT a.rollno) AS present
            {SESSION_FROM}
            LEFT JOIN attendance a ON a.session_id = cs.id
            WHERE cs.status = 'ACTIVE'
            GROUP BY cs.id
            ORDER BY cs.started_at
        """)
        return cursor.fetchall()
    except mysql.connector.Error as e:
        _schema_guard(e)


def session_dates(cursor, class_name, start, end):
    """Dates in start..end on which the class had a session (they are class days even if
    nobody attended)."""
    try:
        cursor.execute("SELECT DISTINCT DATE(started_at) AS day FROM class_sessions "
                       "WHERE class_name = %s AND started_at >= %s AND started_at < %s",
                       (class_name, start, end + timedelta(days=1)))
        return {row['day'] for row in cursor.fetchall()}
    except mysql.connector.Error as e:
        if getattr(e, 'errno', None) in (ER_NO_SUCH_TABLE, ER_BAD_FIELD):
            return set()   # before migration 004 the dashboard simply has no session days
        raise
