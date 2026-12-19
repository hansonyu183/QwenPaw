# -*- coding: utf-8 -*-
"""Tenant-scoped encrypted credential vault for QwenPaw Hub."""

from __future__ import annotations

import os
import secrets
import sqlite3
import uuid
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from ..envs.registry import (
    ENV_VAR_SPECS_BY_KEY,
    validate_env_key,
    validate_env_value,
    validate_unique_env_keys,
)
from ..utils.runtime_environment import user_environment_key_allowed
from .database import (
    connect_hub_database,
    ensure_tenant,
    initialize_hub_database,
    utc_now,
)

HUB_RUNTIME_KEYS = (
    "QWENPAW_HUB_MODEL_URL",
    "QWENPAW_HUB_MODEL_TOKEN",
    "QWENPAW_HUB_TEMPLATE",
)

_SYSTEM_TENANT_ID = "__qwenpaw_hub_system__"
_SYSTEM_SCOPE = "control"


def runtime_credential_name_allowed(name: str) -> bool:
    """Return whether a tenant may project a credential into a runtime."""
    spec = ENV_VAR_SPECS_BY_KEY.get(name)
    return user_environment_key_allowed(name) or bool(spec and spec.editable)


class TenantCredentialVault:
    """Encrypt credentials and enforce tenant-qualified lookup keys."""

    def __init__(self, database_path: Path, key_path: Path) -> None:
        self.database_path = database_path
        self.key_path = key_path
        self._fernet = Fernet(self._load_or_create_key())
        initialize_hub_database(database_path)

    def _connect(self) -> sqlite3.Connection:
        return connect_hub_database(self.database_path)

    def put(
        self,
        *,
        tenant_id: str,
        scope: str,
        name: str,
        value: str,
        trusted: bool = False,
    ) -> None:
        """Create or replace one credential inside an explicit tenant scope."""
        self._validate_scope(tenant_id, scope, name)
        if not trusted:
            if scope != "tenant":
                raise ValueError("Business variables require tenant scope")
            self._validate_runtime_credential_name(name)
        if not value:
            raise ValueError("Credential value cannot be empty.")
        with self._connect() as connection:
            self._store(connection, tenant_id, scope, name, value)

    def _store(self, connection, tenant_id, scope, name, value):
        encrypted = self.seal(value.encode("utf-8")).decode("ascii")
        now = utc_now()
        ensure_tenant(connection, tenant_id)
        connection.execute(
            """
            INSERT INTO tenant_credentials(
                credential_id, tenant_id, scope, credential_name,
                encrypted_value, encryption_scheme, encryption_key_id,
                secret_type, metadata_json, revision, created_at,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, 'fernet-v1', 'local-vault',
                'environment', '{"schema_version":1}', 1, ?, ?)
            ON CONFLICT(tenant_id, scope, credential_name) DO UPDATE SET
                encrypted_value = excluded.encrypted_value,
                encryption_scheme = excluded.encryption_scheme,
                encryption_key_id = excluded.encryption_key_id,
                revision = tenant_credentials.revision + 1,
                updated_at = excluded.updated_at
            """,
            (
                uuid.uuid4().hex,
                tenant_id,
                scope,
                name,
                encrypted,
                now,
                now,
            ),
        )

    def get(self, *, tenant_id: str, scope: str, name: str) -> str | None:
        """Resolve only the exact tenant-qualified credential key."""
        self._validate_scope(tenant_id, scope, name)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT encrypted_value FROM tenant_credentials
                WHERE tenant_id = ? AND scope = ? AND credential_name = ?
                """,
                (tenant_id, scope, name),
            ).fetchone()
        if row is None:
            return None
        try:
            value = self.unseal(
                str(row["encrypted_value"]).encode("ascii"),
            ).decode("utf-8")
        except InvalidToken as exc:
            raise RuntimeError(
                f"Credential cannot be decrypted: {tenant_id}/{scope}/{name}",
            ) from exc
        return value

    def delete(self, *, tenant_id: str, scope: str, name: str) -> None:
        """Delete one exact tenant-qualified credential."""
        self._validate_scope(tenant_id, scope, name)
        with self._connect() as connection:
            cursor = connection.execute(
                """
                DELETE FROM tenant_credentials
                WHERE tenant_id = ? AND scope = ? AND credential_name = ?
                """,
                (tenant_id, scope, name),
            )
            if cursor.rowcount != 1:
                raise KeyError((tenant_id, scope, name))

    def delete_runtime_credentials(
        self,
        db,
        tenant_id: str,
        runtime_id: str,
    ) -> None:
        """Forget one Agent's credentials without changing shared tenant values."""
        for tenant, scope in (
            (tenant_id, f"runtime:{runtime_id}"),
            (
                _SYSTEM_TENANT_ID,
                self._runtime_control_scope(tenant_id, runtime_id),
            ),
        ):
            db.execute(
                "DELETE FROM tenant_credentials WHERE tenant_id=? AND scope=?",
                (tenant, scope),
            )

    def resolve_environment(
        self,
        *,
        tenant_id: str,
    ) -> dict[str, str]:
        """Read one committed generation, including writes from other vaults."""
        with self._connect() as db:
            return self.environment(db, tenant_id)

    def seal(self, raw: bytes) -> bytes:
        return self._fernet.encrypt(raw)

    def unseal(self, token: bytes) -> bytes:
        return self._fernet.decrypt(token)

    def environment(self, db, tenant_id):
        return {
            name: self.unseal(cipher.encode()).decode()
            for name, cipher in db.execute(
                "SELECT credential_name, encrypted_value FROM tenant_credentials "
                "WHERE tenant_id=? AND scope='tenant' ORDER BY credential_name",
                (tenant_id,),
            )
            if runtime_credential_name_allowed(name)
        }

    def change_environment(self, db, tenant_id, changes):
        current = {
            row[0]
            for row in db.execute(
                "SELECT credential_name FROM tenant_credentials WHERE tenant_id=? AND scope='tenant'",
                (tenant_id,),
            )
        }
        for key, value in changes.items():
            if value is None:
                current.discard(key)
                db.execute(
                    "DELETE FROM tenant_credentials WHERE tenant_id=? AND scope='tenant' AND credential_name=?",
                    (tenant_id, key),
                )
                continue
            validate_env_key(key)
            validate_env_value(key, value)
            self._validate_runtime_credential_name(key)
            if len(key) > 128 or len(value) > 65536 or "\0" in value:
                raise ValueError("Invalid environment variable")
            self._store(db, tenant_id, "tenant", key, value)
            current.add(key)
        validate_unique_env_keys(current)

    def get_or_create_system_secret(self, name: str) -> str:
        """Store control-plane keys in the encrypted system tenant scope."""
        existing = self.get(
            tenant_id=_SYSTEM_TENANT_ID,
            scope=_SYSTEM_SCOPE,
            name=name,
        )
        if existing is not None:
            return existing
        value = Fernet.generate_key().decode("ascii")
        self.put(
            tenant_id=_SYSTEM_TENANT_ID,
            scope=_SYSTEM_SCOPE,
            name=name,
            value=value,
            trusted=True,
        )
        return value

    def get_or_create_runtime_secret(
        self,
        *,
        tenant_id: str,
        runtime_id: str,
        name: str,
    ) -> str:
        """Create a stable tenant-qualified runtime boundary secret."""
        try:
            self.delete(
                tenant_id=tenant_id,
                scope=f"runtime:{runtime_id}",
                name=name,
            )
        except KeyError:
            pass
        scope = self._runtime_control_scope(tenant_id, runtime_id)
        existing = self.get(
            tenant_id=_SYSTEM_TENANT_ID,
            scope=scope,
            name=name,
        )
        if existing is not None:
            return existing
        value = secrets.token_urlsafe(48)
        self.put(
            tenant_id=_SYSTEM_TENANT_ID,
            scope=scope,
            name=name,
            value=value,
            trusted=True,
        )
        return value

    def get_runtime_secret(
        self,
        *,
        tenant_id: str,
        runtime_id: str,
        name: str,
    ) -> str | None:
        """Read a server-owned runtime secret outside tenant scopes."""
        return self.get(
            tenant_id=_SYSTEM_TENANT_ID,
            scope=self._runtime_control_scope(tenant_id, runtime_id),
            name=name,
        )

    def _load_or_create_key(self) -> bytes:
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        if self.key_path.is_file():
            if os.name != "nt":
                os.chmod(self.key_path, 0o600)
            return self.key_path.read_bytes().strip()
        key = Fernet.generate_key()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        descriptor = os.open(self.key_path, flags, 0o600)
        try:
            os.write(descriptor, key)
        finally:
            os.close(descriptor)
        return key

    @staticmethod
    def _runtime_control_scope(tenant_id: str, runtime_id: str) -> str:
        return f"runtime-control:{tenant_id}:{runtime_id}"

    @staticmethod
    def _validate_scope(tenant_id: str, scope: str, name: str) -> None:
        if not tenant_id or not scope:
            raise ValueError("tenant_id and scope are required.")
        if not name.isascii() or not name.isidentifier() or len(name) > 128:
            raise ValueError(
                "Credential name must be an environment " "variable name.",
            )

    @staticmethod
    def _validate_runtime_credential_name(name: str) -> None:
        if not runtime_credential_name_allowed(name):
            raise ValueError(
                f"Credential name is reserved by the runtime: {name}",
            )
