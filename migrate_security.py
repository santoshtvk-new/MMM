"""Explicit additive migration. Never reset existing tables. Back up first."""
from sqlalchemy import inspect, text
from app import app, db
import models


def migrate():
    with app.app_context():
        with db.engine.begin() as conn:
            inspector = inspect(conn)
            if inspector.has_table('user') and 'key_verifier' not in {c['name'] for c in inspector.get_columns('user')}:
                conn.execute(text('ALTER TABLE "user" ADD COLUMN key_verifier TEXT'))
        db.create_all()


if __name__ == '__main__':
    migrate()
    print('Security schema ready; existing records retained.')
