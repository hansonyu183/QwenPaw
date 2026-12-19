# -*- coding: utf-8 -*-
"""Stable SQLite schema and extension storage for QwenPaw Hub."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import TracebackType
from typing import Any, Literal
from uuid import uuid4

from .config_migration import migrate_hub_settings

_SCHEMA_GENERATION = "hub-v1"
_JSON_DEFAULT = '{"schema_version":1}'


class _HubConnection(sqlite3.Connection):
    """Close the database handle after committing or rolling back."""

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def utc_now() -> str:
    """Return one sortable UTC timestamp."""
    return datetime.now(timezone.utc).isoformat()


def connect_hub_database(database_path: Path) -> sqlite3.Connection:
    """Open a consistently configured Hub database connection."""
    connection = sqlite3.connect(
        database_path,
        timeout=5,
        factory=_HubConnection,
    )
    configured = False
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        configured = True
        return connection
    finally:
        if not configured:
            connection.close()


def backup_database(database_path: Path, label: str):
    backup = database_path.with_suffix(
        f".pre-{label}-{uuid4().hex}.bak",
    )
    backup.touch(mode=0o600, exist_ok=False)
    with connect_hub_database(
        database_path,
    ) as source, connect_hub_database(backup) as target:
        source.backup(target)
        if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Invalid Hub backup")
    return backup


def initialize_hub_database(database_path: Path) -> None:
    """Create and validate the unpublished Hub schema generation."""
    database_path.parent.mkdir(parents=True, exist_ok=True)
    with connect_hub_database(database_path) as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("BEGIN IMMEDIATE")
        existing = _existing_hub_tables(connection)
        if existing and not _is_current_generation(connection):
            raise RuntimeError(
                "Unsupported pre-release Hub database schema. Back up and "
                "recreate control.db for this PR build.",
            )
        if "hub_agents" in existing and any(
            row[1] == "runtime_id"
            for row in connection.execute("PRAGMA table_info(hub_agents)")
        ):
            backup_database(database_path, "shared-runtime")
            for table in ("hub_agents", "hub_agent_sync"):
                connection.execute(
                    f"ALTER TABLE {table} RENAME COLUMN runtime_id TO agent_id",
                )
        _validate_existing_columns(connection)
        upgrade = "hub_agents" not in existing
        if upgrade and existing:
            # Hold the writer lock across baseline validation, snapshot and
            # DDL. A second reader includes committed WAL pages in the backup.
            backup_database(database_path, "agents")
        # executescript implicitly commits a pending transaction.
        for statement in _SCHEMA_SQL.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute(
            "INSERT INTO hub_templates "
            "SELECT 'default', 'ZAgent', '', 'zh', '你是 ZAgent，用户的专属助手。', 1 "
            "WHERE NOT EXISTS (SELECT 1 FROM hub_templates)",
        )
        if upgrade:
            _migrate_agents(connection, existing)
        connection.execute(
            "INSERT OR IGNORE INTO hub_user_runtimes(user_id,runtime_id) "
            "SELECT u.user_id,coalesce((SELECT r.runtime_id FROM runtimes r "
            "JOIN hub_agents a ON a.agent_id=r.runtime_id AND a.user_id=r.owner_user_id "
            "WHERE r.owner_user_id=u.user_id AND r.deleted_at IS NULL "
            "ORDER BY a.agent_id LIKE 'agent-%',a.rowid LIMIT 1),"
            "(SELECT a.agent_id FROM hub_agents a "
            "WHERE a.user_id=u.user_id AND a.agent_id NOT LIKE 'agent-%' "
            "ORDER BY a.rowid LIMIT 1),'personal-' || substr(u.user_id,1,24)) FROM hub_users u",
        )
        migrated = migrate_hub_settings(connection, utc_now())
        connection.execute(
            "INSERT OR IGNORE INTO hub_schema(key, value) VALUES (?, ?)",
            ("schema_generation", _SCHEMA_GENERATION),
        )
        connection.execute(
            "INSERT OR IGNORE INTO hub_settings("
            "key, value_json, schema_version, revision, updated_at) "
            "VALUES (?, ?, 1, 1, ?)",
            ("registration_mode", '"closed"', utc_now()),
        )
        connection.execute(
            "INSERT OR IGNORE INTO hub_settings("
            "key, value_json, schema_version, revision, updated_at) "
            "VALUES (?, ?, 1, 1, ?)",
            ("registration_default_role", '"user"', utc_now()),
        )
        _validate_schema(connection)
    if migrated:
        logging.getLogger(__name__).info(
            "Upgraded legacy Hub registration and model settings",
        )


def _migrate_agents(db: sqlite3.Connection, existing: set[str]) -> None:
    db.execute(
        "INSERT OR IGNORE INTO hub_bindings(user_id, template_id) "
        "SELECT user_id, id FROM hub_users CROSS JOIN hub_templates "
        "WHERE is_default=1 AND deleted_at IS NULL",
    )
    db.execute(
        "INSERT INTO hub_grants SELECT user_id,template_id FROM hub_bindings",
    )
    # Only adopt the formerly selected personal runtime. Extra workspaces
    # have no template provenance and must never become launchable by inference.
    db.execute(
        """
        WITH personal AS (
            SELECT b.user_id, b.template_id, coalesce((
                SELECT r.runtime_id FROM runtimes r WHERE r.owner_user_id=b.user_id
                AND r.deleted_at IS NULL
                AND (json_extract(r.metadata_json,'$.values.hub_default') IS 1
                     OR r.runtime_id='personal-' || substr(b.user_id,1,24))
                ORDER BY json_extract(r.metadata_json,'$.values.hub_default') IS 1 DESC,
                    r.created_at, r.runtime_id LIMIT 1
            ), 'personal-' || substr(b.user_id,1,24)) AS runtime_id
            FROM hub_bindings b
        )
        INSERT INTO hub_agents(agent_id,user_id,template_id,enabled)
        SELECT runtime_id,user_id,template_id,desired_state IS NOT 'stopped'
        FROM personal LEFT JOIN runtimes USING(runtime_id)
    """,
    )
    if "hub_member_sync" in existing:
        db.execute(
            "INSERT INTO hub_agent_sync SELECT agent_id,receipt,status,reason "
            "FROM hub_member_sync JOIN hub_agents USING(user_id)",
        )
        db.execute("DROP TABLE hub_member_sync")
    db.execute(
        "INSERT OR IGNORE INTO hub_agent_sync SELECT agent_id,hex(randomblob(16)),"
        "'pending',NULL FROM hub_agents",
    )


def resolve_template(db: sqlite3.Connection, template_id: str | None) -> str:
    """Resolve the default inside the caller's onboarding transaction."""
    row = db.execute(
        "SELECT id FROM hub_templates WHERE id=? OR (? IS NULL AND is_default=1)",
        (template_id, template_id),
    ).fetchone()
    if not row:
        raise ValueError("Unknown template")
    return row[0]


def ensure_tenant(
    connection: sqlite3.Connection,
    tenant_id: str,
    *,
    tenant_type: str = "external",
    display_name: str | None = None,
) -> None:
    """Register a tenant identity without changing an existing tenant."""
    now = utc_now()
    connection.execute(
        "INSERT OR IGNORE INTO hub_tenants("
        "tenant_id, tenant_type, display_name, status, profile_json, "
        "config_json, metadata_json, revision, created_at, updated_at) "
        "VALUES (?, ?, ?, 'active', ?, ?, ?, 1, ?, ?)",
        (
            tenant_id,
            tenant_type,
            display_name,
            _JSON_DEFAULT,
            _JSON_DEFAULT,
            _JSON_DEFAULT,
            now,
            now,
        ),
    )


def _existing_hub_tables(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND "
        "(name LIKE 'hub_%' OR name IN "
        "('runtimes', 'tenant_credentials', 'schema_meta'))",
    ).fetchall()
    return {str(row["name"]) for row in rows}


def _is_current_generation(connection: sqlite3.Connection) -> bool:
    tables = _existing_hub_tables(connection)
    if "hub_schema" not in tables:
        return False
    row = connection.execute(
        "SELECT value FROM hub_schema WHERE key = 'schema_generation'",
    ).fetchone()
    return row is not None and str(row["value"]) == _SCHEMA_GENERATION


def _validate_existing_columns(connection: sqlite3.Connection) -> None:
    tables = _existing_hub_tables(connection)
    for table, required in _REQUIRED_COLUMNS.items():
        if table not in tables:
            continue
        actual = _table_columns(connection, table)
        missing = required - actual
        if missing:
            raise RuntimeError(
                f"Invalid Hub table {table}; missing columns: "
                f"{', '.join(sorted(missing))}",
            )


def _validate_schema(connection: sqlite3.Connection) -> None:
    tables = _existing_hub_tables(connection)
    missing_tables = set(_REQUIRED_COLUMNS) - tables
    if missing_tables:
        raise RuntimeError(
            f"Invalid Hub schema; missing tables: "
            f"{', '.join(sorted(missing_tables))}",
        )
    _validate_existing_columns(connection)


def _table_columns(
    connection: sqlite3.Connection,
    table: str,
) -> set[str]:
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row["name"]) for row in rows}


class HubExtensionStore:
    """Store namespaced, non-secret extensions outside core tables."""

    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path
        initialize_hub_database(database_path)

    def put(
        self,
        *,
        resource_type: str,
        resource_id: str,
        namespace: str,
        key: str,
        value: dict[str, Any],
        schema_version: int = 1,
    ) -> int:
        """Create or replace one versioned extension document."""
        if not all((resource_type, resource_id, namespace, key)):
            raise ValueError("Extension identity fields are required.")
        if schema_version < 1:
            raise ValueError("schema_version must be positive.")
        now = utc_now()
        value_json = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
        )
        with connect_hub_database(self.database_path) as connection:
            connection.execute(
                "INSERT INTO hub_resource_extensions("
                "resource_type, resource_id, namespace, extension_key, "
                "value_json, schema_version, revision, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?) "
                "ON CONFLICT(resource_type, resource_id, namespace, "
                "extension_key) DO UPDATE SET "
                "value_json = excluded.value_json, "
                "schema_version = excluded.schema_version, "
                "revision = hub_resource_extensions.revision + 1, "
                "updated_at = excluded.updated_at",
                (
                    resource_type,
                    resource_id,
                    namespace,
                    key,
                    value_json,
                    schema_version,
                    now,
                    now,
                ),
            )
            row = connection.execute(
                "SELECT revision FROM hub_resource_extensions WHERE "
                "resource_type = ? AND resource_id = ? AND namespace = ? "
                "AND extension_key = ?",
                (resource_type, resource_id, namespace, key),
            ).fetchone()
        return int(row["revision"])

    def get(
        self,
        *,
        resource_type: str,
        resource_id: str,
        namespace: str,
        key: str,
    ) -> dict[str, Any] | None:
        """Return one extension document and its format metadata."""
        with connect_hub_database(self.database_path) as connection:
            row = connection.execute(
                "SELECT value_json, schema_version, revision, updated_at "
                "FROM hub_resource_extensions WHERE resource_type = ? "
                "AND resource_id = ? AND namespace = ? "
                "AND extension_key = ?",
                (resource_type, resource_id, namespace, key),
            ).fetchone()
        if row is None:
            return None
        return {
            "value": json.loads(str(row["value_json"])),
            "schema_version": int(row["schema_version"]),
            "revision": int(row["revision"]),
            "updated_at": str(row["updated_at"]),
        }


_SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS hub_schema (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hub_tenants (
    tenant_id TEXT PRIMARY KEY,
    tenant_type TEXT NOT NULL,
    display_name TEXT,
    status TEXT NOT NULL,
    profile_json TEXT NOT NULL CHECK(json_valid(profile_json)),
    config_json TEXT NOT NULL CHECK(json_valid(config_json)),
    metadata_json TEXT NOT NULL CHECK(json_valid(metadata_json)),
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS hub_users (
    user_id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    password_salt TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin', 'user')),
    disabled INTEGER NOT NULL DEFAULT 0,
    token_version INTEGER NOT NULL DEFAULT 1,
    profile_json TEXT NOT NULL CHECK(json_valid(profile_json)),
    preferences_json TEXT NOT NULL CHECK(json_valid(preferences_json)),
    metadata_json TEXT NOT NULL CHECK(json_valid(metadata_json)),
    revision INTEGER NOT NULL DEFAULT 1,
    last_login_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS hub_templates (
    id TEXT PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    description TEXT NOT NULL,
    language TEXT NOT NULL,
    prompt TEXT NOT NULL,
    is_default INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS hub_one_default
    ON hub_templates(is_default) WHERE is_default=1;
CREATE TABLE IF NOT EXISTS hub_bindings (
    user_id TEXT PRIMARY KEY REFERENCES hub_users(user_id),
    template_id TEXT NOT NULL REFERENCES hub_templates(id)
);
CREATE INDEX IF NOT EXISTS hub_template_members ON hub_bindings(template_id);

CREATE TABLE IF NOT EXISTS hub_grants (
    user_id TEXT NOT NULL REFERENCES hub_users(user_id),
    template_id TEXT NOT NULL REFERENCES hub_templates(id),
    PRIMARY KEY(user_id,template_id)
);
CREATE TABLE IF NOT EXISTS hub_agents (
    agent_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES hub_users(user_id),
    template_id TEXT NOT NULL REFERENCES hub_templates(id),
    name TEXT NOT NULL DEFAULT 'ZAgent',
    avatar TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS hub_agent_owner ON hub_agents(user_id,template_id);
CREATE TABLE IF NOT EXISTS hub_agent_sync (
    agent_id TEXT PRIMARY KEY REFERENCES hub_agents(agent_id) ON DELETE CASCADE,
    receipt TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT
);

CREATE TABLE IF NOT EXISTS hub_user_runtimes (
    user_id TEXT PRIMARY KEY REFERENCES hub_users(user_id) ON DELETE CASCADE,
    runtime_id TEXT NOT NULL UNIQUE,
    needs_restart INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS runtimes (
    runtime_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    runtime_type TEXT NOT NULL,
    provisioner TEXT NOT NULL,
    desired_state TEXT NOT NULL,
    observed_state TEXT NOT NULL,
    endpoint_json TEXT NOT NULL CHECK(json_valid(endpoint_json)),
    storage_json TEXT NOT NULL CHECK(json_valid(storage_json)),
    config_json TEXT NOT NULL CHECK(json_valid(config_json)),
    status_json TEXT NOT NULL CHECK(json_valid(status_json)),
    metadata_json TEXT NOT NULL CHECK(json_valid(metadata_json)),
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS hub_environment_migration (
    tenant_id TEXT PRIMARY KEY,
    pending BLOB,
    cleanup TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tenant_credentials (
    credential_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    credential_name TEXT NOT NULL,
    encrypted_value TEXT NOT NULL,
    encryption_scheme TEXT NOT NULL,
    encryption_key_id TEXT NOT NULL,
    secret_type TEXT NOT NULL,
    metadata_json TEXT NOT NULL CHECK(json_valid(metadata_json)),
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, scope, credential_name)
);

CREATE TABLE IF NOT EXISTS hub_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL CHECK(json_valid(value_json)),
    schema_version INTEGER NOT NULL DEFAULT 1,
    metadata_json TEXT NOT NULL DEFAULT '{_JSON_DEFAULT}'
        CHECK(json_valid(metadata_json)),
    revision INTEGER NOT NULL DEFAULT 1,
    updated_by_user_id TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hub_audit_events (
    event_id TEXT PRIMARY KEY,
    actor_user_id TEXT NOT NULL,
    actor_username TEXT NOT NULL,
    action TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    request_id TEXT,
    correlation_id TEXT,
    remote_address TEXT,
    detail_json TEXT NOT NULL CHECK(json_valid(detail_json)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hub_resource_extensions (
    resource_type TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    extension_key TEXT NOT NULL,
    value_json TEXT NOT NULL CHECK(json_valid(value_json)),
    schema_version INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (
        resource_type,
        resource_id,
        namespace,
        extension_key
    )
);

CREATE INDEX IF NOT EXISTS idx_tenants_type_status
ON hub_tenants(tenant_type, status);
CREATE INDEX IF NOT EXISTS idx_users_role_disabled
ON hub_users(role, disabled);
CREATE INDEX IF NOT EXISTS idx_runtimes_owner_created
ON runtimes(owner_user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_runtimes_tenant_created
ON runtimes(tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_runtimes_observed_state
ON runtimes(observed_state);
CREATE INDEX IF NOT EXISTS idx_runtimes_provisioner
ON runtimes(provisioner);
CREATE INDEX IF NOT EXISTS idx_credentials_tenant_updated
ON tenant_credentials(tenant_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_created
ON hub_audit_events(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_actor_created
ON hub_audit_events(actor_user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_resource_created
ON hub_audit_events(resource_type, resource_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_extensions_namespace
ON hub_resource_extensions(namespace, updated_at DESC);
"""

_REQUIRED_COLUMNS = {
    "hub_schema": {"key", "value"},
    "hub_tenants": {
        "tenant_id",
        "tenant_type",
        "profile_json",
        "config_json",
        "metadata_json",
        "revision",
        "deleted_at",
    },
    "hub_templates": {
        "id",
        "name",
        "description",
        "language",
        "prompt",
        "is_default",
    },
    "hub_agents": {
        "agent_id",
        "user_id",
        "template_id",
        "name",
        "avatar",
        "description",
        "enabled",
    },
    "hub_agent_sync": {"agent_id", "receipt", "status", "reason"},
    "hub_grants": {"user_id", "template_id"},
    "hub_bindings": {"user_id", "template_id"},
    "hub_users": {
        "user_id",
        "profile_json",
        "preferences_json",
        "metadata_json",
        "revision",
        "deleted_at",
    },
    "runtimes": {
        "runtime_id",
        "desired_state",
        "observed_state",
        "endpoint_json",
        "storage_json",
        "config_json",
        "status_json",
        "metadata_json",
        "revision",
        "deleted_at",
    },
    "tenant_credentials": {
        "credential_id",
        "encryption_scheme",
        "encryption_key_id",
        "secret_type",
        "metadata_json",
        "revision",
    },
    "hub_settings": {
        "key",
        "value_json",
        "schema_version",
        "metadata_json",
        "revision",
    },
    "hub_audit_events": {
        "event_id",
        "request_id",
        "correlation_id",
        "remote_address",
        "detail_json",
    },
    "hub_resource_extensions": {
        "resource_type",
        "resource_id",
        "namespace",
        "extension_key",
        "value_json",
        "schema_version",
        "revision",
    },
}
