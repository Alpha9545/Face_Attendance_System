"""Production entry point.

    python wsgi.py                     # Waitress (Windows or Linux), settings from .env
    gunicorn -w 1 -b 127.0.0.1:8000 wsgi:application    # alternative on Linux

Unlike `python app.py` (development), this refuses to start with an unsafe setup.
See DEPLOYMENT.md.
"""
import os
import sys

from dotenv import load_dotenv

load_dotenv()


def check_production_settings(environ=os.environ):
    """Return a list of problems that make this unsafe to run in production."""
    problems = []
    if not environ.get('SECRET_KEY') or environ.get('SECRET_KEY') == 'change-me':
        problems.append('SECRET_KEY is not set (generate one: python -c "import secrets; print(secrets.token_hex(32))")')
    if environ.get('FLASK_DEBUG') == '1':
        problems.append('FLASK_DEBUG=1 enables the interactive debugger (remote code execution); set it to 0')
    return problems


problems = check_production_settings()
if problems:
    sys.exit('Refusing to start in production:\n  - ' + '\n  - '.join(problems))

from app import app as application  # noqa: E402  (after the checks, so nothing starts half-configured)

if __name__ == '__main__':
    from waitress import serve
    host = os.environ.get('HOST', '127.0.0.1')
    port = int(os.environ.get('PORT', '8000'))
    print(f'Serving on http://{host}:{port} (put an HTTPS reverse proxy in front; see DEPLOYMENT.md)')
    serve(application, host=host, port=port, threads=int(os.environ.get('THREADS', '8')))
