import hashlib
import io
import os
import secrets
from pathlib import Path
import pytest

# Hard fail if a production module was imported before the fixture-owned DB is set.
@pytest.fixture(scope='session')
def isolated_app(tmp_path_factory):
    import sys
    assert 'app' not in sys.modules
    db_path = tmp_path_factory.mktemp('mmm-synthetic') / 'test.sqlite'
    os.environ.update(SECRET_KEY=secrets.token_hex(32), MMM_DATABASE_URI=f'sqlite:///{db_path}')
    from app import app, db
    from models import User, Account, EncryptionService
    app.config.update(TESTING=True, MAIL_SUPPRESS_SEND=True)
    with app.app_context():
        assert Path(db.engine.url.database).resolve() == db_path.resolve()
        # Simulate the old schema, with a synthetic existing record, before migration.
        db.create_all()
        legacy = User(email_hash=hashlib.sha256(b'schema@example.test').hexdigest(), salt=os.urandom(16))
        db.session.add(legacy)
        db.session.flush()
        key = EncryptionService.derive_key(KEY, legacy.salt)
        ciphertext = EncryptionService.encrypt('42.50', key)
        db.session.add(Account(user_id=legacy.id, name_enc=EncryptionService.encrypt('Migration', key), bank_name_enc=EncryptionService.encrypt('Synthetic', key), account_type_enc=EncryptionService.encrypt('Savings', key), balance_enc=ciphertext))
        db.session.commit()
        with db.engine.begin() as conn:
            conn.exec_driver_sql('ALTER TABLE "user" DROP COLUMN key_verifier')
            conn.exec_driver_sql('DROP TABLE auth_session')
        from migrate_security import migrate
        migrate()
        migrate() # idempotent
        assert Account.query.one().balance_enc == ciphertext
        assert User.query.one().key_verifier is None
    yield app, db, db_path


@pytest.fixture
def ctx(isolated_app):
    app, db, path = isolated_app
    with app.app_context():
        assert Path(db.engine.url.database).resolve() == path.resolve()
        db.drop_all()
        db.create_all()
    return app, db

KEY = 'correct-synthetic-key-123'
OTHER = 'different-synthetic-key-456'
BASE = 'https://localhost'


def get(client, url):
    return client.get(url, base_url=BASE)


def post(client, url, data=None, csrf=True):
    data = dict(data or {})
    if csrf:
        # Follow the same user-facing form GET/POST path.
        with client.session_transaction(base_url=BASE) as s:
            data['csrf_token'] = s['csrf_token']
    return client.post(url, data=data, base_url=BASE)


def login(client, email, key=KEY, action='unlock'):
    assert get(client, '/lock').status_code == 200
    return post(client, '/lock', dict(email=email, special_key=key, action=action))


def create_account(client, name='Testing', balance='100.00'):
    assert get(client, '/add_account').status_code == 200
    assert post(client, '/add_account', dict(name=name, bank_name='Synthetic', account_type='Savings', initial_balance=balance)).status_code == 302


def setup_pair(ctx):
    from models import Account, User, EMI
    app, db = ctx
    alice, bob = app.test_client(), app.test_client()
    assert login(alice, 'alice@example.test', action='register').location == '/'
    assert login(bob, 'bob@example.test', OTHER, 'register').location == '/'
    create_account(alice, 'Alice')
    create_account(alice, 'Savings', '20.00')
    create_account(bob, 'Bob')
    with app.app_context():
        ids = [a.id for a in Account.query.order_by(Account.id).all()]
        assert len(ids) == 3
    return alice, bob, ids


def tx(account, **overrides):
    data = dict(account_id=account, amount='10.00', type='debit', date='2026-12-22', description='Synthetic test')
    data.update(overrides)
    return data


def test_wrong_key_cookie_and_revocation(ctx):
    from models import AuthSession
    app, db = ctx
    client = app.test_client()
    response = login(client, 'alice@example.test', action='register')
    assert response.location == '/'
    cookie = client.get_cookie('mmm_session_v2')
    assert cookie.secure and cookie.http_only and cookie.same_site == 'Lax'
    with client.session_transaction(base_url=BASE) as s:
        assert 'decryption_key' not in s and 'user_email' not in s
        assert 'auth_token' in s
    assert 'no-store' in get(client, '/').headers['Cache-Control']
    copy = app.test_client()
    copy.set_cookie('mmm_session_v2',cookie.value)
    assert get(copy,'/').status_code == 200
    assert post(client, '/logout').location == '/lock'
    assert get(copy,'/').location == '/lock'
    assert login(client, 'alice@example.test', 'incorrect').location == '/lock'
    assert get(client, '/').location == '/lock'
    assert login(client, 'alice@example.test').location == '/'
    with app.app_context():
        assert AuthSession.query.count() == 1


def test_expired_session(ctx):
    from models import AuthSession
    from datetime import datetime, timedelta
    app, db = ctx
    c = app.test_client()
    login(c,'alice@example.test',action='register')
    with app.app_context():
        AuthSession.query.first().expires_at = datetime.now() - timedelta(days=2)
        db.session.commit()
    assert get(c, '/').location == '/lock'


def test_csrf_missing_and_logout_get(ctx):
    app, db = ctx
    c = app.test_client()
    get(c,'/lock')
    assert post(c,'/lock',dict(email='a@example.test', special_key=KEY,action='register'),csrf=False).status_code == 400
    login(c,'a@example.test',action='register')
    get(c,'/')
    assert post(c,'/wipe_data',dict(special_key=KEY),csrf=False).status_code == 400
    assert get(c,'/logout').status_code == 405
    assert get(c,'/').status_code == 200


def test_ownership_and_transfer_atomicity(ctx):
    from models import Account, Transaction, EMI, Expense, EncryptionService, User
    app, db = ctx
    alice,bob,(a,b,c) = setup_pair(ctx)
    get(alice,'/add_transaction')
    for data in (tx(c),tx(a,transfer_to_account_id=c)):
        assert post(alice,'/add_transaction',data).status_code == 404
    assert post(alice,'/add_emi',dict(account_id=c,name='Other',amount='10',due_date='1',type='Loan',frequency='monthly')).status_code == 404
    assert post(alice,'/add_expense',dict(account_id=c,name='Other',amount='10',type='Rent')).status_code == 404
    get(bob, '/add_emi')
    assert post(bob,'/add_emi',dict(account_id=c,name='Bob EMI',amount='10',due_date='1',type='Loan',frequency='monthly')).status_code == 302
    with app.app_context(): emi = EMI.query.one().id
    assert post(alice,'/add_transaction',tx(a,emi_id=emi)).status_code == 404
    assert post(alice,'/upload_csv',dict(account_id=c,file=(io.BytesIO(b'Date,Description,Amount,Type\n2026-01-01,Test,10,debit\n'),'test.csv'))).status_code == 404
    assert post(alice,'/add_transaction',tx(a,transfer_to_account_id=a)).status_code == 400
    assert post(alice,'/add_transaction',tx(a,transfer_to_account_id=b,type='credit')).status_code == 400
    for amount in ('-1','0','NaN','Infinity','0.001'):
        assert post(alice,'/add_transaction',tx(a,amount=amount)).status_code == 400
    assert post(alice,'/add_transaction',tx(a,transfer_to_account_id=b,amount='101')).location == '/add_transaction'
    with app.app_context():
        assert Transaction.query.count() == 0
        assert Expense.query.count() == 0
    assert post(alice,'/add_transaction',tx(a,transfer_to_account_id=b)).location == '/'
    with app.app_context():
        aa, bb = db.session.get(Account,a), db.session.get(Account,b)
        key = EncryptionService.derive_key(KEY, aa.user.salt)
        assert EncryptionService.decrypt(aa.balance_enc,key) == '90.00'
        assert EncryptionService.decrypt(bb.balance_enc,key) == '30.00'
        assert Transaction.query.count() == 2
    page = get(alice,'/')
    assert page.status_code == 200 and b'90.00' in page.data and b'30.00' in page.data
    assert b'Bob' not in page.data


def test_import_all_or_nothing_export_wipe(ctx):
    from models import Account, Transaction, User, AuthSession
    app,db=ctx
    alice,bob,(a,b,c)=setup_pair(ctx)
    get(alice,'/upload_csv')
    def csv_post(content):
        return post(alice,'/upload_csv',dict(account_id=a,file=(io.BytesIO(content),'test.csv')))
    assert csv_post(b'Date,Description,Amount,Type\n2026-01-01,Test,10,debit\n2026-01-02,Invalid,500,debit\n').status_code == 400
    with app.app_context(): assert Transaction.query.count() == 0
    assert csv_post(b'Date,Description,Amount,Type\n2026-01-01,Test,10,debit\n').location == '/'
    assert get(alice,'/download_data').status_code == 405
    assert post(alice,'/download_data',dict(special_key='wrong')).status_code == 403
    response = post(alice,'/download_data',dict(special_key=KEY))
    assert response.status_code == 200 and 'plaintext' in response.headers['Content-Disposition']
    assert len(response.json['accounts']) == 2
    assert post(alice,'/wipe_data',dict(special_key='wrong')).status_code == 403
    assert post(alice,'/wipe_data',dict(special_key=KEY)).location == '/lock'
    with app.app_context():
        assert User.query.count() == 1 and Account.query.count() == 1 and AuthSession.query.count() == 1
    assert get(bob,'/').status_code == 200


def test_legacy_verifier_bootstrap_no_rewrite(ctx):
    from models import Account, User, EncryptionService
    app,db=ctx
    with app.app_context():
        user=User(email_hash=hashlib.sha256(b'legacy@example.test').hexdigest(),salt=os.urandom(16))
        db.session.add(user); db.session.flush()
        key=EncryptionService.derive_key(KEY,user.salt)
        ciphertext=EncryptionService.encrypt('125.50',key)
        db.session.add(Account(user_id=user.id,name_enc=EncryptionService.encrypt('Legacy',key),bank_name_enc=EncryptionService.encrypt('Synthetic',key),account_type_enc=EncryptionService.encrypt('Savings',key),balance_enc=ciphertext))
        db.session.add(User(email_hash=hashlib.sha256(b'empty@example.test').hexdigest(),salt=os.urandom(16)))
        db.session.commit()
    c=app.test_client()
    assert login(c,'legacy@example.test','wrong').location == '/lock'
    assert login(c,'empty@example.test',KEY).location == '/lock'
    assert login(c,'legacy@example.test',KEY).location == '/'
    with app.app_context():
        assert User.query.filter_by(email_hash=hashlib.sha256(b'legacy@example.test').hexdigest()).one().key_verifier
        assert Account.query.one().balance_enc == ciphertext
    assert b'125.50' in get(c,'/').data


def test_auth_throttle(ctx):
    app, db = ctx
    c = app.test_client()
    for _ in range(12):
        assert login(c, 'missing@example.test', 'wrong').status_code == 302
    assert login(c, 'missing@example.test', 'wrong').status_code == 429


def test_concurrent_debits_do_not_overwrite_balance(ctx, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from models import Account, Transaction, EncryptionService
    import routes
    app, db = ctx
    first = app.test_client()
    login(first, 'alice@example.test', action='register')
    create_account(first)
    second = app.test_client()
    login(second, 'alice@example.test')
    get(first, '/add_transaction')
    get(second, '/add_transaction')
    with app.app_context():
        account_id = Account.query.one().id
    original = routes.save_balance
    barrier = Barrier(2, timeout=5)
    def synchronized(account, new_balance, key):
        barrier.wait()
        return original(account, new_balance, key)
    monkeypatch.setattr(routes, 'save_balance', synchronized)
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda c: post(c, '/add_transaction', tx(account_id, amount='80')), (first, second)))
    assert sorted(r.status_code for r in replies) == [302, 409]
    with app.app_context():
        account = Account.query.one()
        key = EncryptionService.derive_key(KEY, account.user.salt)
        assert EncryptionService.decrypt(account.balance_enc, key) == '20.00'
        assert Transaction.query.count() == 1
