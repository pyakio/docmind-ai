"""SQLAlchemy database engine, session factory, migrations, and session dependencies."""

from datetime import datetime, timezone
import os
import re
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from app.core.config import settings, validate_recovery_channel_for_migration
from app.db.base import Base

GOOGLE_SUB_INDEX_NAME = "ix_users_google_sub"
EMAIL_CI_INDEX_NAME = "ux_users_email_lower"
SCHEMA_MIGRATIONS_TABLE = "schema_migrations"
PASSWORD_RESET_MIGRATION_ID = "2026_12_users_password_reset_required_v1"
LEGACY_JWT_REVOCATION_MIGRATION_ID = "2026_12_users_revoke_legacy_jwt_v1"
_PG_PASSWORD_RESET_MIGRATION_LOCK_KEY = 846291045123456789
_PG_LEGACY_JWT_REVOCATION_LOCK_KEY = 846291045123456790
_PG_EMAIL_CI_INDEX_LOCK_KEY = 846291045123456791

# Ensure sqlite database parent directory exists if using SQLite
if "sqlite" in settings.DATABASE_URL:
    db_file_path = settings.DATABASE_URL.replace("sqlite:///", "")
    os.makedirs(os.path.dirname(os.path.abspath(db_file_path)), exist_ok=True)

engine = create_engine(
    settings.DATABASE_URL,
    connect_args={"check_same_thread": False} if "sqlite" in settings.DATABASE_URL else {}
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _index_covers_all_google_subs(idx: dict) -> bool:
    """Return True if a reflected index is unique on google_sub with full non-null coverage."""
    if not idx.get("unique") or idx.get("column_names") != ["google_sub"]:
        return False

    dialect_options = idx.get("dialect_options") or {}
    for key, value in dialect_options.items():
        if key.endswith("_where") and value is not None:
            normalized = " ".join(str(value).strip("() ").lower().split())
            if normalized != "google_sub is not null":
                return False
    return True


def _add_column_if_missing(
    conn,
    table_name: str,
    column_name: str,
    column_type_sql: str,
    dialect_name: str,
) -> None:
    """Add a column idempotently, tolerating concurrent startup races across processes."""
    if dialect_name == "postgresql":
        conn.exec_driver_sql(
            f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_type_sql}"
        )
        return

    existing_cols = {col["name"] for col in inspect(conn).get_columns(table_name)}
    if column_name in existing_cols:
        return

    try:
        conn.exec_driver_sql(
            f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type_sql}"
        )
    except DBAPIError:
        refreshed_cols = {col["name"] for col in inspect(conn).get_columns(table_name)}
        if column_name in refreshed_cols:
            return
        raise


def ensure_users_google_sub_column(target_engine) -> None:
    """Idempotently ensure `users.google_sub` and its full unique index exist on any SQL backend.

    Uses SQLAlchemy inspection rather than SQLite-only PRAGMAs so existing users tables
    are migrated safely on SQLite as well as non-SQLite databases without dropping rows.
    """
    with target_engine.begin() as conn:
        inspector = inspect(conn)
        if not inspector.has_table("users"):
            return

        _add_column_if_missing(
            conn, "users", "google_sub", "VARCHAR", target_engine.dialect.name
        )

        existing_indexes = {idx["name"]: idx for idx in inspector.get_indexes("users")}
        if GOOGLE_SUB_INDEX_NAME in existing_indexes:
            if not _index_covers_all_google_subs(existing_indexes[GOOGLE_SUB_INDEX_NAME]):
                raise RuntimeError(
                    f"Existing index '{GOOGLE_SUB_INDEX_NAME}' on users.google_sub "
                    "does not enforce full uniqueness over all non-null values."
                )
        else:
            # Check whether a backend-created unique constraint or full unique index already covers google_sub
            unique_constraints = inspector.get_unique_constraints("users")
            has_unique_constraint = any(
                uc.get("column_names") == ["google_sub"] for uc in unique_constraints
            )
            has_other_full_unique_index = any(
                _index_covers_all_google_subs(idx)
                for idx in existing_indexes.values()
            )
            if not has_unique_constraint and not has_other_full_unique_index:
                conn.exec_driver_sql(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS {GOOGLE_SUB_INDEX_NAME} ON users (google_sub)"
                )


def ensure_documents_lease_columns(target_engine) -> None:
    """Idempotently add ingestion lease columns to existing documents tables.

    Uses SQLAlchemy inspection so existing rows remain intact on both SQLite
    and non-SQLite backends without destructive table rebuilds.
    """
    datetime_sql_type = "DATETIME" if target_engine.dialect.name == "sqlite" else "TIMESTAMP"
    with target_engine.begin() as conn:
        inspector = inspect(conn)
        if not inspector.has_table("documents"):
            return

        _add_column_if_missing(
            conn, "documents", "ingestion_job_token", "VARCHAR", target_engine.dialect.name
        )
        _add_column_if_missing(
            conn, "documents", "lease_expires_at", datetime_sql_type, target_engine.dialect.name
        )


def _ambiguous_password_reset_migration_error() -> RuntimeError:
    return RuntimeError(
        "Ambiguous database migration state detected: 'users.password_reset_required' "
        f"exists with existing user rows, but completion marker '{PASSWORD_RESET_MIGRATION_ID}' "
        f"is missing from '{SCHEMA_MIGRATIONS_TABLE}'. Refusing to guess which accounts "
        "predate the Wave 2 password fix. Recovery steps: inspect 'users.password_reset_required', "
        "set it to TRUE (1) for all accounts created before the full-length PBKDF2 hashing fix "
        "(leaving newer accounts FALSE/0), ensure the tracking table exists with "
        f"CREATE TABLE IF NOT EXISTS {SCHEMA_MIGRATIONS_TABLE} "
        "(id VARCHAR(128) PRIMARY KEY, applied_at VARCHAR(64) NOT NULL); "
        f"and then record ('{PASSWORD_RESET_MIGRATION_ID}', '<UTC ISO timestamp>') in "
        f"'{SCHEMA_MIGRATIONS_TABLE}'."
    )


def _missing_column_with_marker_error() -> RuntimeError:
    return RuntimeError(
        f"Inconsistent database migration state: completion marker '{PASSWORD_RESET_MIGRATION_ID}' "
        f"is present in '{SCHEMA_MIGRATIONS_TABLE}', but column 'users.password_reset_required' "
        "is missing. Verify database schema integrity and restore from backup or repair the schema "
        "before restarting."
    )


def _ensure_password_reset_required_sqlite(
    target_engine, applied_at: str, settings_obj=None
) -> None:
    """Run the password_reset_required migration atomically on SQLite with transactional DDL.

    Python's default sqlite3 isolation_level commits implicitly before DDL statements.
    Switching the raw DBAPI connection to isolation_level=None for this critical section
    and issuing explicit BEGIN IMMEDIATE / COMMIT / ROLLBACK ensures the write lock is
    acquired before reading migration state and that CREATE TABLE, ALTER TABLE, UPDATE,
    and completion-marker INSERT all commit or roll back atomically together.
    """
    active_settings = settings_obj if settings_obj is not None else settings
    raw_conn = target_engine.raw_connection()
    driver = raw_conn.driver_connection
    prev_isolation_level = driver.isolation_level
    try:
        if driver.in_transaction:
            raise RuntimeError(
                "Refusing to run password_reset_required migration on a SQLite connection "
                "with an active transaction."
            )
        driver.isolation_level = None
        driver.execute("BEGIN IMMEDIATE")
        try:
            has_users = (
                driver.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'"
                ).fetchone()
                is not None
            )
            if not has_users:
                driver.execute("COMMIT")
                return

            driver.execute(
                f"CREATE TABLE IF NOT EXISTS {SCHEMA_MIGRATIONS_TABLE} ("
                "id VARCHAR(128) PRIMARY KEY, "
                "applied_at VARCHAR(64) NOT NULL"
                ")"
            )

            marker_row = driver.execute(
                f"SELECT id FROM {SCHEMA_MIGRATIONS_TABLE} WHERE id = ?",
                (PASSWORD_RESET_MIGRATION_ID,),
            ).fetchone()
            user_columns = {row[1] for row in driver.execute("PRAGMA table_info(users)").fetchall()}

            if marker_row is not None:
                if "password_reset_required" not in user_columns:
                    raise _missing_column_with_marker_error()
                driver.execute("COMMIT")
                return

            if "password_reset_required" not in user_columns:
                existing_user_count = driver.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                if existing_user_count > 0:
                    validate_recovery_channel_for_migration(active_settings)
                driver.execute(
                    "ALTER TABLE users ADD COLUMN password_reset_required BOOLEAN NOT NULL DEFAULT 0"
                )
                if "token_version" not in user_columns:
                    driver.execute(
                        "ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0"
                    )
                if existing_user_count > 0:
                    # Flag legacy accounts AND increment token_version atomically so
                    # pre-upgrade JWTs (no 'ver' claim -> 0) are revoked immediately (CWE-613).
                    driver.execute(
                        "UPDATE users SET password_reset_required = 1, "
                        "token_version = COALESCE(token_version, 0) + 1"
                    )
                driver.execute(
                    f"INSERT INTO {SCHEMA_MIGRATIONS_TABLE} (id, applied_at) VALUES (?, ?)",
                    (PASSWORD_RESET_MIGRATION_ID, applied_at),
                )
                driver.execute(
                    f"INSERT OR IGNORE INTO {SCHEMA_MIGRATIONS_TABLE} (id, applied_at) VALUES (?, ?)",
                    (LEGACY_JWT_REVOCATION_MIGRATION_ID, applied_at),
                )
                driver.execute("COMMIT")
                return

            user_count = driver.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            if user_count == 0:
                driver.execute(
                    f"INSERT INTO {SCHEMA_MIGRATIONS_TABLE} (id, applied_at) VALUES (?, ?)",
                    (PASSWORD_RESET_MIGRATION_ID, applied_at),
                )
                driver.execute("COMMIT")
                return

            raise _ambiguous_password_reset_migration_error()
        except Exception:
            if driver.in_transaction:
                driver.execute("ROLLBACK")
            raise
    finally:
        driver.isolation_level = prev_isolation_level
        raw_conn.close()


def ensure_users_password_reset_required_column(target_engine, settings_obj=None) -> None:
    """Atomically and idempotently add users.password_reset_required and flag legacy accounts.

    Pre-existing accounts created before Wave 2 had passwords truncated to 72 characters
    during hashing, and hashes cannot reveal whether the original password was longer.
    A completion marker in `schema_migrations` ensures interrupted or ambiguous migrations
    never silently leave legacy accounts unflagged or blindly flag newly created accounts.
    Refuses to flag existing accounts unless a deliverable recovery channel is configured.
    """
    active_settings = settings_obj if settings_obj is not None else settings
    applied_at = datetime.now(timezone.utc).isoformat()
    if target_engine.dialect.name == "sqlite":
        _ensure_password_reset_required_sqlite(target_engine, applied_at, active_settings)
        return

    with target_engine.begin() as conn:
        if target_engine.dialect.name == "postgresql":
            conn.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": _PG_PASSWORD_RESET_MIGRATION_LOCK_KEY},
            )

        inspector = inspect(conn)
        if not inspector.has_table("users"):
            return

        conn.exec_driver_sql(
            f"CREATE TABLE IF NOT EXISTS {SCHEMA_MIGRATIONS_TABLE} ("
            "id VARCHAR(128) PRIMARY KEY, "
            "applied_at VARCHAR(64) NOT NULL"
            ")"
        )

        marker_row = conn.execute(
            text(f"SELECT id FROM {SCHEMA_MIGRATIONS_TABLE} WHERE id = :id"),
            {"id": PASSWORD_RESET_MIGRATION_ID},
        ).fetchone()
        user_columns = {col["name"] for col in inspector.get_columns("users")}

        if marker_row is not None:
            if "password_reset_required" not in user_columns:
                raise _missing_column_with_marker_error()
            return

        if "password_reset_required" not in user_columns:
            existing_user_count = conn.execute(text("SELECT COUNT(*) FROM users")).scalar() or 0
            if existing_user_count > 0:
                validate_recovery_channel_for_migration(active_settings)
            conn.exec_driver_sql(
                "ALTER TABLE users ADD COLUMN password_reset_required BOOLEAN NOT NULL DEFAULT FALSE"
            )
            if "token_version" not in user_columns:
                conn.exec_driver_sql(
                    "ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0"
                )
            if existing_user_count > 0:
                conn.exec_driver_sql(
                    "UPDATE users SET password_reset_required = TRUE, "
                    "token_version = COALESCE(token_version, 0) + 1"
                )
            conn.execute(
                text(
                    f"INSERT INTO {SCHEMA_MIGRATIONS_TABLE} (id, applied_at) "
                    "VALUES (:id, :applied_at)"
                ),
                {"id": PASSWORD_RESET_MIGRATION_ID, "applied_at": applied_at},
            )
            existing_rev = conn.execute(
                text(f"SELECT id FROM {SCHEMA_MIGRATIONS_TABLE} WHERE id = :id"),
                {"id": LEGACY_JWT_REVOCATION_MIGRATION_ID},
            ).fetchone()
            if existing_rev is None:
                conn.execute(
                    text(
                        f"INSERT INTO {SCHEMA_MIGRATIONS_TABLE} (id, applied_at) "
                        "VALUES (:id, :applied_at)"
                    ),
                    {"id": LEGACY_JWT_REVOCATION_MIGRATION_ID, "applied_at": applied_at},
                )
            return

        user_count = conn.execute(text("SELECT COUNT(*) FROM users")).scalar() or 0
        if user_count == 0:
            conn.execute(
                text(
                    f"INSERT INTO {SCHEMA_MIGRATIONS_TABLE} (id, applied_at) "
                    "VALUES (:id, :applied_at)"
                ),
                {"id": PASSWORD_RESET_MIGRATION_ID, "applied_at": applied_at},
            )
            return

        raise _ambiguous_password_reset_migration_error()


def ensure_users_token_version_column(target_engine) -> None:
    """Idempotently add users.token_version (default 0) for JWT revocation (CWE-613)."""
    with target_engine.begin() as conn:
        inspector = inspect(conn)
        if not inspector.has_table("users"):
            return

        _add_column_if_missing(
            conn,
            "users",
            "token_version",
            "INTEGER NOT NULL DEFAULT 0",
            target_engine.dialect.name,
        )


def _ensure_legacy_jwt_revocation_sqlite(target_engine, applied_at: str) -> None:
    raw_conn = target_engine.raw_connection()
    driver = raw_conn.driver_connection
    prev_isolation_level = driver.isolation_level
    try:
        if driver.in_transaction:
            raise RuntimeError(
                "Refusing to run legacy JWT revocation migration on a SQLite connection "
                "with an active transaction."
            )
        driver.isolation_level = None
        driver.execute("BEGIN IMMEDIATE")
        try:
            has_users = (
                driver.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'"
                ).fetchone()
                is not None
            )
            if not has_users:
                driver.execute("COMMIT")
                return

            driver.execute(
                f"CREATE TABLE IF NOT EXISTS {SCHEMA_MIGRATIONS_TABLE} ("
                "id VARCHAR(128) PRIMARY KEY, "
                "applied_at VARCHAR(64) NOT NULL"
                ")"
            )
            rev_marker = driver.execute(
                f"SELECT id FROM {SCHEMA_MIGRATIONS_TABLE} WHERE id = ?",
                (LEGACY_JWT_REVOCATION_MIGRATION_ID,),
            ).fetchone()
            if rev_marker is not None:
                driver.execute("COMMIT")
                return

            user_columns = {row[1] for row in driver.execute("PRAGMA table_info(users)").fetchall()}
            if "token_version" not in user_columns:
                driver.execute(
                    "ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0"
                )

            pw_marker = driver.execute(
                f"SELECT id FROM {SCHEMA_MIGRATIONS_TABLE} WHERE id = ?",
                (PASSWORD_RESET_MIGRATION_ID,),
            ).fetchone()
            if pw_marker is not None and "password_reset_required" in user_columns:
                # Only revoke accounts flagged by the forced password-reset migration;
                # leave newly registered accounts (password_reset_required = 0) untouched.
                driver.execute(
                    "UPDATE users SET token_version = COALESCE(token_version, 0) + 1 "
                    "WHERE password_reset_required = 1"
                )

            driver.execute(
                f"INSERT INTO {SCHEMA_MIGRATIONS_TABLE} (id, applied_at) VALUES (?, ?)",
                (LEGACY_JWT_REVOCATION_MIGRATION_ID, applied_at),
            )
            driver.execute("COMMIT")
        except Exception:
            if driver.in_transaction:
                driver.execute("ROLLBACK")
            raise
    finally:
        driver.isolation_level = prev_isolation_level
        raw_conn.close()


def ensure_legacy_jwt_revocation_migration(target_engine) -> None:
    """One-time atomic migration revoking pre-upgrade JWTs for flagged reset-required accounts.

    Handles databases where PASSWORD_RESET_MIGRATION_ID was already recorded before
    token_version bumping was bundled into that migration. Idempotent and concurrency-safe.
    """
    applied_at = datetime.now(timezone.utc).isoformat()
    if target_engine.dialect.name == "sqlite":
        _ensure_legacy_jwt_revocation_sqlite(target_engine, applied_at)
        return

    with target_engine.begin() as conn:
        if target_engine.dialect.name == "postgresql":
            conn.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": _PG_LEGACY_JWT_REVOCATION_LOCK_KEY},
            )

        inspector = inspect(conn)
        if not inspector.has_table("users"):
            return

        conn.exec_driver_sql(
            f"CREATE TABLE IF NOT EXISTS {SCHEMA_MIGRATIONS_TABLE} ("
            "id VARCHAR(128) PRIMARY KEY, "
            "applied_at VARCHAR(64) NOT NULL"
            ")"
        )
        rev_marker = conn.execute(
            text(f"SELECT id FROM {SCHEMA_MIGRATIONS_TABLE} WHERE id = :id"),
            {"id": LEGACY_JWT_REVOCATION_MIGRATION_ID},
        ).fetchone()
        if rev_marker is not None:
            return

        user_columns = {col["name"] for col in inspector.get_columns("users")}
        if "token_version" not in user_columns:
            conn.exec_driver_sql(
                "ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0"
            )

        pw_marker = conn.execute(
            text(f"SELECT id FROM {SCHEMA_MIGRATIONS_TABLE} WHERE id = :id"),
            {"id": PASSWORD_RESET_MIGRATION_ID},
        ).fetchone()
        if pw_marker is not None and "password_reset_required" in user_columns:
            conn.exec_driver_sql(
                "UPDATE users SET token_version = COALESCE(token_version, 0) + 1 "
                "WHERE password_reset_required = TRUE"
            )

        conn.execute(
            text(
                f"INSERT INTO {SCHEMA_MIGRATIONS_TABLE} (id, applied_at) "
                "VALUES (:id, :applied_at)"
            ),
            {"id": LEGACY_JWT_REVOCATION_MIGRATION_ID, "applied_at": applied_at},
        )


_LOWER_TRIM_EMAIL_INDEX_RE = re.compile(
    r"^create\s+unique\s+index\s+(?:if\s+not\s+exists\s+)?(?:\"?[\w.]+\"?\s+)"
    r"on\s+(?:\"?[\w]+\"?\.)?\"?users\"?\s*(?:using\s+btree\s*)?"
    r"\(\s*lower\s*\(\s*(?:btrim\s*\(|trim\s*\(\s*(?:both\s+from\s+)?)"
    r"\s*(?:\(\s*\"?email\"?\s*\)|\"?email\"?)(?:\s*::\s*text)?\s*\)\s*\)\s*\)\s*;?\s*$",
    re.IGNORECASE,
)


def _index_covers_lower_trim_email(index_sql: str) -> bool:
    """Return True only when an index uniquely covers the single key LOWER(TRIM(email)) with no WHERE filter.

    Accepts SQLite (`LOWER(TRIM(email))`) and PostgreSQL-rendered forms including
    `lower(btrim((email)::text))` and PostgreSQL 14+ `lower(TRIM(BOTH FROM email))`,
    while rejecting composite, partial, non-unique, or non-equivalent trim indexes.
    """
    return bool(_LOWER_TRIM_EMAIL_INDEX_RE.fullmatch((index_sql or "").strip()))


def find_user_by_normalized_email(db, email: str, *, for_update: bool = False):
    """Find a User matching canonical Python normalize_email(email).

    Uses the indexed SQL LOWER(TRIM(email)) fast path first (with FOR UPDATE on
    PostgreSQL when requested). On SQLite builds without ICU, falls back to Python
    normalization when an existing non-ASCII uppercase address misses ASCII lower().
    """
    from sqlalchemy import func
    from app.db.models import User
    from app.schemas.auth import normalize_email

    email_norm = normalize_email(email)
    if not email_norm:
        return None

    bind = db.get_bind()
    dialect_name = bind.dialect.name if bind is not None else ""
    user_query = db.query(User).filter(func.lower(func.trim(User.email)) == email_norm)
    if for_update:
        user_query = user_query.with_for_update()
    user = user_query.first()
    if user is not None:
        return user

    if dialect_name == "sqlite" and any(ord(ch) > 127 for ch in email_norm):
        for row_id, row_email in db.query(User.id, User.email).all():
            if normalize_email(row_email) == email_norm:
                matched_query = db.query(User).filter(User.id == row_id)
                if for_update:
                    matched_query = matched_query.with_for_update()
                return matched_query.first()
    return None


def _ensure_users_email_ci_unique_index_sqlite(target_engine) -> None:
    """Atomically normalize emails, verify collisions, and create/replace ux_users_email_lower on SQLite.

    Uses Python normalize_email() for both collision detection and rewriting existing rows
    (because SQLite without ICU only lowercases ASCII characters in SQL LOWER()).
    Uses an explicit BEGIN IMMEDIATE transaction with autocommit (isolation_level=None)
    so updates, DROP INDEX, and CREATE UNIQUE INDEX commit or roll back atomically.
    """
    from app.schemas.auth import normalize_email

    raw_conn = target_engine.raw_connection()
    driver = raw_conn.driver_connection
    prev_isolation_level = driver.isolation_level
    try:
        if driver.in_transaction:
            raise RuntimeError(
                "Refusing to run email unique-index migration on a SQLite connection "
                "with an active transaction."
            )
        driver.isolation_level = None
        driver.execute("BEGIN IMMEDIATE")
        try:
            has_users = (
                driver.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'"
                ).fetchone()
                is not None
            )
            if not has_users:
                driver.execute("COMMIT")
                return

            rows = driver.execute("SELECT id, email FROM users").fetchall()
            seen_norm: set[str] = set()
            to_rewrite: list[tuple[str, int]] = []
            collision_count = 0
            for row_id, raw_email in rows:
                norm_email = normalize_email(raw_email)
                if norm_email in seen_norm:
                    collision_count += 1
                else:
                    seen_norm.add(norm_email)
                if raw_email != norm_email:
                    to_rewrite.append((norm_email, row_id))

            if collision_count > 0:
                raise RuntimeError(
                    f"FATAL: Detected {collision_count} case-insensitive duplicate email "
                    "account(s) in 'users'. Refusing to create unique index "
                    f"'{EMAIL_CI_INDEX_NAME}' or silently merge accounts. Reconcile duplicate "
                    "accounts manually before restarting."
                )

            for norm_email, row_id in to_rewrite:
                driver.execute(
                    "UPDATE users SET email = ? WHERE id = ?",
                    (norm_email, row_id),
                )

            row = driver.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
                (EMAIL_CI_INDEX_NAME,),
            ).fetchone()
            existing_sql = (row[0] or "") if row is not None else None

            if existing_sql is not None:
                if _index_covers_lower_trim_email(existing_sql):
                    driver.execute("COMMIT")
                    return
                driver.execute(f"DROP INDEX IF EXISTS {EMAIL_CI_INDEX_NAME}")

            driver.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {EMAIL_CI_INDEX_NAME} "
                "ON users (LOWER(TRIM(email)))"
            )
            driver.execute("COMMIT")
        except Exception:
            if driver.in_transaction:
                driver.execute("ROLLBACK")
            raise
    finally:
        driver.isolation_level = prev_isolation_level
        raw_conn.close()


def ensure_users_email_ci_unique_index(target_engine) -> None:
    """Enforce case-insensitive, whitespace-trimmed email uniqueness (LOWER(TRIM(email))).

    Matches the exact application normalization policy across registration, login,
    Google auth, and account recovery. Never merges, modifies, or deletes existing
    accounts and never logs email addresses.
    """
    if target_engine.dialect.name == "sqlite":
        _ensure_users_email_ci_unique_index_sqlite(target_engine)
        return

    from app.schemas.auth import normalize_email

    with target_engine.begin() as conn:
        if target_engine.dialect.name == "postgresql":
            conn.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": _PG_EMAIL_CI_INDEX_LOCK_KEY},
            )

        inspector = inspect(conn)
        if not inspector.has_table("users"):
            return

        # Detect any Unicode case-insensitive or whitespace-variant collisions in Python
        # before rewriting rows or creating/rebuilding the unique index.
        rows = conn.execute(text("SELECT id, email FROM users")).fetchall()
        seen_norm: set[str] = set()
        to_rewrite: list[tuple[str, int]] = []
        collision_count = 0
        for row_id, raw_email in rows:
            norm_email = normalize_email(raw_email)
            if norm_email in seen_norm:
                collision_count += 1
            else:
                seen_norm.add(norm_email)
            if raw_email != norm_email:
                to_rewrite.append((norm_email, row_id))

        if collision_count > 0:
            raise RuntimeError(
                f"FATAL: Detected {collision_count} case-insensitive duplicate email "
                "account(s) in 'users'. Refusing to create unique index "
                f"'{EMAIL_CI_INDEX_NAME}' or silently merge accounts. Reconcile duplicate "
                "accounts manually before restarting."
            )

        for norm_email, row_id in to_rewrite:
            conn.execute(
                text("UPDATE users SET email = :email WHERE id = :id"),
                {"email": norm_email, "id": row_id},
            )

        existing_sql = None
        if target_engine.dialect.name == "postgresql":
            row = conn.execute(
                text(
                    "SELECT i.indexdef FROM pg_indexes i "
                    "JOIN pg_namespace n ON n.nspname = i.schemaname "
                    "JOIN pg_class c ON c.relnamespace = n.oid AND c.relname = i.tablename "
                    "WHERE c.oid = to_regclass('users') AND i.indexname = :name"
                ),
                {"name": EMAIL_CI_INDEX_NAME},
            ).fetchone()
            if row is not None:
                existing_sql = row[0] or ""
        else:
            existing_indexes = {idx["name"] for idx in inspector.get_indexes("users")}
            if EMAIL_CI_INDEX_NAME in existing_indexes:
                existing_sql = "unique lower(trim(email))"

        if existing_sql is not None:
            if _index_covers_lower_trim_email(existing_sql):
                return
            # Upgrade legacy LOWER(email) index safely after zero-collision verification
            conn.exec_driver_sql(f"DROP INDEX IF EXISTS {EMAIL_CI_INDEX_NAME}")

        conn.exec_driver_sql(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {EMAIL_CI_INDEX_NAME} ON users (LOWER(TRIM(email)))"
        )


def ensure_password_reset_tokens_table(target_engine) -> None:
    """Idempotently create password_reset_tokens table and all declared indexes without altering existing data."""
    from app.db.models import PasswordResetToken

    PasswordResetToken.__table__.create(bind=target_engine, checkfirst=True)
    with target_engine.begin() as conn:
        inspector = inspect(conn)
        if not inspector.has_table("password_reset_tokens"):
            return
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("password_reset_tokens")}
        for index in sorted(PasswordResetToken.__table__.indexes, key=lambda idx: idx.name or ""):
            if index.name not in existing_indexes:
                index.create(bind=conn, checkfirst=True)


def init_db(settings_obj=None):
    """Create tables and ensure required schema columns exist across database backends."""
    # Ensure models are imported so Base.metadata knows about all tables
    import app.db.models  # noqa: F401

    Base.metadata.create_all(bind=engine)
    ensure_users_google_sub_column(engine)
    ensure_users_password_reset_required_column(engine, settings_obj=settings_obj)
    ensure_users_token_version_column(engine)
    ensure_legacy_jwt_revocation_migration(engine)
    ensure_users_email_ci_unique_index(engine)
    ensure_documents_lease_columns(engine)
    ensure_password_reset_tokens_table(engine)

    if "sqlite" in settings.DATABASE_URL:
        with engine.connect() as conn:
            # chat_messages migrations
            res = conn.exec_driver_sql("PRAGMA table_info(chat_messages)").fetchall()
            cols = [r[1] for r in res]
            if "thread_id" not in cols:
                conn.exec_driver_sql("ALTER TABLE chat_messages ADD COLUMN thread_id VARCHAR")
                conn.commit()

            # documents migrations
            res_doc = conn.exec_driver_sql("PRAGMA table_info(documents)").fetchall()
            cols_doc = [r[1] for r in res_doc]
            if "status" not in cols_doc:
                conn.exec_driver_sql("ALTER TABLE documents ADD COLUMN status VARCHAR DEFAULT 'ready'")
                conn.commit()
            if "summary" not in cols_doc:
                conn.exec_driver_sql("ALTER TABLE documents ADD COLUMN summary TEXT")
                conn.commit()
            if "error_message" not in cols_doc:
                conn.exec_driver_sql("ALTER TABLE documents ADD COLUMN error_message VARCHAR")
                conn.commit()


def get_db():
    """Dependency for obtaining database session per request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
