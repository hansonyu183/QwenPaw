# -*- coding: utf-8 -*-
"""Revisioned model aliases, grants, and control-only credentials."""

from __future__ import annotations

import json
import logging
import secrets
import uuid
from typing import NamedTuple

from ...providers.openai_provider import token_limit_kwargs
from ..database import utc_now
from ..invitations import secret_digest
from ..personal_access import resolve_agent
from .provider_setup import (
    model_provider,
    model_token_defaults,
    published_capabilities,
)

_SYSTEM = "__qwenpaw_hub_system__"
_SCOPE = "organization-models"
logger = logging.getLogger(__name__)


def assigned_model(model, user_id, policy):
    ids = policy.get("model_ids")
    if ids is None:
        return model["all_members"] or user_id in model["user_ids"]
    return model["id"] in ids


class ModelDirectory(NamedTuple):
    settings: dict
    connections: dict
    models: dict


class ModelCatalog:
    """Resolve all organization configuration on the trusted server."""

    def __init__(self, store, vault):
        self.store = store
        self.vault = vault

    def rows(self, table: str, db=None) -> list[dict]:
        """Read one of the two internal catalog tables."""
        if table not in {"hub_model_connections", "hub_managed_models"}:
            raise ValueError("Unknown catalog table")
        if db is None:
            with self.store.connect() as connection:
                return self.rows(table, connection)
        return [
            {
                **json.loads(row["value_json"]),
                "id": row["id"],
                "revision": row["revision"],
            }
            for row in db.execute(f"SELECT * FROM {table}").fetchall()
        ]

    def require_revision(self, db, table, resource_id, revision):
        """Reject stale editors, including concurrent invitation grants."""
        current = next(
            (row for row in self.rows(table, db) if row["id"] == resource_id),
            None,
        )
        if current is None or current["revision"] != revision:
            raise ValueError("Configuration changed; refresh before saving")

    def save_connection(self, body, connection_id=None) -> dict:
        """Store a secret by immutable reference before publishing metadata."""
        updating = connection_id is not None
        connection_id = connection_id or uuid.uuid4().hex
        value = body.model_dump(exclude={"api_key", "revision"})
        with self.store.connect() as db:
            previous = next(
                (
                    r
                    for r in self.rows(
                        "hub_model_connections",
                        db,
                    )
                    if r["id"] == connection_id
                ),
                None,
            )
        if body.api_key:
            secret_name = f"MODEL_{uuid.uuid4().hex.upper()}"
            self.vault.put(
                tenant_id=_SYSTEM,
                scope=_SCOPE,
                name=secret_name,
                value=body.api_key,
                trusted=True,
            )
        elif previous:
            secret_name = previous["secret_ref"]
        else:
            raise ValueError("An API key is required for a new connection")
        value["secret_ref"] = secret_name
        try:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if updating:
                    self.require_revision(
                        db,
                        "hub_model_connections",
                        connection_id,
                        body.revision,
                    )
                db.execute(
                    "INSERT INTO hub_model_connections(id, value_json) "
                    "VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET "
                    "value_json = excluded.value_json, "
                    "revision = hub_model_connections.revision + 1",
                    (connection_id, json.dumps(value)),
                )
                self._validate_default(
                    db,
                    self.store.settings(db)["default_model_id"],
                )
                self.store.bump(db)
        except BaseException:
            if body.api_key:
                try:
                    self.vault.delete(
                        tenant_id=_SYSTEM,
                        scope=_SCOPE,
                        name=secret_name,
                    )
                except Exception:
                    logger.error(
                        "Could not remove unused model secret",
                    )
            raise
        # Replaced secrets stay valid for already-admitted request snapshots.
        return {"id": connection_id}

    def connections(self) -> list[dict]:
        """Expose metadata, never a secret reference or plaintext key."""
        return [
            {
                **{k: v for k, v in row.items() if k != "secret_ref"},
                "has_key": True,
            }
            for row in self.rows("hub_model_connections")
        ]

    def token_defaults(self, connection_id: str, model_id: str) -> dict:
        """Return defaults without reading credentials or personal settings."""
        connection = next(
            (
                c
                for c in self.rows("hub_model_connections")
                if c["id"] == connection_id
            ),
            None,
        )
        if connection is None:
            raise KeyError(connection_id)
        return model_token_defaults(model_id, connection)

    def save_model(self, body, model_id=None) -> dict:
        """Atomically publish an alias and its member grants."""
        updating = model_id is not None
        model_id = model_id or uuid.uuid4().hex
        value = body.model_dump(exclude={"revision"})
        if "output_limit_field" not in body.model_fields_set:
            value["output_limit_field"] = next(
                iter(token_limit_kwargs(body.upstream_model, 1)),
            )
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if updating:
                self.require_revision(
                    db,
                    "hub_managed_models",
                    model_id,
                    body.revision,
                )
            connection = next(
                (
                    c
                    for c in self.rows("hub_model_connections", db)
                    if c["id"] == body.connection_id
                ),
                None,
            )
            if connection is None:
                raise ValueError("Connection does not exist")
            defaults = model_token_defaults(body.upstream_model, connection)
            for field in (f"input_token_limit", f"output_token_limit"):
                if field not in body.model_fields_set:
                    value[field] = defaults[field]
            for user_id in body.user_ids:
                if not db.execute(
                    "SELECT 1 FROM hub_users WHERE user_id = ? "
                    "AND deleted_at IS NULL",
                    (user_id,),
                ).fetchone():
                    raise ValueError("Unknown member")
            db.execute(
                "INSERT INTO hub_managed_models "
                "(id, connection_id, value_json) VALUES (?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "connection_id = excluded.connection_id, "
                "value_json = excluded.value_json, "
                "revision = hub_managed_models.revision + 1",
                (model_id, body.connection_id, json.dumps(value)),
            )
            self._validate_default(
                db,
                self.store.settings(db)["default_model_id"],
            )
            self.store.bump(db)
        return {"id": model_id}

    def save_policy(self, body) -> dict:
        """Reject stale writes and invalid organization defaults."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = self.store.settings(db)
            if old["revision"] != body.revision:
                raise ValueError("Policy changed; refresh before saving")
            if (
                old["timezone"] != body.timezone
                and db.execute(
                    "SELECT 1 FROM hub_model_requests LIMIT 1",
                ).fetchone()
            ):
                raise ValueError("Budget timezone is fixed after first use")
            self._validate_default(db, body.default_model_id)
            db.execute(
                "UPDATE hub_governance_settings SET value_json = ?, "
                "revision = revision + 1 WHERE singleton = 1",
                (json.dumps(body.model_dump(exclude={"revision"})),),
            )
        return self.store.settings()

    def _validate_default(self, db, model_id):
        """Validate the default within every catalog write transaction."""
        if model_id is None:
            return
        model = next(
            (
                m
                for m in self.rows("hub_managed_models", db)
                if m["id"] == model_id
            ),
            None,
        )
        if model and model["enabled"] and model["all_members"]:
            self._require_connection(
                model,
                self.rows("hub_model_connections", db),
            )
            return
        raise ValueError("Choose an enabled all-member default")

    @staticmethod
    def _require_connection(model, connections):
        """Explain connection availability to administrators only."""
        connection = next(
            (c for c in connections if c["id"] == model["connection_id"]),
            None,
        )
        if connection is None:
            raise ValueError("Connection does not exist")
        if not connection["enabled"]:
            raise ValueError("Model provider connection is disabled")

    @staticmethod
    def _available(model, connection, user_id, member, *, test=False):
        """Apply one authorization rule to both discovery and inference."""
        if not connection or not connection["enabled"]:
            return False
        if test:
            return True
        return model["enabled"] and assigned_model(model, user_id, member)

    def resolve(self, user_id, runtime_id, model_id, db, *, test=False):
        """Resolve the current agent policy inside the admission transaction."""
        policy = self.store.settings(db)
        member = (
            {} if test else self.store.agent_policy(db, user_id, runtime_id)
        )
        connections = {
            c["id"]: c for c in self.rows("hub_model_connections", db)
        }
        for model in self.rows("hub_managed_models", db):
            connection = connections.get(model["connection_id"])
            if model["id"] == model_id and test:
                self._require_connection(model, connections.values())
            if model["id"] == model_id and self._available(
                model,
                connection,
                user_id,
                member,
                test=test,
            ):
                return policy, model, connection
        raise PermissionError("Model is unavailable or not authorized")

    def directory(self, db):
        """Read the shared inputs once per transaction, including batch edits."""
        return ModelDirectory(
            self.store.settings(db),
            {c["id"]: c for c in self.rows("hub_model_connections", db)},
            {m["id"]: m for m in self.rows("hub_managed_models", db)},
        )

    def member_models(self, directory, user_id, member):
        models = {
            key: model
            for key, model in directory.models.items()
            if self._available(
                model,
                directory.connections.get(model["connection_id"]),
                user_id,
                member,
            )
        }
        default = member.get(
            "default_model_id",
            directory.settings["default_model_id"],
        )
        if default not in models:
            default = next(iter(models), None)
        return models, default

    def member_catalog(
        self,
        user_id: str,
        runtime_id: str | None = None,
    ) -> dict:
        """Build an explicit allowlisted directory, without upstream fields."""
        with self.store.connect() as db:
            db.execute("BEGIN")
            if runtime_id is None:
                runtime_id = resolve_agent(db, user_id, None)
            member = self.store.agent_policy(db, user_id, runtime_id)
            directory = self.directory(db)
        models, default = self.member_models(directory, user_id, member)
        connections = directory.connections
        items = []
        for model in models.values():
            items.append(
                {
                    "supports_agent_thinking": model_provider(
                        model,
                        connections[model["connection_id"]],
                    ).supports_agent_thinking(model["upstream_model"]),
                    **{
                        k: model[k]
                        for k in (
                            "id",
                            "name",
                            "description",
                            "supports_image",
                            "input_token_limit",
                            "output_token_limit",
                        )
                    },
                    **published_capabilities(
                        model,
                        connections[model[f"connection_id"]],
                    ),
                },
            )
        return {
            "revision": directory.settings["revision"],
            "models": items,
            "default_model_id": default,
        }

    def issue_token(self, record) -> str:
        """Rotate access to this runtime's models and assignments at start."""
        token = secrets.token_urlsafe(32)
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO hub_model_runtime_tokens "
                "(runtime_id, user_id, digest) VALUES (?, ?, ?) "
                "ON CONFLICT(runtime_id) DO UPDATE SET "
                "digest = excluded.digest, user_id = excluded.user_id, "
                "observed_revision = 0, observed_at = NULL",
                (
                    record.runtime_id,
                    record.owner_user_id,
                    secret_digest(token),
                ),
            )
        return token

    def authenticate(self, token: str) -> dict:
        """Bind the requested native workspace to this runtime owner."""
        token, _, native = token.partition(":")
        with self.store.connect() as db:
            row = db.execute(
                "SELECT t.*,a.agent_id FROM hub_model_runtime_tokens t "
                "JOIN hub_users u ON u.user_id = t.user_id "
                "JOIN runtimes r ON r.runtime_id = t.runtime_id "
                "JOIN hub_agent_policies a ON a.agent_id=coalesce(?,t.runtime_id) "
                "AND a.user_id=t.user_id AND a.enabled "
                "WHERE t.digest = ? AND u.disabled = 0 "
                "AND u.deleted_at IS NULL AND r.deleted_at IS NULL "
                "AND r.owner_user_id = t.user_id "
                "AND r.desired_state = 'running'",
                (
                    native if native and native != "default" else None,
                    secret_digest(token),
                ),
            ).fetchone()
        if row is None:
            raise PermissionError("Invalid model runtime credential")
        return dict(row)

    def observe(self, identity: dict, revision: int):
        """Record directory acknowledgement separately from successful use."""
        with self.store.connect() as db:
            db.execute(
                "UPDATE hub_model_runtime_tokens SET "
                "observed_revision = ?, observed_at = ? "
                "WHERE digest = ? AND observed_revision <= ?",
                (revision, utc_now(), identity["digest"], revision),
            )

    def key(self, connection: dict) -> str:
        """Resolve an immutable control-only secret reference."""
        return self.vault.get(
            tenant_id=_SYSTEM,
            scope=_SCOPE,
            name=connection["secret_ref"],
        )
