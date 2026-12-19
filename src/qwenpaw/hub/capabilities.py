# -*- coding: utf-8 -*-
"""Template resource storage and native archive readers."""

from hashlib import sha256
import base64
import json
import shutil
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path


def unpack_plugin(archive, directory):
    from ..plugins.archive import find_plugin_root, safe_extract_zip

    # Release the decoded buffer before expanding the plugin.
    with tempfile.TemporaryFile() as package:
        package.write(base64.b64decode(archive, validate=True))
        with zipfile.ZipFile(package) as z:
            safe_extract_zip(z, directory)
    return find_plugin_root(Path(directory))


@contextmanager
def skill_source(name, definition):
    """Prepare a single native Skill from a package, document or ZIP."""
    from ..agents.skill_system.registry import resolve_builtin_skill_dir
    from ..agents.skill_system.store import (
        extract_zip_skills,
        staged_skill_dir,
        write_skill_to_dir,
    )

    if definition.get("archive"):
        directory, found = extract_zip_skills(
            base64.b64decode(definition["archive"], validate=True),
        )
        try:
            if len(found) != 1:
                raise ValueError(
                    "Expected a single Skill",
                )
            yield found[0][0]
        finally:
            shutil.rmtree(directory)
    elif definition.get("content") is not None:
        with staged_skill_dir("upload") as source:
            write_skill_to_dir(source, definition["content"])
            yield source
    else:
        builtin = resolve_builtin_skill_dir(name)
        if not builtin:
            raise ValueError("Provide SKILL.md or use a packaged Skill")
        yield Path(builtin)


def store_resources(db, key, resources):
    data = json.dumps(resources, sort_keys=True)
    db.execute(
        "INSERT OR REPLACE INTO hub_template_resources VALUES (?,?,?)",
        (key, data, sha256(data.encode()).hexdigest()),
    )


def package(root):
    import io

    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for path in sorted(root.rglob("*")):
            if (
                path.is_file()
                and not path.is_symlink()
                and "__pycache__" not in path.parts
            ):
                archive.writestr(
                    zipfile.ZipInfo(path.relative_to(root).as_posix()),
                    path.read_bytes(),
                    compress_type=zipfile.ZIP_DEFLATED,
                )
    return base64.b64encode(data.getvalue()).decode()


def mcp_target(endpoint):
    """Connection identity shared by Hub and workspace credential bindings."""
    return {
        k: v
        for k, v in endpoint.items()
        if k not in {"http_timeout", "headers", "env"}
    }


def skill_settings(item):
    """Effective assignment, independent of the previous workspace role."""
    return {
        "channels": item.get("channels", ["all"]),
        "preload": item.get("preload", False),
        "tags": item.get("tags", []),
        "config": item.get("config", {}),
    }


def resource_digest(kind, item):
    """Compare effective public settings, excluding local MCP credentials."""
    values = [item["enabled"]]
    if kind == "tool":
        values.extend(
            [item.get("config", {}), item.get("async_execution", False)],
        )
    elif kind == "skill":
        values.extend([item["archive"], *skill_settings(item).values()])
    elif kind == "mcp":
        card = item["card"]
        endpoint = {
            k: v
            for k, v in card["endpoint"].items()
            if k not in {"env", "headers"}
        }
        values.extend([endpoint, card["config"], card["policy"]])
    return sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
