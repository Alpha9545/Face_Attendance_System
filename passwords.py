import hmac
from werkzeug.security import generate_password_hash, check_password_hash

# Werkzeug hashes look like "scrypt:32768:8:1$<salt>$<hex>" (~160 chars)
HASH_PREFIXES = ('scrypt:', 'pbkdf2:')

# Password columns must be at least this wide before hashes are stored,
# otherwise MySQL in non-strict mode silently truncates them.
MIN_PASSWORD_COLUMN_LENGTH = 255

# Used so a login for an unknown user takes as long as one for a known user
_DUMMY_HASH = generate_password_hash('dummy-password-for-timing')


def hash_password(password):
    return generate_password_hash(password)


def is_hashed(stored):
    return isinstance(stored, str) and stored.startswith(HASH_PREFIXES)


def verify_password(stored, given):
    if not stored or given is None:
        return False
    if is_hashed(stored):
        return check_password_hash(stored, given)
    # Legacy plain-text row that has not been migrated yet
    return hmac.compare_digest(stored.encode('utf-8'), given.encode('utf-8'))


def find_matching_account(rows, password):
    """Return the first row whose stored password matches, else None."""
    for row in rows:
        if verify_password(row['password'], password):
            return row
    if not rows:
        check_password_hash(_DUMMY_HASH, password or '')
    return None
