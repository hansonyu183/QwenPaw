# -*- coding: utf-8 -*-
"""Allow only common channel behavior in the native template editor."""
from pathlib import Path

from fastapi import HTTPException
from pydantic import ValidationError
from ..config.config import BaseChannelConfig


class SharedChannel(BaseChannelConfig):
    streaming_enabled: bool = False
    ignore_mention_all: bool = False
    auto_collapse_thinking: bool = False


CHANNEL_FIELDS = set(SharedChannel.model_fields) - {
    "allow_from",
    "require_mention",
    "dm_disabled",
    "group_disabled",
    "deny_message",
    "access_control_dm",
    "access_control_group",
    "dm_policy",
    "group_policy",
}


def shared_channel(data, *, defaults=False):
    if not isinstance(data, dict) or set(data) - CHANNEL_FIELDS:
        raise HTTPException(422, "Account fields are not template settings")
    if defaults and "enabled" in data:
        raise HTTPException(422, "Channel defaults cannot enable accounts")
    try:
        fields = SharedChannel.model_validate(data)
        result = fields.model_dump(
            include=CHANNEL_FIELDS,
            exclude_unset=True,
        )
        if not defaults:
            result["enabled"] = fields.enabled
        return result
    except ValidationError as exc:
        raise HTTPException(422, "Invalid channel settings") from exc


def wechat_token_file(workspace: Path, configured: str) -> Path:
    """Locate the native iLink credential only inside its owning workspace."""
    raw = Path(configured) if configured else Path("wechat/wechat_bot_token")
    # Runtime mount prefixes differ from the Hub's host filesystem.
    if raw.is_absolute() and not raw.is_relative_to(workspace):
        _, separator, relative = raw.as_posix().partition(
            "/workspaces/default/",
        )
        if separator:
            raw = Path(relative)
    path = workspace / raw
    if path.is_symlink() or not path.resolve().is_relative_to(
        workspace.resolve(),
    ):
        raise ValueError("Invalid WeChat credential location")
    return path


def import_wechat_token(channels, workspace, read):
    """Project file-only native credentials into their original account."""
    wechat = channels.get("wechat", {})
    if wechat.get("bot_token"):
        return
    path = wechat_token_file(workspace, wechat.get("bot_token_file", ""))
    token = read(path)
    if token:
        channels.setdefault("wechat", {})["bot_token"] = token.strip()


def read_token(path):
    return path.read_text(encoding="utf-8") if path.is_file() else ""
