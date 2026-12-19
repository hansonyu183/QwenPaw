# -*- coding: utf-8 -*-
"""Consolidate stopped per-Agent runtimes before restoring personal processes."""

from hashlib import file_digest, sha256
import json
from pathlib import Path
import secrets
import shutil
import tempfile

import yaml

from ..security.secret_store import decrypt_token, is_encrypted, secret_cipher
from .database import backup_database, connect_hub_database
from .models import RuntimeState
from .user_profile import runtime_workspace


def _snapshot(root):
    digest = sha256()
    for path in sorted(root.rglob("*")):
        digest.update(str(path.relative_to(root)).encode())
        if path.is_symlink():
            digest.update(str(path.readlink()).encode())
        elif path.is_file():
            with path.open("rb") as source:
                digest.update(file_digest(source, "sha256").digest())
    return digest.hexdigest()


def _cipher(record, *, create=False):
    key = record.secret_dir / ".master_key"
    if key.is_symlink():
        raise ValueError("Unsafe runtime key")
    if create and not key.exists():
        key.touch(mode=0o600, exist_ok=False)
        key.write_text(secrets.token_hex(32))
    return secret_cipher(bytes.fromhex(key.read_text().strip()))


def _copy_workspace(old, owner):
    source = old.working_dir / "workspaces" / "default"
    if not source.exists():
        return
    target = owner.working_dir / "workspaces" / old.runtime_id
    if (
        source.resolve() != source
        or target.resolve() != target
        or target.parent.parent != owner.working_dir
    ):
        raise ValueError("Unsafe workspace path")
    target.parent.mkdir(parents=True, exist_ok=True)
    baseline = _snapshot(source)
    marker = ".hub-import"
    if target.exists():
        stamp = target / marker
        if (
            stamp.is_file()
            and not stamp.is_symlink()
            and stamp.read_text() == baseline
        ):
            return
        raise ValueError("Workspace migration target already exists")

    def rekey(value):
        if isinstance(value, dict):
            return {k: rekey(v) for k, v in value.items()}
        if isinstance(value, list):
            return [rekey(v) for v in value]
        if isinstance(value, str) and is_encrypted(value):
            raw = decrypt_token(_cipher(old), value)
            return (
                "ENC:"
                + _cipher(owner, create=True).encrypt(raw.encode()).decode()
            )
        return value

    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staging = shutil.copytree(
            source,
            Path(tmp) / "workspace",
            symlinks=True,
        )
        if _snapshot(staging) != baseline:
            raise ValueError("Workspace changed during migration")
        profile = staging / "agent.json"
        credentials = staging / "credentials.yaml"
        if any(
            p.is_symlink() for p in (profile, credentials, staging / marker)
        ):
            raise ValueError("Unsafe workspace metadata")
        if profile.exists():
            data = json.loads(profile.read_bytes())
            data["id"] = old.runtime_id
            data["workspace_dir"] = str(target)
            prefixes = (
                source,
                Path(runtime_workspace(old)) / "workspaces/default",
                Path("/app/working/workspaces/default"),
            )

            def relocate(value):
                if value:
                    for prefix in prefixes:
                        if Path(value).is_relative_to(prefix):
                            return str(
                                target / Path(value).relative_to(prefix),
                            )
                return value

            if "project_dir" in data:
                data["project_dir"] = relocate(data["project_dir"])
            for entry in data.get("project_dirs") or []:
                if "path" in entry:
                    entry["path"] = relocate(entry["path"])
            if data.get("channels"):
                data["channels"] = rekey(data["channels"])
            profile.write_text(json.dumps(data, ensure_ascii=False))
        if credentials.exists():
            credentials.write_text(
                yaml.safe_dump(
                    rekey(yaml.safe_load(credentials.read_bytes()))
                ),
            )
        if _snapshot(source) != baseline:
            raise ValueError("Workspace changed during migration")
        (staging / marker).write_text(baseline)
        staging.rename(target)


def consolidate_workspaces(vault, registry):
    """Keep source trees and their keys intact for rollback."""
    with connect_hub_database(vault.database_path) as db:
        db.execute("BEGIN IMMEDIATE")
        moves = db.execute(
            "SELECT r.runtime_id,u.runtime_id FROM runtimes r "
            "JOIN hub_agents a ON a.agent_id=r.runtime_id "
            "JOIN hub_user_runtimes u ON u.user_id=a.user_id "
            "WHERE r.runtime_id<>u.runtime_id AND r.deleted_at IS NULL",
        ).fetchall()
        if not moves:
            return
        backup_database(vault.database_path, "workspaces")
        for source, target in moves:
            old, owner = registry.get(source), registry.get(target)
            if (
                not owner
                or owner.owner_user_id != old.owner_user_id
                or owner.tenant_id != old.tenant_id
            ):
                raise ValueError("Workspace ownership mismatch")
            if any(
                r.state in {RuntimeState.RUNNING, RuntimeState.STARTING}
                for r in (old, owner)
            ):
                raise ValueError("Stop all Hub runtimes before consolidation")
            _copy_workspace(old, owner)
            if (
                old.desired_state == RuntimeState.RUNNING
                and owner.start_policy.value == "owner_allowed"
            ):
                db.execute(
                    "UPDATE runtimes SET desired_state='running' WHERE runtime_id=?",
                    (target,),
                )
            db.execute("DELETE FROM runtimes WHERE runtime_id=?", (source,))
            db.execute(
                "DELETE FROM hub_model_runtime_tokens WHERE runtime_id=?",
                (source,),
            )
            vault.delete_runtime_credentials(db, old.tenant_id, source)
            db.execute(
                "UPDATE hub_agent_sync SET status='pending',reason=NULL WHERE agent_id=?",
                (source,),
            )
