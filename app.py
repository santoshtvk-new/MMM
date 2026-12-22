import os
import sys
from datetime import timedelta
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_mail import Mail
from dotenv import load_dotenv

# When invoked directly, keep imports bound to this same app instance.
if __name__ == '__main__':
    sys.modules['app'] = sys.modules[__name__]

load_dotenv()
app = Flask(__name__)
secret = os.environ.get('SECRET_KEY', '')
if len(secret) < 32 or secret == 'default-dev-secret-key-change-it':
    raise RuntimeError('Set SECRET_KEY to a unique, random value of at least 32 characters.')
app.config.update(
    SECRET_KEY=secret,
    SQLALCHEMY_DATABASE_URI=os.environ.get('MMM_DATABASE_URI') or
        f"sqlite:///{os.path.join(app.instance_path, 'mmm_secure.db')}",
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    SESSION_COOKIE_NAME='mmm_session_v2',
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=os.getenv('MMM_ALLOW_INSECURE_LOCAL_HTTP') != '1',
    SESSION_COOKIE_SAMESITE='Lax',
    PERMANENT_SESSION_LIFETIME=timedelta(minutes=30),
    SESSION_REFRESH_EACH_REQUEST=False,
    MAX_CONTENT_LENGTH=5 * 1024 * 1024,
    MAIL_SERVER=os.getenv('MAIL_SERVER', 'localhost'),
    MAIL_PORT=int(os.getenv('MAIL_PORT', 587)),
    MAIL_USE_TLS=os.getenv('MAIL_USE_TLS', 'True') == 'True',
    MAIL_USERNAME=os.getenv('MAIL_USERNAME'),
    MAIL_PASSWORD=os.getenv('PYN_PASSWORD'),
    MAIL_DEFAULT_SENDER=os.getenv('MAIL_USERNAME'),
)
os.makedirs(app.instance_path, exist_ok=True)
db = SQLAlchemy(app)
mail = Mail(app)

from routes import *

if __name__ == '__main__':
    app.run(debug=False)
