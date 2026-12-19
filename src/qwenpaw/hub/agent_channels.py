# -*- coding: utf-8 -*-
"""Administrator access to a single Agent's native channel manager."""
import json
import re

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool

from ..app.channels.conflict import get_channel_bot_identity
from ..config.config import ChannelConfig
from ..security.secret_store import (
    channel_secret_fields,
    decrypt_token,
    is_encrypted,
    secret_cipher,
)
from cryptography.fernet import InvalidToken
from .capabilities import assignments
from .models import RuntimeState
from .personal_access import resolve_agent, native_agent_id, user_runtime_id
from .template_channels import CHANNEL_FIELDS, import_wechat_token, read_token

DEFAULTS = ChannelConfig().model_dump(mode="json")
SHARED = CHANNEL_FIELDS - {"enabled"}
MASK = "••••••••"


def accounts(record, agent_id):
    root = record.working_dir.resolve()
    path = (root / "workspaces" / agent_id / "agent.json").resolve()
    if not path.is_relative_to(root):
        raise ValueError("Invalid Agent configuration")
    if not path.exists():
        return {}
    channels = json.loads(path.read_bytes()).get("channels") or {}
    import_wechat_token(channels, path.parent, read_token)
    return channels


def configured_channels(record, agent_id):
    if not record:
        return []
    try:
        channels = accounts(record, agent_id)
    except (OSError, ValueError):
        return []
    return configured_names(channels)


def configured_names(channels):
    return [
        key
        for key, channel in channels.items()
        if key != "console"
        and isinstance(channel, dict)
        and (
            channel.get("enabled")
            or any(
                field not in CHANNEL_FIELDS
                and value != DEFAULTS.get(key, {}).get(field)
                for field, value in channel.items()
            )
        )
    ]


def account(record, agent_id, name):
    fields = accounts(record, agent_id).get(name, {})
    cipher = None
    for key in channel_secret_fields(fields):
        value = fields[key]
        if isinstance(value, str) and is_encrypted(value):
            if cipher is None:
                path = record.secret_dir / ".master_key"
                if path.is_symlink():
                    raise ValueError("Invalid runtime key")
                cipher = secret_cipher(bytes.fromhex(path.read_text().strip()))
            fields[key] = decrypt_token(cipher, value)
    return fields


def masked(fields):
    secrets = channel_secret_fields(fields)
    return {k: MASK if v and k in secrets else v for k, v in fields.items()}


def conflict(sync, record, agent_id, name, fields):
    identity = get_channel_bot_identity(name, fields)
    if not identity:
        return False
    with sync.store.connect() as db:
        agents = db.execute(
            "SELECT runtime_id,agent_id FROM hub_agents JOIN hub_user_runtimes USING(user_id)",
        ).fetchall()
    for rid, aid in agents:
        native = native_agent_id(rid, aid)
        if (rid, native) == (record.runtime_id, agent_id):
            continue
        other = sync.service.registry.get(rid)
        if (
            other
            and get_channel_bot_identity(name, account(other, native, name))
            == identity
        ):
            return True
    return False


def check_acl(method, path, parts, body, allowed):
    if method == "GET":
        if path not in {
            "access-control",
            "access-control/pending/all",
        } and not (len(parts) == 2 and parts[1] in allowed):
            raise HTTPException(403)
    elif method == "POST":
        entries = (
            [body]
            if path
            in {
                "access-control/remark",
                "access-control/username",
                "access-control/pending/remark",
            }
            else body.get("entries")
        )
        if not isinstance(entries, list) or not all(
            isinstance(e, dict) and e.get("channel") in allowed
            for e in entries
        ):
            raise HTTPException(403)
    else:
        raise HTTPException(403)


def public_result(result, path, operation, name, allowed):
    if not result.is_success:
        raise HTTPException(result.status_code, "Channel operation failed")
    if not result.content:
        return Response(status_code=204)
    data = result.json()
    if operation == "qrcode/status":
        return dict(
            status=data["status"],
            credentials=masked(data["credentials"]),
        )
    if path == "config/channels":
        return {k: masked(v) for k, v in data.items() if k in allowed}
    if path == "config/channels/schemas":
        return {
            k: {
                f: x
                for f, x in v.items()
                if f
                not in {
                    "diagnostic",
                    "repair",
                    "update",
                    "defaults",
                    "config_apply",
                }
            }
            for k, v in data.items()
            if k in allowed
        }
    if path == "access-control":
        return {k: v for k, v in data.items() if k in allowed}
    if path == "access-control/pending/all":
        return [e for e in data if e["channel"] in allowed]
    if path == "config/channels/types":
        return [k for k in data if k in allowed]
    if operation == "health":
        return {"channel": name, "status": data["status"]}
    if result.request.method == "PUT":
        return masked(data)
    return data


def operate(client, sync, record, agent_id, allowed, path, request, body):
    method = request.method
    parts = path.split("/")
    name = parts[2] if len(parts) > 2 else ""
    operation = "/".join(parts[3:])
    payload = body
    verb = method
    token = request.headers.get("X-Channel-Auth-Session")
    headers = {"X-Channel-Auth-Session": token} if token else {}
    if parts[0] == "access-control":
        check_acl(method, path, parts, body, allowed)
    elif (
        path
        in {
            "config/channels",
            "config/channels/types",
            "config/channels/schemas",
        }
        and method == "GET"
    ):
        pass
    elif parts[:2] != ["config", "channels"] or name not in allowed:
        raise HTTPException(403, "Channel not granted")
    elif (method, operation) in {("PUT", ""), ("DELETE", "")}:
        current = account(record, agent_id, name)
        payload = {
            k: v
            for k, v in current.items()
            if k in SHARED or method != "DELETE"
        }
        if method == "DELETE":
            headers = {"X-Delete-Channel-Account": "1"}
            payload["enabled"] = False
            verb = "PUT"
        else:
            payload.update(
                {
                    k: v
                    for k, v in body.items()
                    if k not in SHARED
                    and k not in {"isBuiltin", "bot_token_file"}
                    and v != MASK
                },
            )
            if token:
                confirmed = client.get(
                    path + "/qrcode/status",
                    headers=headers,
                )
                session = confirmed.json() if confirmed.is_success else {}
                if session.get("status") not in {"confirmed", "success"}:
                    raise HTTPException(409, "Invalid QR session")
                payload.update(session["credentials"])
            if (
                name == "wechat"
                and payload.get("enabled")
                and not payload.get("bot_token")
            ):
                raise HTTPException(422, "Authorize WeChat first")
            if conflict(sync, record, agent_id, name, payload):
                raise HTTPException(
                    409,
                    "ACCOUNT_IN_USE",
                )
    elif (method, operation) not in {
        ("GET", "health"),
        ("GET", "qrcode"),
        ("GET", "qrcode/status"),
        ("DELETE", "qrcode"),
    }:
        raise HTTPException(403)
    result = client.request(
        verb,
        path,
        headers=headers,
        params=request.query_params
        if operation == "qrcode" and method == "GET"
        else None,
        json=payload if verb in {"POST", "PUT"} else None,
        timeout=75,
    )
    return public_result(result, path, operation, name, allowed)


def channel_router(sync, changes, require_admin):
    router = APIRouter()

    @router.api_route(
        "/admin/users/{uid}/agents/{rid}/api/{path:path}",
        methods=["GET", "PUT", "POST", "DELETE"],
    )
    async def manage(
        uid: str,
        rid: str,
        path: str,
        request: Request,
        _=Depends(require_admin),
    ):
        method = request.method
        try:
            body = (
                await request.json()
                if method in {"POST", "PUT"} and await request.body()
                else {}
            )
        except ValueError:
            raise HTTPException(422, "Invalid channel settings") from None
        if not isinstance(body, dict) or not re.fullmatch(r"[\w/-]+", path):
            raise HTTPException(422, "Invalid channel request")

        def forward():
            with sync.store.connect() as db:
                db.execute("BEGIN")
                resolve_agent(db, uid, rid)
                allowed = {
                    k.split("/", 1)[1]
                    for k, v in assignments(db, rid).items()
                    if k.startswith("channel/")
                    and k != "channel/console"
                    and v.get("enabled")
                }
                receipt = db.execute(
                    "SELECT receipt FROM hub_agent_sync WHERE agent_id=?",
                    (rid,),
                ).fetchone()[0]
                runtime_id = user_runtime_id(db, uid)
            native = native_agent_id(runtime_id, rid)
            record = sync.service.registry.get(runtime_id)
            if (
                not record
                or record.owner_user_id != uid
                or record.state != RuntimeState.RUNNING
            ):
                raise HTTPException(423, "Agent is not running")
            with sync.runtime_client(record) as client:
                client.headers.update(
                    {"X-Agent-Id": native, "X-Template-Receipt": receipt},
                )
                return operate(
                    client,
                    sync,
                    record,
                    native,
                    allowed,
                    path,
                    request,
                    body,
                )

        try:
            if method in {"PUT", "POST", "DELETE"}:
                async with changes:
                    return await run_in_threadpool(forward)
            return await run_in_threadpool(forward)
        except (httpx.HTTPError, OSError, ValueError, InvalidToken):
            raise HTTPException(502, "Channel manager unavailable") from None

    return router
