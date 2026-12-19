import os

import mysql.connector
from dotenv import load_dotenv

# Read settings from a local .env file if present (never committed; see .env.example).
# Real environment variables take precedence over .env values.
load_dotenv()


def get_connection():
    return mysql.connector.connect(
        host=os.environ.get('DB_HOST', 'localhost'),
        port=int(os.environ.get('DB_PORT', '3306')),
        user=os.environ.get('DB_USER', 'root'),
        password=os.environ.get('DB_PASSWORD', ''),
        database=os.environ.get('DB_NAME', 'face_attendance'),
        connection_timeout=int(os.environ.get('DB_CONNECT_TIMEOUT', '10')),
    )
