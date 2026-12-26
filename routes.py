from flask import render_template, request, redirect, url_for, flash, session, jsonify, abort
from app import app, db
from models import User, Account, Transaction, EMI, Expense, EncryptionService
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError, OperationalError
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from calendar import monthrange
from security import (get_current_user, get_decryption_key, require_auth, issue_session,
                      revoke_session, verify_key, set_verifier, confirm_special_key,
                      owned_account, owned_emi, throttle_auth)
import hashlib
import os
import io
import csv
from datetime import datetime, timedelta

def money(value, allow_zero=False):
    try:
        amount = Decimal(value)
        if (not amount.is_finite() or amount < 0 or (not allow_zero and amount == 0)
                or amount > Decimal('999999999999.99') or amount != amount.quantize(Decimal('0.01'))):
            raise ValueError
        return amount.quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError, TypeError):
        abort(400, 'Enter a valid amount with up to two decimal places.')


def integer(value, low=1, high=2**31-1):
    try:
        number = int(value)
        if not low <= number <= high:
            raise ValueError
        return number
    except (ValueError, TypeError):
        abort(400, 'Invalid number.')


def balance(account, key):
    # Normalize old floating-point representation on write, without rewriting history.
    try:
        value = Decimal(EncryptionService.decrypt(account.balance_enc, key))
        if not value.is_finite() or value < 0:
            raise ValueError
        return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_EVEN)
    except (ValueError, InvalidOperation, TypeError):
        abort(409, 'Account balance could not be verified.')


def save_balance(account, new_balance, key):
    if new_balance < 0:
        abort(400, 'Insufficient balance.')
    # Compare encrypted snapshot to avoid lost updates from concurrent requests.
    try:
        result = db.session.execute(update(Account).where(
            Account.id == account.id, Account.user_id == get_current_user().id,
            Account.balance_enc == account.balance_enc).values(
                balance_enc=EncryptionService.encrypt(new_balance, key)),
            execution_options={'synchronize_session': False})
        if result.rowcount != 1:
            db.session.rollback()
            abort(409, 'Balance changed. Reload and try again.')
    except OperationalError:
        db.session.rollback()
        abort(409, 'Account busy. Reload before trying again.')


def get_cycle_range(user):
    today = datetime.now()
    day = user.salary_date or 1
    def boundary(year, month):
        return datetime(year, month, min(day, monthrange(year, month)[1]))
    current = boundary(today.year, today.month)
    if today >= current:
        y, m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        return current, boundary(y, m) - timedelta(microseconds=1)
    y, m = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
    return boundary(y, m), current - timedelta(microseconds=1)

# --- Routes ---

@app.route('/lock', methods=['GET', 'POST'])
def lock_screen():
    if request.method == 'POST':
        throttle_auth()
        email = request.form.get('email', '').lower().strip()
        special_key = request.form.get('special_key', '').strip()
        action = request.form.get('action', 'unlock')
        if not email or '@' not in email or len(email) > 254 or not special_key or len(special_key) > 1024:
            abort(400, 'Enter a valid email and Special Key.')
        email_hash = hashlib.sha256(email.encode()).hexdigest()
        user = User.query.filter_by(email_hash=email_hash).first()
        if action == 'register':
            if user or len(special_key) < 12:
                flash('Cannot create vault. Use Unlock for an existing vault, or choose a key of at least 12 characters.', 'danger')
                return redirect(url_for('lock_screen'))
            user = User(email_hash=email_hash, salt=os.urandom(16))
            key = EncryptionService.derive_key(special_key, user.salt)
            set_verifier(user, key)
            db.session.add(user)
            try:
                db.session.flush()
                issue_session(user, key)
            except IntegrityError:
                db.session.rollback()
                session.clear()
                flash('Cannot create vault.', 'danger')
                return redirect(url_for('lock_screen'))
        elif action == 'unlock':
            # Derive even when no account exists to reduce timing differences.
            key = EncryptionService.derive_key(special_key, user.salt if user else os.urandom(16))
            if user is None or not verify_key(user, key):
                revoke_session()
                db.session.commit()
                flash('Unable to unlock vault. Check your email and Special Key. Empty legacy vaults require administrator-assisted migration.', 'danger')
                return redirect(url_for('lock_screen'))
            if not user.key_verifier:
                set_verifier(user, key)
            issue_session(user, key)
        else:
            abort(400)
        return redirect(url_for('dashboard'))
    return render_template('lock_screen.html')

@app.route('/logout', methods=['POST'])
def logout():
    revoke_session()
    db.session.commit()
    flash('Account locked and session cleared.', 'info')
    return redirect(url_for('lock_screen'))

@app.route('/')
@require_auth
def dashboard():
    user = get_current_user()
    key = get_decryption_key()
    
    accounts = [a.decrypt_all(key) for a in user.accounts]
    total_wealth = sum(a.balance for a in accounts)
    
    start_date, end_date = get_cycle_range(user)
    
    # Aggregations for charts and transactions
    all_transactions = []
    category_spending = {}
    
    for account in user.accounts:
        for t in account.transactions:
            td = t.decrypt_all(key)
            all_transactions.append(td)
            
            # Aggregate spending for chart (within current cycle)
            if start_date <= td.date <= end_date and td.type == 'debit' and not td.is_transfer:
                cat = td.category or 'Other'
                category_spending[cat] = category_spending.get(cat, 0) + td.amount

    all_transactions.sort(key=lambda x: x.date, reverse=True)
    
    # Loan Progress Data
    loan_progress = []
    for account in user.accounts:
        for emi in account.emis:
            if emi.show_on_dashboard:
                e = emi.decrypt_all(key)
                # Sum linked transactions to find paid principal
                linked_paid = sum(td.amount for t in emi.linked_transactions
                                  if t.account.user_id == user.id
                                  for td in [t.decrypt_all(key)] if td.type == 'debit')
                
                if e.total_principal > 0:
                    percent = min(100, (linked_paid / e.total_principal) * 100)
                    loan_progress.append({
                        'name': e.name,
                        'total': e.total_principal,
                        'paid': linked_paid,
                        'pending': max(0, e.total_principal - linked_paid),
                        'percent': round(percent, 1)
                    })

    # Alert Logic: Find EMIs due tomorrow or future transactions
    alerts = []
    today_dt = datetime.now()
    tomorrow_dt = today_dt + timedelta(days=1)
    
    for account in user.accounts:
        acc = account.decrypt_all(key)
        
        # 1. Check recurring EMIs / SIPs
        for emi in account.emis:
            if not emi.is_active: continue
            e = emi.decrypt_all(key)
            
            # If monthly and tomorrow is the day
            is_due = False
            if e.frequency == 'monthly' and e.due_date == tomorrow_dt.day:
                is_due = True
            elif e.frequency == 'yearly' and e.yearly_month == tomorrow_dt.month and e.due_date == tomorrow_dt.day:
                is_due = True
                
            if is_due and acc.balance < e.amount:
                alerts.append({'account': acc.name, 'emi': e.name, 'amount': e.amount, 'shortage': e.amount - acc.balance})
        
        # 2. Check individual future-dated transactions for tomorrow
        for t in account.transactions:
            td = t.decrypt_all(key)
            if td.date.date() == tomorrow_dt.date() and td.type == 'debit':
                if acc.balance < td.amount:
                    alerts.append({'account': acc.name, 'emi': f"Scheduled: {td.description}", 'amount': td.amount, 'shortage': td.amount - acc.balance})

    return render_template('dashboard.html', 
                           accounts=accounts, 
                           total_wealth=total_wealth,
                           recent_transactions=all_transactions[:10],
                           alerts=alerts,
                           category_spending=category_spending,
                           loan_progress=loan_progress,
                           start_date=start_date.strftime('%d %b'),
                           end_date=end_date.strftime('%d %b'),
                           account_names={a.id: a.name for a in accounts})

@app.route('/add_account', methods=['GET', 'POST'])
@require_auth
def add_account():
    if request.method == 'POST':
        user = get_current_user()
        key = get_decryption_key()
        
        new_acc = Account(
            user_id=user.id,
            name_enc=EncryptionService.encrypt(request.form['name'], key),
            bank_name_enc=EncryptionService.encrypt(request.form['bank_name'], key),
            account_type_enc=EncryptionService.encrypt(request.form['account_type'], key),
            balance_enc=EncryptionService.encrypt(money(request.form['initial_balance'], allow_zero=True), key)
        )
        db.session.add(new_acc)
        db.session.commit()
        flash('Account added securely.', 'success')
        return redirect(url_for('dashboard'))
    return render_template('add_account.html')

@app.route('/add_transaction', methods=['GET', 'POST'])
@require_auth
def add_transaction():
    user = get_current_user()
    key = get_decryption_key()
    if request.method == 'POST':
        src = owned_account(integer(request.form.get('account_id')))
        amount = money(request.form.get('amount'))
        t_type = request.form.get('type')
        if t_type not in ('credit', 'debit'):
            abort(400, 'Invalid transaction type.')
        try:
            t_date = datetime.strptime(request.form['date'], '%Y-%m-%d') if request.form.get('date') else datetime.now()
        except ValueError:
            abort(400, 'Invalid transaction date.')
        dest_id = request.form.get('transfer_to_account_id')
        dest = owned_account(integer(dest_id)) if dest_id else None
        emi_id = request.form.get('emi_id')
        emi = owned_emi(integer(emi_id)) if emi_id else None
        if dest and (dest.id == src.id or t_type != 'debit' or emi):
            abort(400, 'Transfers must be debits to a different owned account, without an EMI link.')
        if emi and t_type != 'debit':
            abort(400, 'Only debits can be linked to an EMI.')
        new_balance = balance(src, key) + (amount if t_type == 'credit' else -amount)
        if new_balance < 0:
            flash('Transaction rejected: insufficient balance.', 'danger')
            return redirect(url_for('add_transaction'))
        save_balance(src, new_balance, key)
        if dest:
            save_balance(dest, balance(dest, key) + amount, key)
            db.session.add(Transaction(account_id=dest.id,
                amount_enc=EncryptionService.encrypt(amount, key),
                type_enc=EncryptionService.encrypt('credit', key),
                description_enc=EncryptionService.encrypt('Internal transfer', key),
                category_enc=EncryptionService.encrypt('Transfer', key),
                is_transfer=True, transfer_to_account_id=src.id, date=t_date))
        db.session.add(Transaction(account_id=src.id,
            amount_enc=EncryptionService.encrypt(amount, key),
            type_enc=EncryptionService.encrypt(t_type, key),
            description_enc=EncryptionService.encrypt(request.form.get('description', ''), key),
            category_enc=EncryptionService.encrypt(request.form.get('category', 'General'), key),
            is_transfer=dest is not None, transfer_to_account_id=dest.id if dest else None,
            emi_id=emi.id if emi else None, date=t_date))
        db.session.commit()
        flash('Transaction recorded securely.', 'success')
        return redirect(url_for('dashboard'))
    accounts = [a.decrypt_all(key) for a in user.accounts]
    for account in accounts:
        for emi in account.emis:
            emi.decrypt_all(key)
    return render_template('add_transaction.html', accounts=accounts, today=datetime.now().strftime('%Y-%m-%d'))

@app.route('/forgot_key')
def forgot_key():
    flash('Your original Special Key is required to decrypt your records. No recovery email is available; check your password manager or secure backup.', 'info')
    return redirect(url_for('lock_screen'))

@app.route('/download_data', methods=['POST'])
@require_auth
def download_data():
    confirm_special_key()
    user = get_current_user()
    key = get_decryption_key()
    
    data = {
        'email_hash': user.email_hash,
        'accounts': []
    }
    for acc in user.accounts:
        a = acc.decrypt_all(key)
        acc_data = {
            'name': a.name,
            'bank': a.bank_name,
            'type': a.account_type,
            'balance': a.balance,
            'transactions': [],
            'emis': [],
            'expenses': []
        }
        for t in acc.transactions:
            td = t.decrypt_all(key)
            acc_data['transactions'].append({'amount': td.amount, 'type': td.type, 'desc': td.description, 'date': td.date.isoformat()})
        data['accounts'].append(acc_data)
        
    response = jsonify(data)
    response.headers['Content-Disposition'] = 'attachment; filename=mmm-plaintext.json'
    return response

@app.route('/wipe_data', methods=['POST'])
@require_auth
def wipe_data():
    confirm_special_key()
    user = get_current_user()
    db.session.delete(user)
    db.session.commit()
    session.clear()
    flash('Your active vault and records have been deleted. Backup retention may differ.', 'danger')
    return redirect(url_for('lock_screen'))

@app.route('/add_emi', methods=['GET', 'POST'])
@require_auth
def add_emi():
    user = get_current_user()
    key = get_decryption_key()
    accounts = [a.decrypt_all(key) for a in user.accounts]
    
    if request.method == 'POST':
        frequency = request.form.get('frequency')
        if frequency not in ('monthly', 'yearly'):
            abort(400, 'Invalid frequency.')
        if frequency == 'yearly' and not request.form.get('yearly_month'):
            abort(400, 'Select a yearly deduction month.')
        new_emi = EMI(
            account_id=owned_account(integer(request.form.get('account_id'))).id,
            name_enc=EncryptionService.encrypt(request.form['name'], key),
            amount_enc=EncryptionService.encrypt(money(request.form.get('amount')), key),
            due_date_enc=EncryptionService.encrypt(integer(request.form.get('due_date'), 1, 31), key),
            type_enc=EncryptionService.encrypt(request.form['type'], key),
            frequency=frequency,
            yearly_month=integer(request.form.get('yearly_month'), 1, 12) if request.form.get('yearly_month') else None,
            total_principal_enc=EncryptionService.encrypt(money(request.form.get('total_principal') or '0', allow_zero=True), key),
            total_tenure_enc=EncryptionService.encrypt(integer(request.form.get('total_tenure') or '0', 0), key),
            show_on_dashboard=request.form.get('show_on_dashboard') == 'true'
        )
        db.session.add(new_emi)
        db.session.commit()
        flash('EMI/SIP added and encrypted.', 'success')
        return redirect(url_for('dashboard'))
    
    return render_template('add_emi.html', accounts=accounts)

@app.route('/add_expense', methods=['GET', 'POST'])
@require_auth
def add_expense():
    user = get_current_user()
    key = get_decryption_key()
    accounts = [a.decrypt_all(key) for a in user.accounts]
    
    if request.method == 'POST':
        new_exp = Expense(
            account_id=owned_account(integer(request.form.get('account_id'))).id,
            name_enc=EncryptionService.encrypt(request.form['name'], key),
            amount_enc=EncryptionService.encrypt(money(request.form.get('amount')), key),
            type_enc=EncryptionService.encrypt(request.form['type'], key),
            due_date_enc=EncryptionService.encrypt(integer(request.form.get('due_date'), 1, 31) if request.form.get('due_date') else None, key)
        )
        db.session.add(new_exp)
        db.session.commit()
        flash('Mandatory expense recorded securely.', 'success')
        return redirect(url_for('dashboard'))
    
@app.route('/profile', methods=['GET', 'POST'])
@require_auth
def profile():
    user = get_current_user()
    if request.method == 'POST':
        user.salary_date = integer(request.form.get('salary_date'), 1, 31)
        db.session.commit()
        flash('Profile updated successfully.', 'success')
        return redirect(url_for('dashboard'))
    return render_template('profile.html', user=user)

@app.route('/upload_csv', methods=['GET', 'POST'])
@require_auth
def upload_csv():
    user = get_current_user()
    key = get_decryption_key()
    if request.method == 'POST':
        account = owned_account(integer(request.form.get('account_id')))
        try:
            stream = io.StringIO(request.files['file'].stream.read().decode('utf-8-sig'), newline=None)
            reader = csv.DictReader(stream, strict=True)
            if not {'Date', 'Description', 'Amount', 'Type'}.issubset(reader.fieldnames or []):
                abort(400, 'CSV is missing required columns.')
            running_balance = balance(account, key)
            rows = []
            for row in reader:
                if len(rows) >= 10000:
                    abort(400, 'Import at most 10000 rows at a time.')
                date = datetime.strptime(row['Date'], '%Y-%m-%d')
                amount = money(row['Amount'])
                t_type = row['Type'].lower().strip()
                if t_type not in ('credit', 'debit'):
                    abort(400, 'Invalid transaction type in CSV.')
                running_balance += amount if t_type == 'credit' else -amount
                if running_balance < 0:
                    abort(400, 'CSV would result in an insufficient balance; nothing imported.')
                rows.append(Transaction(account_id=account.id, date=date,
                    amount_enc=EncryptionService.encrypt(amount, key),
                    type_enc=EncryptionService.encrypt(t_type, key),
                    description_enc=EncryptionService.encrypt(row['Description'], key),
                    category_enc=EncryptionService.encrypt(row.get('Category') or 'General', key)))
        except (UnicodeError, csv.Error, ValueError, AttributeError, TypeError):
            abort(400, 'Invalid CSV; no transactions imported.')
        if rows:
            save_balance(account, running_balance, key)
            db.session.add_all(rows)
            db.session.commit()
        flash(f'Successfully imported {len(rows)} transactions!', 'success')
        return redirect(url_for('dashboard'))
    return render_template('upload.html', accounts=[a.decrypt_all(key) for a in user.accounts])
