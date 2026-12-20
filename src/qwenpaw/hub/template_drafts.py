# -*- coding: utf-8 -*-
"""Private, short-lived native workspaces for template editing."""
import json
import secrets
import tempfile
import threading
import time
from functools import cached_property
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import Depends, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from .model_service.api_models import StrictBody
from .models import RuntimeRecord, RuntimeState


class OpenDraft(StrictBody):
    plugins: bool = False


def platform_plugins(db):
    return {
        key: dict(archive=archive, enabled=bool(enabled), revision=revision)
        for key, archive, enabled, revision in db.execute(
            "SELECT key,archive,enabled,revision FROM hub_resources WHERE key LIKE 'plugin/%'",
        )
    }


class Draft:
    def __init__(self, actor, service, plugins):
        self.plugins = plugins
        self.id = uuid4().hex
        self.owner = actor.user_id
        self.service = service
        self.lock = threading.Lock()
        self.record = None
        self.directory = None
        self.closed = False
        self.token = secrets.token_urlsafe()

    @cached_property
    def inventory(self):
        """Read platform metadata until the first native operation."""
        from .resource_plugins import plugin_manifest

        rows = []
        for key, item in sorted(self.plugins.items()):
            manifest, _, _ = plugin_manifest(key, item["archive"])
            rows.append(
                {
                    "id": manifest.id,
                    "name": manifest.name,
                    "version": manifest.version,
                    "description": manifest.description,
                    "author": manifest.author,
                    "plugin_type": manifest.plugin_type,
                    "enabled": item["enabled"],
                    "loaded": False,
                    "status": "configured",
                },
            )
        return rows

    def start(self):
        local = self.service.provisioners.get("local")
        if not local:
            raise HTTPException(503, "Local isolation unavailable")
        self.directory = tempfile.TemporaryDirectory(dir=self.service.root_dir)
        root = Path(self.directory.name)
        record = RuntimeRecord(
            runtime_id="draft-" + self.id,
            tenant_id="draft",
            owner_user_id=self.owner,
            provisioner="local",
            host="127.0.0.1",
            port=0,
            state=RuntimeState.CREATED,
            working_dir=root / "working",
            secret_dir=root / "secrets",
            backup_dir=root / "backups",
            log_file=root / "logs/app.log",
        )
        record.working_dir.mkdir()
        (record.working_dir / "draft.json").write_text(
            json.dumps(self.plugins or {}),
            encoding="utf-8",
        )
        self.record = local.start(
            record,
            {
                "QWENPAW_RUNTIME_INTERNAL_TOKEN": self.token,
                "QWENPAW_HUB_TEMPLATE": '{"draft":true}',
            },
        )
        deadline = time.monotonic() + 60
        while self.request("GET", "healthz").status_code == 503:
            if time.monotonic() > deadline:
                raise HTTPException(503, "Draft startup timed out")
            time.sleep(0.2)
        self.initial = self.snapshot()

    def request(self, method, path, **kwargs):
        if self.closed:
            raise HTTPException(404, "Draft closed")
        if self.record is None:
            try:
                self.start()
            except Exception:
                self.stop()
                raise
        return httpx.request(
            method,
            f"http://127.0.0.1:{self.record.port}/api/{path}",
            headers={
                "X-QwenPaw-Runtime-Token": self.token,
                **kwargs.pop("headers", {}),
            },
            trust_env=False,
            timeout=120,
            **kwargs,
        )

    def snapshot(self):
        result = self.request("GET", "tools/template-resources")
        if result.is_error:
            raise HTTPException(
                422,
                "Check template resources and remove private credentials",
            )
        return result.json()

    def packages(self):
        if self.record is None:
            return {}
        current = self.snapshot()
        prefix = "plugin/" if self.plugins is not None else "skill/"
        return {
            key: current.get(key)
            for key in current.keys() | self.initial.keys()
            if key.startswith(prefix)
            and self.initial.get(key) != current.get(key)
            and (key in current or key in (self.plugins or {}))
        }

    def close(self):
        self.closed = True
        self.stop()

    def stop(self):
        if self.record:
            self.service.provisioners["local"].stop(self.record)
            self.record = None
        if self.directory:
            self.directory.cleanup()


class Drafts:
    def __init__(self, service):
        self.service = service
        self.items = {}

    def get(self, key, actor):
        item = self.items.get(key)
        if not item or item.owner != actor.user_id:
            raise HTTPException(404, "Unknown draft")
        return item

    def discard(self, item):
        self.items.pop(item.id, None)
        item.close()

    def close(self):
        for item in list(self.items.values()):
            self.discard(item)

    def register(self, router, require_admin, store):
        @router.post("/drafts")
        def create(body: OpenDraft, actor=Depends(require_admin)):
            plugins = None
            if body.plugins:
                with store.connect() as db:
                    plugins = platform_plugins(db)
            item = Draft(actor, self.service, plugins)
            self.items[item.id] = item
            return {"id": item.id}

        @router.delete("/drafts/{key}", status_code=204)
        def cancel(key: str, actor=Depends(require_admin)):
            item = self.get(key, actor)
            with item.lock:
                self.discard(item)

        @router.api_route(
            "/drafts/{key}/api/{path:path}",
            methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
        )
        async def native(
            key: str,
            path: str,
            request: Request,
            actor=Depends(require_admin),
        ):
            item = self.get(key, actor)
            parts = path.split("/")
            plugin_mode = item.plugins is not None
            allowed = (
                {"plugins"}
                if plugin_mode
                else {"skills", "skill-pool", "market", "marketplace"}
            )
            metadata = request.method == "GET" and (
                path == "version"
                or (
                    not plugin_mode
                    and path
                    in {"config/channels/types", "config/channels/schemas"}
                )
            )
            if (
                (not metadata and parts[0] not in allowed)
                or any(p in {".", ".."} for p in parts)
                or any(x in path for x in "%?#\\")
            ):
                raise HTTPException(403, "Not a template resource")
            data = await request.body()

            def forward():
                with item.lock:
                    if (
                        plugin_mode
                        and request.method == "GET"
                        and path in {"plugins", "plugins/catalog"}
                        and item.record is None
                        and not item.closed
                    ):
                        if path == "plugins":
                            return item.inventory
                        installed = {
                            p["id"]: p["version"] for p in item.inventory
                        }
                    else:
                        return proxy()
                # CDN requests must not hold up the first edit or cancellation.
                from ..plugins.download_catalog import build_plugin_catalog

                return build_plugin_catalog(managed=True, installed=installed)

            def proxy():
                result = item.request(
                    request.method,
                    path,
                    params=request.query_params.multi_items(),
                    content=data,
                    headers={
                        "Content-Type": request.headers.get(
                            "content-type",
                            "application/json",
                        ),
                    },
                )
                return Response(
                    result.content,
                    result.status_code,
                    media_type=result.headers.get("content-type"),
                )

            return await run_in_threadpool(forward)
