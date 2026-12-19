# -*- coding: utf-8 -*-
"""Stage legacy private values once, before managed runtimes are restored."""

import base64
from hashlib import sha256
import json
from pathlib import Path

from ..security.secret_store import decrypt_token, is_encrypted, secret_cipher

from .credentials import runtime_credential_name_allowed
from .database import backup_hub_database, connect_hub_database


def _read(path):
    if path.is_symlink():
        raise ValueError("Unsafe runtime environment file")
    return path.read_bytes()


def _local(record, files):
    # Managed launches explicitly skip legacy working-directory files.
    secret = record.secret_dir
    path = secret / "envs.json"
    if not path.exists():
        return {}
    files[path] = _read(path)
    values = json.loads(files[path])
    if not isinstance(values, dict):
        raise ValueError("Invalid runtime environment")
    cipher = None
    for name, value in values.items():
        if not isinstance(value, str):
            raise ValueError("Invalid runtime environment")
        if is_encrypted(value):
            if cipher is None:
                key = secret / ".master_key"
                files[key] = _read(key)
                cipher = secret_cipher(
                    bytes.fromhex(files[key].decode().strip()),
                )
            values[name] = decrypt_token(cipher, value)
    return values


def _archive(vault, files):
    backup = backup_hub_database(vault.database_path, "environment")
    archive = backup.with_suffix(".secrets")
    archive.mkdir(mode=0o700)
    (archive / ".vault_key").write_bytes(vault.key_path.read_bytes())
    payload = json.dumps(
        {str(p): base64.b64encode(raw).decode() for p, raw in files.items()},
    ).encode()
    target = archive / "files.enc"
    target.write_bytes(vault.seal(payload))
    if vault.unseal(target.read_bytes()) != payload or any(
        _read(p) != raw for p, raw in files.items()
    ):
        raise RuntimeError("Environment migration baseline changed")


def _cleanup(db):
    # A crash between commit and unlink resumes here. Never re-import a file.
    for tenant, manifest in db.execute(
        "SELECT tenant_id,cleanup FROM hub_environment_migration WHERE cleanup!='{}'",
    ).fetchall():
        for name, digest in json.loads(manifest).items():
            path = Path(name)
            if path.exists():
                if sha256(_read(path)).hexdigest() != digest:
                    raise RuntimeError(
                        "Runtime environment changed during migration",
                    )
                path.unlink()
        db.execute(
            "UPDATE hub_environment_migration SET cleanup='{}' WHERE tenant_id=?",
            (tenant,),
        )


def migrate_environments(vault, registry):
    """Move runtime overrides and local secrets into encrypted review storage."""
    with connect_hub_database(vault.database_path) as db:
        db.execute("BEGIN IMMEDIATE")
        _cleanup(db)
        staged = {}
        files = {}
        migrated = {
            row[0]
            for row in db.execute(
                "SELECT tenant_id FROM hub_environment_migration",
            )
        }
        for record in registry.list():
            tenant = record.tenant_id
            if tenant != f"personal-{record.owner_user_id}":
                continue
            if tenant in migrated:
                continue
            local = {}
            values = _local(record, local)
            if local:
                sources, manifest = staged.setdefault(tenant, ({}, {}))
                sources["local:" + record.runtime_id] = values
                files.update(local)
                manifest.update(
                    {
                        str(p): sha256(raw).hexdigest()
                        for p, raw in local.items()
                        if p.name == "envs.json"
                    },
                )
        for tenant, scope, key, cipher in db.execute(
            "SELECT tenant_id,scope,credential_name,encrypted_value FROM tenant_credentials "
            "WHERE scope GLOB 'runtime:*' AND tenant_id GLOB 'personal-*' ORDER BY scope",
        ):
            sources, _ = staged.setdefault(tenant, ({}, {}))
            sources.setdefault(scope, {})[key] = vault.unseal(
                cipher.encode(),
            ).decode()
        if not staged:
            return
        _archive(vault, files)
        for tenant, (sources, manifest) in staged.items():
            shared = vault.environment(db, tenant)
            conflicts = {}
            for source, values in sorted(
                sources.items(),
                key=lambda item: item[0].startswith("local:"),
            ):
                for key, value in values.items():
                    if not runtime_credential_name_allowed(key):
                        continue
                    conflicts.setdefault(
                        key,
                        {"tenant": shared[key]} if key in shared else {},
                    )[source] = value
            conflicts = {
                k: v
                for k, v in conflicts.items()
                if k not in shared or len(set(v.values())) > 1
            }
            pending = (
                vault.seal(json.dumps(conflicts).encode())
                if conflicts
                else None
            )
            db.execute(
                "INSERT INTO hub_environment_migration VALUES (?,?,?)",
                (tenant, pending, json.dumps(manifest)),
            )
            db.execute(
                "DELETE FROM tenant_credentials WHERE tenant_id=? AND scope GLOB 'runtime:*'",
                (tenant,),
            )
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        _cleanup(db)
