# MMM (Monthly Money Management) | Secure Salary & Investment Manager

A Flask and SQLAlchemy personal finance application with encrypted financial fields, account management, loan tracking, salary cycles, CSV import and dashboard analytics. The existing mobile and desktop interface is retained.

## Security foundation branch

This branch improves authentication, session handling, authorization, transaction integrity and data handling. It is **not** a security certification or a production deployment.

- Unlock checks an encrypted verifier before establishing a session. New vault creation is explicit; a new key must be at least 12 characters (use a long randomly generated passphrase).
- A 30-minute, revocable, server-side session stores the derived key encrypted with a key separated from the Flask signing secret. Only an opaque session token, UI user ID, CSRF token and generic flash messages are in the signed cookie. Logout revokes that session. Sensitive responses use `Cache-Control: no-store`.
- HTTPS-only, HTTP-only, SameSite cookies are the default. All POST forms require CSRF tokens. Authentication has a shared SQLite fixed-window per-client-IP throttle. Configure the deployment's trusted proxy and edge rate limiting appropriately; the app does not trust client-supplied forwarding headers.
- Account IDs (including CSV, expense and EMI routes), transfer destinations and linked EMIs are checked against the authenticated user's ownership. Debits and transfers update balances and transactions in one commit; stale encrypted balance snapshots cause a conflict instead of silently overwriting concurrent changes. Monetary writes use two-decimal arithmetic, with legacy balances rounded to two decimals when updated; existing encrypted historical transactions are not rewritten. CSV import rejects the entire batch if invalid or overdrawn.
- Plaintext JSON export (accounts and transactions only) and deleting the active vault require the Special Key again. The recovery screen does not claim to send email. No recovery mechanism for lost keys is implemented. Deleting active records does not guarantee removal from backups.
- Chart and icon scripts use fixed versions and Subresource Integrity. The browser still loads external assets; self-host them before a stricter privacy deployment.

## Setup (SQLite, Python 3.12)

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
python -c "import secrets; print(secrets.token_hex(32))"
```

Set `SECRET_KEY` in `.env` to the generated unique value. Never commit `.env` or use a shared/default secret. Set `MMM_DATABASE_URI` only if a different SQLite database path is intended. The default is `instance/mmm_secure.db`. SQLite 3.35+ is required for the throttle's atomic upsert.

For a **new empty database**:

```bash
python migrate_security.py
```

Use HTTPS in production with a proper WSGI server, debug disabled, a configured trusted reverse proxy and a private database directory. Local loopback development only: set `MMM_ALLOW_INSECURE_LOCAL_HTTP=1` in `.env`, then `python app.py` and open http://127.0.0.1:5000. Never set that flag on a deployed site.

## Existing database migration (review before deployment)

1. Stop writes and make a consistent, securely stored backup of the existing SQLite database and configuration. Confirm you have a tested restore procedure. First rehearse on a private throwaway copy with synthetic or otherwise appropriately authorized data; never commit a database to Git.
2. Use the branch's dependencies. Confirm `MMM_DATABASE_URI` resolves to the intended database. Rotate the previously configured Flask signing secret to a new random one, invalidating old signed sessions; the financial encryption derivation is unchanged.
3. Run `python migrate_security.py`. It adds the nullable `user.key_verifier` column if absent and creates the new authentication/throttle tables without dropping existing tables. It is idempotent for the schema at the base commit. **Do not run or import `rebuild_db.py`, which resets the database.** Older schemas missing other fields need separate migration review.
4. Verify successful unlock and account balances on the backup copy; only then plan an actual rollout. Existing vaults with encrypted account records are verified against the ciphertext on their next correct unlock and get a verifier without re-encrypting records. An empty legacy vault has no prior cryptographic proof of the correct key; it fails closed and needs an administrator-assisted, explicitly authorized migration/re-enrollment. No automatic deletion or takeover is performed.
5. Keep old backups protected. Existing browser cookies may have held derived keys before this patch; invalidating cookies does not undo previous key exposure. Evaluate whether any user's Special Key and encrypted data needs controlled rotation. Do not migrate or rotate actual financial records blindly.

## Test safely

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

The suite creates a fixture-owned temporary SQLite database, checks the engine path before schema creation or deletion, suppresses mail and uses synthetic records only. It exercises migration, wrong-key rejection, legacy unlock, server-side session revocation and expiry, CSRF, account and EMI isolation, balance validation, atomic transfers, concurrent debits, CSV rollback, export/delete reauthentication and login throttling.

## Scope and remaining risks

MMM uses PBKDF2-HMAC and Fernet authenticated encryption. Financial fields are encrypted at rest, but the server derives keys and can decrypt while the vault is unlocked; it is **not zero-knowledge**. The original Special Key is never stored in plaintext. Existing key derivation parameters are retained for compatibility. The email is a vault identifier, not a verified email identity; self-registration does not establish email ownership. Before opening registration to the public, add verified identity or an invitation workflow, review third-party assets, session and key management, rate limiting across deployment instances, audit and backup policies, and perform independent security testing. The fixed-window throttle is not a replacement for network-level abuse protection. An immutable ledger, import deduplication, encrypted full-history export, bank integrations and live updates across devices remain future work. A successful transaction already redirects to the refreshed dashboard; a same-origin partial refresh can be a later convenience improvement without requiring WebSockets or sharing financial data externally.

---
Built with ❤️ by Pynfinity - Santoshtvk
