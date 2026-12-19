# -*- coding: utf-8 -*-
"""Private, short-lived native workspaces for template editing."""
import json
import secrets
import tempfile
import threading
import time
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import Depends, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from .models import RuntimeRecord, RuntimeState
from .model_service.api_models import StrictBody


from .template_channels import CHANNEL_FIELDS, shared_channel


class OpenDraft(StrictBody):
    source: str | None = None


class Draft:
    def __init__(self, actor, source, baseline, resources, service):
        self.id = uuid4().hex
        self.owner = actor.user_id
        self.source = source
        self.baseline = baseline
        self.resources = resources
        self.service = service
        self.lock = threading.Lock()
        self.record = None
        self.directory = None
        self.closed = False
        self.token = secrets.token_urlsafe()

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
            json.dumps(self.resources),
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

    def export(self):
        if self.record is None:
            return self.resources
        # Native initialization seeds packaged defaults. Publish only edits
        # made in this workspace, keeping unopened template resources intact.
        current = self.snapshot()
        result = self.resources.copy()
        for key in self.initial.keys() - current.keys():
            result.pop(key, None)
        for key, item in current.items():
            if self.initial.get(key) != item:
                result[key] = item
        return result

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

    def register(self, router, require_admin, load):
        @router.post("/drafts")
        def create(body: OpenDraft, actor=Depends(require_admin)):
            baseline, resources = (
                load(body.source) if body.source else (None, {})
            )
            item = Draft(actor, body.source, baseline, resources, self.service)
            self.items[item.id] = item
            return {"id": item.id, "baseline": baseline}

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
            channels = parts[:2] == ["config", "channels"]
            if channels and request.method == "PUT" and len(parts) == 3:
                fields = shared_channel(await request.json())

                def update():
                    with item.lock:
                        item.resources["channel/" + parts[2]] = fields
                        return fields

                return await run_in_threadpool(update)
            metadata = (
                channels
                and request.method == "GET"
                and path
                in {
                    "config/channels",
                    "config/channels/types",
                    "config/channels/schemas",
                }
            )
            if (
                not metadata
                and parts[0]
                not in {
                    "mcp-plugin",
                    "tools",
                    "skills",
                    "skill-pool",
                    "plugins",
                    "mcp",
                    "market",
                    "marketplace",
                }
                or any(p in {".", ".."} for p in parts)
                or any(x in path for x in "%?#\\")
                or path == "tools/template-resources"
            ):
                raise HTTPException(403, "Not a template resource")
            data = await request.body()

            def forward():
                with item.lock:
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
                    if path == "config/channels" and result.is_success:
                        return {
                            k: {
                                **{
                                    f: v
                                    for f, v in data.items()
                                    if f in CHANNEL_FIELDS or f == "isBuiltin"
                                },
                                **item.resources.get("channel/" + k, {}),
                            }
                            for k, data in result.json().items()
                        }
                    return Response(
                        result.content,
                        result.status_code,
                        media_type=result.headers.get("content-type"),
                    )

            return await run_in_threadpool(forward)
