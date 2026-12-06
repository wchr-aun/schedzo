import sqlite3
from datetime import datetime, timedelta, timezone
from hashlib import sha256

import pytest
from alembic import command
from alembic.config import Config

from app.db.models import AppSession, MonzoCredential, UsedAppRefreshToken
from app.domain.connection import ConnectionStatus
from app.db.session import create_database_engine, create_session_factory
from app.services.token_crypto import decrypt_token


def test_existing_plaintext_and_refresh_sessions_upgrade_safely(
    tmp_path, monkeypatch, settings
):
    path = tmp_path / "migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", settings.token_encryption_key)
    monkeypatch.setattr("app.config.ENV_FILE", tmp_path / "missing.env")
    config = Config("alembic.ini")
    command.upgrade(config, "0004_add_session_version")
    marker = "SYNTHETIC_LEGACY_ACCESS_TOKEN_FOR_MIGRATION"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO monzo_credentials (user_id, access_token, refresh_token, token_type, expires_at, updated_at, session_version) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "legacy-user",
                marker,
                "SYNTHETIC_LEGACY_REFRESH",
                "Bearer",
                (now + timedelta(hours=1)).isoformat(),
                now.isoformat(),
                1,
            ),
        )
    assert marker.encode() in path.read_bytes()
    command.upgrade(config, "0007_create_app_sessions")
    old_hash = sha256(b"synthetic-old-refresh").hexdigest()
    current_hash = sha256(b"synthetic-current-refresh").hexdigest()
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO app_sessions (session_id, user_id, session_version, refresh_token_hash, previous_refresh_token_hash, expires_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "legacy-session",
                "legacy-user",
                1,
                current_hash,
                old_hash,
                (now + timedelta(days=60)).isoformat(),
                now.isoformat(),
                now.isoformat(),
            ),
        )
    command.upgrade(config, "0014_scrub_sqlite_remnants")
    revoked_hash = sha256(b"synthetic-revoked-refresh").hexdigest()
    with sqlite3.connect(path) as db:
        db.execute(
            "UPDATE app_sessions SET expires_at = ?, absolute_expires_at = ? WHERE session_id = ?",
            (
                (now - timedelta(days=1)).isoformat(),
                (now - timedelta(days=1)).isoformat(),
                "legacy-session",
            ),
        )
        db.execute(
            "INSERT INTO app_sessions (session_id, user_id, session_version, refresh_token_hash, expires_at, absolute_expires_at, revoked_at, created_at, updated_at) SELECT ?, user_id, session_version, ?, expires_at, absolute_expires_at, ?, created_at, updated_at FROM app_sessions WHERE session_id = ?",
            ("revoked-session", revoked_hash, now.isoformat(), "legacy-session"),
        )
        db.execute(
            "INSERT INTO app_sessions (session_id, user_id, session_version, refresh_token_hash, expires_at, absolute_expires_at, created_at, updated_at) SELECT ?, user_id, session_version, ?, expires_at, absolute_expires_at, created_at, ? FROM app_sessions WHERE session_id = ?",
            (
                "inactive-session",
                sha256(b"synthetic-inactive-refresh").hexdigest(),
                (now - timedelta(days=61)).isoformat(),
                "legacy-session",
            ),
        )
    command.upgrade(config, "head")
    assert marker.encode() not in path.read_bytes()
    with sqlite3.connect(path) as db:
        credential_columns = {
            column[1] for column in db.execute("PRAGMA table_info(monzo_credentials)")
        }
    assert "scheduling_paused" not in credential_columns
    engine = create_database_engine(f"sqlite:///{path}")
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA secure_delete").scalar() == 1
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    with create_session_factory(engine)() as session:
        credential = session.get(MonzoCredential, "legacy-user")
        assert decrypt_token(credential.access_token, settings) == marker
        assert credential.connection_status == ConnectionStatus.CONNECTED
        app_session = session.get(AppSession, "legacy-session")
        assert app_session.refresh_token_hash == current_hash
        assert app_session.revoked_at is None
        assert not hasattr(app_session, "absolute_expires_at")
        assert app_session.expires_at == now + timedelta(days=60)
        assert session.get(UsedAppRefreshToken, old_hash).session_id == "legacy-session"
    from app.services.sessions import rotate_app_refresh_token

    factory = create_session_factory(engine)
    with factory() as session:
        assert session.get(
            AppSession, "inactive-session"
        ).expires_at == now - timedelta(days=1)
    assert (
        rotate_app_refresh_token("synthetic-inactive-refresh", factory, settings)
        is None
    )
    assert (
        rotate_app_refresh_token("synthetic-revoked-refresh", factory, settings) is None
    )
    rotated = rotate_app_refresh_token("synthetic-current-refresh", factory, settings)
    assert rotated is not None and rotated.refresh_expires_in == 60 * 86400
    assert rotate_app_refresh_token("synthetic-old-refresh", factory, settings) is None
    # Reuse must still revoke the current session after migration.
    assert (
        rotate_app_refresh_token("synthetic-current-refresh", factory, settings) is None
    )
    engine.dispose()


def test_first_login_and_schedule_work_with_hardened_foreign_keys(tmp_path, settings):
    from fastapi.testclient import TestClient

    from app.db.models import Base
    from app.main import create_app
    from app.schemas.monzo import MonzoTokenResponse
    from app.services.sessions import issue_app_session
    from tests.integration.test_security_races import BODY

    engine = create_database_engine(f"sqlite:///{tmp_path / 'hardened.db'}")
    Base.metadata.create_all(engine)
    with TestClient(
        create_app(settings, engine=engine),
        headers={"X-BFF-API-Key": settings.bff_api_key},
    ) as client:
        pair = issue_app_session(
            MonzoTokenResponse(
                user_id="new-user", access_token="synthetic-token", expires_in=3600
            ),
            client.app.state.resources.session_factory,
            settings,
        )
        headers = {"Authorization": f"Bearer {pair.access_token}"}
        assert (
            client.post("/schedule-transfer", headers=headers, json=BODY).status_code
            == 200
        )
        assert (
            client.post(
                "/auth/refresh", json={"refreshToken": pair.refresh_token}
            ).status_code
            == 200
        )
        assert client.post("/disconnect", headers=headers).status_code == 204
    engine.dispose()


def test_skipped_status_migration_allows_skipped_and_downgrades_to_cancelled(
    tmp_path, monkeypatch, settings
):
    path = tmp_path / "skipped.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", settings.token_encryption_key)
    monkeypatch.setattr("app.config.ENV_FILE", tmp_path / "missing.env")
    config = Config("alembic.ini")
    command.upgrade(config, "0018_skipped_transfer_status")
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO monzo_credentials (user_id, access_token_ciphertext, token_type, expires_at, updated_at, session_version) VALUES (?, ?, ?, ?, ?, ?)",
            ("user", "ciphertext", "Bearer", now, now, 0),
        )
        db.execute(
            "INSERT INTO scheduled_transfer_setups (setup_id, user_id, date, hour, minute, interval, type, amount, pot_id, account_id, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("setup", "user", "2030-01-30", 9, 15, "weekly", "deposit", 100, "pot", "account", "active", now),
        )
        db.execute(
            "INSERT INTO scheduled_transfers (transfer_id, setup_id, scheduled_for, created_at, status) VALUES (?, ?, ?, ?, ?)",
            ("transfer", "setup", now, now, "skipped"),
        )

    command.downgrade(config, "0017_connection_status")

    with sqlite3.connect(path) as db:
        assert db.execute("SELECT status FROM scheduled_transfers").fetchone() == (
            "cancelled",
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE scheduled_transfers SET status = 'skipped'")


def test_month_end_offset_migration_keeps_existing_setups_on_their_date(
    tmp_path, monkeypatch, settings
):
    path = tmp_path / "month-end.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", settings.token_encryption_key)
    monkeypatch.setattr("app.config.ENV_FILE", tmp_path / "missing.env")
    config = Config("alembic.ini")
    command.upgrade(config, "0018_skipped_transfer_status")
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO scheduled_transfer_setups (setup_id, user_id, date, hour, minute, interval, type, amount, pot_id, account_id, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "legacy-setup",
                "legacy-user",
                "2030-01-30",
                9,
                15,
                "monthly",
                "deposit",
                100,
                "pot",
                "account",
                "active",
                datetime.now(timezone.utc).isoformat(),
            ),
        )

    command.upgrade(config, "head")

    with sqlite3.connect(path) as db:
        assert (
            db.execute(
                "SELECT month_end_offset FROM scheduled_transfer_setups"
            ).fetchone()
            == (None,)
        )
        for interval, offset in (("monthly", 4), ("weekly", 0)):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    "UPDATE scheduled_transfer_setups SET interval = ?, month_end_offset = ?",
                    (interval, offset),
                )
    command.downgrade(config, "0018_skipped_transfer_status")
    with sqlite3.connect(path) as db:
        columns = {
            column[1]
            for column in db.execute("PRAGMA table_info(scheduled_transfer_setups)")
        }
    assert "month_end_offset" not in columns


def test_transfer_amount_migration_backfills_executed_history(
    tmp_path, monkeypatch, settings
):
    path = tmp_path / "transfer-amount.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", settings.token_encryption_key)
    monkeypatch.setattr("app.config.ENV_FILE", tmp_path / "missing.env")
    config = Config("alembic.ini")
    command.upgrade(config, "0019_month_end_offset")
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO scheduled_transfer_setups (setup_id, user_id, date, hour, minute, interval, type, amount, pot_id, account_id, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "setup",
                "user",
                "2030-01-30",
                9,
                15,
                "daily",
                "deposit",
                100,
                "pot",
                "account",
                "active",
                now,
            ),
        )
        db.executemany(
            "INSERT INTO scheduled_transfers (transfer_id, setup_id, scheduled_for, created_at, status) VALUES (?, 'setup', ?, ?, ?)",
            [(status, now, now, status) for status in ("completed", "pending")],
        )

    command.upgrade(config, "head")

    with sqlite3.connect(path) as db:
        rows = db.execute(
            "SELECT status, amount FROM scheduled_transfers ORDER BY status"
        ).fetchall()
    assert rows == [("completed", 100), ("pending", None)]
    command.downgrade(config, "0019_month_end_offset")


def test_payment_trigger_migration_creates_constrained_tables_and_downgrades(
    tmp_path, monkeypatch, settings
):
    path = tmp_path / "payment-triggers.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", settings.token_encryption_key)
    monkeypatch.setattr("app.config.ENV_FILE", tmp_path / "missing.env")
    config = Config("alembic.ini")
    command.upgrade(config, "0020_transfer_amount")
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO monzo_credentials (user_id, access_token_ciphertext, token_type, expires_at, updated_at, session_version) VALUES ('user', '', 'Bearer', ?, ?, 0)",
            (now, now),
        )

    command.upgrade(config, "0021_payment_triggers")

    rule = "INSERT INTO payment_trigger_rules (rule_id, user_id, account_id, pot_id, amount_type, amount, percentage, match_text, min_payment_amount, status, created_at, updated_at) VALUES (?, 'user', 'acc', 'pot', ?, ?, ?, NULL, ?, ?, ?, ?)"
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute(rule, ("fixed", "fixed", 500, None, None, "active", now, now))
        db.execute(rule, ("percent", "percentage", None, 100, 1, "deactivated", now, now))
        db.execute(
            "INSERT INTO monzo_webhooks (webhook_registration_id, user_id, account_id, monzo_webhook_id, token_hash, created_at) VALUES ('reg', 'user', 'acc', 'webhook', ?, ?)",
            ("a" * 64, now),
        )
        assert db.execute(
            "SELECT status FROM monzo_webhooks WHERE webhook_registration_id = 'reg'"
        ).fetchone() == ("active",)
        db.execute(
            "UPDATE monzo_webhooks SET status = 'delete_pending' WHERE webhook_registration_id = 'reg'"
        )
        execution = "INSERT INTO payment_trigger_executions (execution_id, rule_id, monzo_transaction_id, incoming_amount, deposit_amount, status, created_at) VALUES (?, 'fixed', ?, ?, ?, ?, ?)"
        db.execute(execution, ("execution", "tx", 1000, 500, "completed", now))
        db.execute(execution, ("execution_unknown", "tx_unknown", 1000, 500, "unknown", now))
    invalid = [
        (rule, ("bad", "fixed", 500, 10, None, "active", now, now)),
        (rule, ("bad", "fixed", 0, None, None, "active", now, now)),
        (rule, ("bad", "percentage", None, 101, None, "active", now, now)),
        (rule, ("bad", "percentage", 5, 10, None, "active", now, now)),
        (rule, ("bad", "fixed", 500, None, 0, "active", now, now)),
        (rule, ("bad", "fixed", 500, None, None, "paused", now, now)),
        # A rule must carry the value its amount type needs.
        (rule, ("bad", "fixed", None, None, None, "active", now, now)),
        (rule, ("bad", "percentage", None, None, None, "active", now, now)),
        (
            "INSERT INTO monzo_webhooks (webhook_registration_id, user_id, account_id, monzo_webhook_id, token_hash, status, created_at) VALUES ('reg3', 'user', 'acc3', 'webhook3', ?, 'paused', ?)",
            ("c" * 64, now),
        ),
        (rule, ("bad", "other", 500, None, None, "active", now, now)),
        (execution, ("duplicate", "tx", 1000, 500, "completed", now)),
        (execution, ("bad", "tx2", 0, 500, "completed", now)),
        (execution, ("bad", "tx2", 1000, 0, "completed", now)),
        (execution, ("bad", "tx2", 1000, 500, "pending", now)),
        (
            "INSERT INTO monzo_webhooks (webhook_registration_id, user_id, account_id, monzo_webhook_id, token_hash, created_at) VALUES ('reg2', 'user', 'acc', 'webhook2', ?, ?)",
            ("b" * 64, now),
        ),
    ]
    for statement, values in invalid:
        with sqlite3.connect(path) as db, pytest.raises(sqlite3.IntegrityError):
            db.execute(statement, values)

    command.downgrade(config, "0020_transfer_amount")
    with sqlite3.connect(path) as db:
        tables = {
            row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert not {
        "monzo_webhooks",
        "payment_trigger_rules",
        "payment_trigger_executions",
    } & tables
    command.upgrade(config, "head")
