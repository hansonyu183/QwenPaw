# -*- coding: utf-8 -*-
"""Transactional storage shared by Hub governance services."""

from __future__ import annotations

import json
from pathlib import Path

from ..database import (
    backup_database,
    connect_hub_database,
    initialize_hub_database,
)


SCHEMA = """
CREATE TABLE IF NOT EXISTS hub_resources (
    id TEXT PRIMARY KEY, key TEXT NOT NULL, definition TEXT NOT NULL,
    archive TEXT, card TEXT, revision TEXT NOT NULL, enabled INTEGER NOT NULL, generation TEXT NOT NULL,
    global_enabled INTEGER NOT NULL DEFAULT 0 CHECK(global_enabled IN (0,1))
);
CREATE TABLE IF NOT EXISTS hub_resource_credentials (
    resource_id TEXT NOT NULL REFERENCES hub_resources(id) ON DELETE CASCADE,
    owner TEXT NOT NULL, revision TEXT NOT NULL, cipher BLOB NOT NULL,
    PRIMARY KEY(resource_id,owner)
);

CREATE TABLE IF NOT EXISTS hub_browser_settings (
    user_id TEXT PRIMARY KEY REFERENCES hub_users(user_id) ON DELETE CASCADE,
    experimental INTEGER NOT NULL CHECK(experimental IN (0,1))
);

CREATE TABLE IF NOT EXISTS hub_template_resources (
    template_id TEXT PRIMARY KEY REFERENCES hub_templates(id) ON DELETE CASCADE,
    resources TEXT NOT NULL,
    digest TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hub_template_policies (
    template_id TEXT PRIMARY KEY REFERENCES hub_templates(id) ON DELETE CASCADE,
    policy TEXT NOT NULL
);

CREATE VIEW IF NOT EXISTS hub_member_policies AS
SELECT user_id,coalesce(policy,'{}') AS policy FROM hub_bindings LEFT JOIN hub_template_policies USING(template_id);

CREATE VIEW IF NOT EXISTS hub_agent_policies AS
SELECT a.agent_id,a.user_id,a.template_id,a.enabled,coalesce(p.policy,'{}') AS policy
FROM hub_agents a JOIN hub_grants USING(user_id,template_id)
LEFT JOIN hub_template_policies p USING(template_id);

CREATE VIEW IF NOT EXISTS hub_resource_scope AS
WITH shared(id) AS (
    SELECT id FROM hub_resources WHERE global_enabled
    UNION
    SELECT p.id FROM hub_resources r JOIN json_each(r.definition,'$.dependencies') d
    JOIN hub_resources p ON p.id=d.value
    WHERE r.global_enabled AND r.enabled AND p.key LIKE 'plugin/%'
), explicit AS (
    SELECT t.template_id,g.key AS id,g.value AS settings FROM hub_template_resources t JOIN json_each(t.resources) g
)
SELECT e.template_id,e.id,e.settings,s.id IS NOT NULL OR json_extract(e.settings,'$.enabled') AS selected
FROM explicit e LEFT JOIN shared s USING(id)
UNION ALL
SELECT t.id,s.id,'{}',1 FROM hub_templates t CROSS JOIN shared s
WHERE NOT EXISTS (SELECT 1 FROM explicit e WHERE e.template_id=t.id AND e.id=s.id);

CREATE TABLE IF NOT EXISTS hub_governance_settings (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    value_json TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS hub_model_connections (
    id TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS hub_managed_models (
    id TEXT PRIMARY KEY,
    connection_id TEXT NOT NULL REFERENCES hub_model_connections(id),
    value_json TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS hub_model_runtime_tokens (
    runtime_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES hub_users(user_id),
    digest TEXT NOT NULL UNIQUE,
    observed_revision INTEGER NOT NULL DEFAULT 0,
    observed_at TEXT
);
CREATE TABLE IF NOT EXISTS hub_invite_batches (
    id TEXT PRIMARY KEY,
    actor_id TEXT NOT NULL,
    request_id TEXT NOT NULL UNIQUE,
    note TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hub_invites (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES hub_invite_batches(id),
    digest TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    redeemed_by TEXT REFERENCES hub_users(user_id),
    redeemed_at TEXT,
    policy_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hub_token_budgets (
    subject TEXT PRIMARY KEY,
    token_limit INTEGER CHECK(token_limit IS NULL OR token_limit >= 0)
);
CREATE TABLE IF NOT EXISTS hub_model_requests (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    runtime_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    period TEXT NOT NULL,
    reserved INTEGER NOT NULL,
    charged INTEGER NOT NULL DEFAULT 0,
    actual INTEGER,
    status TEXT NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_model_requests_period_user
ON hub_model_requests(period, user_id, status);
CREATE INDEX IF NOT EXISTS idx_model_requests_model
ON hub_model_requests(model_id, created_at);
CREATE INDEX IF NOT EXISTS idx_model_requests_created
ON hub_model_requests(created_at);
CREATE INDEX IF NOT EXISTS idx_invites_batch ON hub_invites(batch_id);
"""

DEFAULT_GATEWAY_TIMEOUT_SECONDS = 600

DEFAULTS = {
    f"gateway_timeout_seconds": DEFAULT_GATEWAY_TIMEOUT_SECONDS,
    "default_model_id": None,
    "member_token_limit": None,
    "timezone": "UTC",
}


class GovernanceStore:
    """Own the single-instance governance schema and configuration."""

    def __init__(self, database_path: Path):
        self.database_path = database_path
        initialize_hub_database(database_path)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            upgrade = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hub_capabilities'",
            ).fetchone()
            if upgrade:
                backup = backup_database(database_path, "templates")
                for view in ("hub_agent_policies", "hub_member_policies"):
                    db.execute("DROP VIEW IF EXISTS " + view)
            columns = {
                row[1]
                for row in db.execute("PRAGMA table_info(hub_resources)")
            }
            if columns and "global_enabled" not in columns:
                backup_database(database_path, "global-resources")
                db.execute(
                    "ALTER TABLE hub_resources ADD COLUMN global_enabled INTEGER NOT NULL "
                    "DEFAULT 0 CHECK(global_enabled IN (0,1))",
                )
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)
            db.execute(
                "CREATE TABLE IF NOT EXISTS hub_migrations(name TEXT PRIMARY KEY)",
            )
            first = db.execute(
                "INSERT OR IGNORE INTO hub_migrations VALUES('channel-accounts')",
            ).rowcount
            if upgrade or (
                first
                and db.execute("SELECT 1 FROM hub_agents LIMIT 1").fetchone()
            ):
                if not upgrade:
                    backup = backup_database(database_path, "channels")
                from ..template_migration import migrate_templates

                migrate_templates(db, backup, catalog=bool(upgrade))
                self.bump(db)
            if (
                db.execute(
                    "INSERT OR IGNORE INTO hub_migrations VALUES('shared-resources')",
                ).rowcount
                or upgrade
            ):
                from ..resource_migration import migrate_resources

                if db.execute(
                    "SELECT 1 FROM hub_template_resources LIMIT 1",
                ).fetchone():
                    backup_database(database_path, "resources")
                if db.execute(
                    "SELECT 1 FROM hub_resources LIMIT 1",
                ).fetchone():
                    raise ValueError(
                        "Inconsistent resource migration baseline",
                    )
                migrate_resources(db)
            db.execute(
                "UPDATE hub_invites SET policy_json=json_set(policy_json, "
                "'$.max_uses',1,'$.used',redeemed_by IS NOT NULL, "
                "'$.template_id',(SELECT id FROM hub_templates WHERE is_default=1)) "
                "WHERE json_extract(policy_json,'$.max_uses') IS NULL",
            )
            db.execute(
                "INSERT OR IGNORE INTO hub_governance_settings "
                "VALUES (1, ?, 1)",
                (json.dumps(DEFAULTS),),
            )

    def connect(self):
        """Open a short-lived connection with common Hub settings."""
        return connect_hub_database(self.database_path)

    def settings(self, db=None) -> dict:
        """Read one revisioned policy snapshot."""
        if db is None:
            with self.connect() as connection:
                return self.settings(connection)
        row = db.execute(
            "SELECT * FROM hub_governance_settings WHERE singleton = 1",
        ).fetchone()
        return {
            **DEFAULTS,
            **json.loads(row["value_json"]),
            "revision": row["revision"],
        }

    @staticmethod
    def member_policy(db, user_id):
        row = db.execute(
            "SELECT policy FROM hub_member_policies WHERE user_id=?",
            (user_id,),
        ).fetchone()
        return json.loads(row[0]) if row else {}

    @staticmethod
    def agent_policy(db, user_id, runtime_id):
        row = db.execute(
            "SELECT policy FROM hub_agent_policies "
            "WHERE agent_id=? AND user_id=? AND enabled",
            (runtime_id, user_id),
        ).fetchone()
        if not row:
            raise PermissionError("Agent is unavailable or not authorized")
        return json.loads(row[0])

    def bump(self, db) -> None:
        """Advance the catalog revision within the caller transaction."""
        db.execute(
            "UPDATE hub_governance_settings SET revision = revision + 1",
        )
