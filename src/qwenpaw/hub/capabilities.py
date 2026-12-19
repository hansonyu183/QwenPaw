# -*- coding: utf-8 -*-
"""Current Hub capability definitions and per-template references."""

import base64
import inspect
import json
import shutil
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, StringConstraints

from ..exceptions import SkillsError
from .model_service.api_models import StrictBody

Name = Annotated[
    str,
    StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$"),
]
Mode = Literal["required", "allowed", "forbidden"]


class Service(StrictBody):
    transport: Literal["stdio", "streamable_http", "sse"] = "stdio"
    command: str = ""
    args: list[str] = Field(default_factory=list)
    url: str = ""
    credentials: list[Name] = Field(default_factory=list)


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
            if len(found) != 1 or found[0][1] != name:
                raise ValueError(
                    "Expected one Skill matching the catalog name",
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


def builtin_tools():
    from ..agents.tools import discover_builtin_tool_funcs

    return {
        fn._tool_descriptor.name: fn for fn in discover_builtin_tool_funcs()
    }


class Definition(StrictBody):
    service: Service | None = None
    archive: str | None = Field(None, max_length=32 * 1024 * 1024)
    parameters: dict | None = None
    content: str | None = Field(None, max_length=1024 * 1024)

    def validate_source(self, kind, name):
        from ..agents.skill_system.store import (
            scan_skill_dir_or_raise,
            validate_skill_content,
        )

        fields = {
            "skill": {"content", "archive"},
            "tool": {"parameters"},
            "plugin": {"archive"},
            "mcp": {"service"},
        }
        if kind not in fields or self.model_fields_set - fields[kind]:
            raise ValueError("Unexpected definition fields")
        if kind == "plugin":
            from ..plugins.architecture import PluginType
            from ..plugins.discovery import read_manifest

            with tempfile.TemporaryDirectory() as directory:
                root = unpack_plugin(self.archive or "", directory)
                manifest = read_manifest(root / "plugin.json")
                if (
                    manifest.id != name
                    or manifest.plugin_type == PluginType.CHANNEL
                ):
                    raise ValueError("Expected matching non-channel plugin")
            return
        if kind == "mcp":
            from ..app.mcp.config_service import validate_client_key

            validate_client_key(name)
            service = self.service
            if not service:
                raise ValueError("Missing MCP definition")
            if service.transport == "stdio":
                if not service.command or service.url:
                    raise ValueError("Expected stdio command")
            else:
                url = urlsplit(service.url)
                if (
                    service.command
                    or service.args
                    or url.scheme not in {"http", "https"}
                    or not url.hostname
                    or url.username is not None
                    or url.query
                    or url.fragment
                ):
                    raise ValueError(
                        "Expected HTTP endpoint without credentials",
                    )
            return
        if kind == "skill":
            if self.content is not None and self.archive is not None:
                raise ValueError("Choose one Skill source")
            with skill_source(
                name,
                self.model_dump(exclude_none=True),
            ) as source:
                declared, _ = validate_skill_content(
                    (source / "SKILL.md").read_text(),
                )
                if declared != name:
                    raise ValueError("Skill name does not match")
                scan_skill_dir_or_raise(source, declared)
            return
        fn = builtin_tools().get(name)
        if not fn:
            raise ValueError("Unknown built-in tool")
        if (
            self.parameters
            and self.parameters.keys()
            - inspect.signature(fn).parameters.keys()
        ):
            raise ValueError("Unknown parameter")


def assignments(db, runtime_id):
    return {
        row["key"]: {"mode": row["mode"], **json.loads(row["definition"])}
        for row in db.execute(
            "SELECT c.key,c.definition,a.value AS mode FROM hub_agent_policies "
            "JOIN json_each(policy,'$.capabilities') a JOIN hub_capabilities c ON c.key=a.key "
            "WHERE runtime_id=? AND enabled AND a.value!='forbidden'",
            (runtime_id,),
        )
    }


def capability_router(store, require_admin, sync):
    router = APIRouter(
        prefix="/api/hub/admin/capabilities",
        dependencies=[Depends(require_admin)],
    )

    @router.get("")
    def catalog():
        from ..agents.skill_system.registry import (
            get_packaged_builtin_versions,
        )

        with store.connect() as db:
            return {
                "items": {
                    row[0]: json.loads(row[1])
                    for row in db.execute(
                        "SELECT key,json_remove(definition,'$.archive') FROM hub_capabilities ORDER BY key",
                    )
                },
                "tools": sorted(builtin_tools()),
                "skills": sorted(get_packaged_builtin_versions()),
            }

    @router.put("/{kind}/{name}", status_code=204)
    def publish(
        kind: str,
        name: Name,
        body: Definition,
        actor=Depends(require_admin),
    ):
        try:
            body.validate_source(kind, name)
        except (ValueError, SkillsError, zipfile.BadZipFile, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc
        key = f"{kind}/{name}"
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "INSERT INTO hub_capabilities VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET definition=excluded.definition "
                "WHERE definition!=excluded.definition",
                (key, body.model_dump_json(exclude_none=True)),
            ).rowcount:
                return
            agents = [
                row[0]
                for row in db.execute(
                    "SELECT runtime_id FROM hub_agent_policies, json_each(policy,'$.capabilities') c "
                    "WHERE c.key=? AND c.value!='forbidden'",
                    (key,),
                )
            ]
            sync.audit(db, actor, "capability.publish", key, {})
            receipts = sync.stage(db, agents)
        sync.deliver(actor, receipts)

    return router
