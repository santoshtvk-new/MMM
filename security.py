"""Server-side authentication and request checks; no financial plaintext in cookies."""
import base64
import hashlib
import hmac
import secrets
import time
from datetime import datetime, timedelta, timezone
from functools import wraps
from cryptography.fernet import Fernet, InvalidToken
from flask import abort, flash, g, redirect, request, session, url_for
from app import app, db
from models import Account, AuthSession, EMI, EncryptionService, LoginThrottle
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy import case

VERIFIER = b'MMM key verification v1'


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def envelope():
    # Domain separation from Flask's cookie-signing use of the app secret.
    key = hmac.digest(app.secret_key.encode(), b'mmm-auth-key-envelope-v1', 'sha256')
    return Fernet(base64.urlsafe_b64encode(key))


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def csrf_token():
    if 'csrf_token' not in session:
        session['csrf_token'] = secrets.token_urlsafe(32)
    return session['csrf_token']


app.jinja_env.globals['csrf_token'] = csrf_token


@app.before_request
def protect_post():
    if request.method not in ('GET', 'HEAD', 'OPTIONS'):
        expected = session.get('csrf_token')
        supplied = request.form.get('csrf_token', '') or request.headers.get('X-CSRF-Token', '')
        if not expected or not hmac.compare_digest(expected.encode(), supplied.encode()):
            abort(400, 'Invalid or expired form. Reload and try again.')


@app.after_request
def protect_response(response):
    if request.endpoint != 'static':
        response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


def revoke_session():
    token = session.get('auth_token')
    if isinstance(token, str):
        record = db.session.get(AuthSession, token_hash(token))
        if record:
            db.session.delete(record)
    session.clear()
    g.auth_record = None
    g.decryption_key = None


def issue_session(user, key):
    revoke_session()
    now = utc_now()
    AuthSession.query.filter(AuthSession.expires_at <= now).delete(synchronize_session=False)
    token = secrets.token_urlsafe(32)
    db.session.add(AuthSession(token_hash=token_hash(token), user_id=user.id,
        wrapped_key=envelope().encrypt(key).decode(), expires_at=now + timedelta(minutes=30)))
    db.session.commit()
    session['auth_token'] = token
    session['user_id'] = user.id # cosmetic only; never trusted by authorization
    session.permanent = True


def auth_record():
    if 'auth_record' not in g:
        token = session.get('auth_token')
        record = db.session.get(AuthSession, token_hash(token)) if isinstance(token, str) else None
        if record and record.expires_at > utc_now() and record.user:
            try:
                g.decryption_key = envelope().decrypt(record.wrapped_key.encode())
                g.auth_record = record
                return record
            except InvalidToken:
                pass
        g.auth_record = None
    return g.auth_record


def get_current_user():
    record = auth_record()
    return record.user if record else None


def get_decryption_key():
    return g.decryption_key if auth_record() else None


def require_auth(func):
    @wraps(func)
    def guarded(*args, **kwargs):
        if not auth_record():
            session.clear()
            flash('Please unlock your account again.', 'info')
            return redirect(url_for('lock_screen'))
        return func(*args, **kwargs)
    return guarded


def verify_key(user, key):
    cipher = Fernet(key)
    try:
        if user.key_verifier:
            return hmac.compare_digest(cipher.decrypt(user.key_verifier.encode()), VERIFIER)
        # Legacy records had no verifier. Authenticate against existing ciphertext,
        # never enroll a guessed key for a record without cryptographic evidence.
        account = Account.query.filter_by(user_id=user.id).first()
        if account is None:
            return False
        cipher.decrypt(account.name_enc.encode())
        return True
    except (InvalidToken, ValueError, AttributeError):
        return False


def set_verifier(user, key):
    user.key_verifier = Fernet(key).encrypt(VERIFIER).decode()


def throttle_auth():
    """Shared SQLite fixed-window throttle, keyed by a pseudonymous client address."""
    window = int(time.time()) // 600
    address = request.remote_addr or 'unknown'
    bucket = hmac.digest(app.secret_key.encode(), ('mmm-auth-rate:' + address).encode(), 'sha256').hex()
    LoginThrottle.query.filter(LoginThrottle.window < window - 1).delete(synchronize_session=False)
    stmt = insert(LoginThrottle).values(bucket=bucket, window=window, attempts=1)
    stmt = stmt.on_conflict_do_update(index_elements=['bucket'], set_={
        'window': window,
        'attempts': case((LoginThrottle.window == window, LoginThrottle.attempts + 1), else_=1),
    }).returning(LoginThrottle.attempts)
    attempts = db.session.execute(stmt).scalar_one()
    db.session.commit()
    if attempts > 12:
        abort(429, 'Too many authentication attempts. Try again later.')


def confirm_special_key():
    throttle_auth()
    supplied = request.form.get('special_key', '').strip()
    if not supplied or len(supplied) > 1024 or not hmac.compare_digest(
            EncryptionService.derive_key(supplied, get_current_user().salt), get_decryption_key()):
        abort(403, 'Incorrect Special Key.')


def owned_account(account_id):
    account = Account.query.filter_by(id=account_id, user_id=get_current_user().id).first()
    if account is None:
        abort(404)
    return account


def owned_emi(emi_id):
    emi = EMI.query.join(Account).filter(EMI.id == emi_id, Account.user_id == get_current_user().id).first()
    if emi is None:
        abort(404)
    return emi
