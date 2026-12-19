# -*- coding: utf-8 -*-
"""Allow only common channel behavior in the native template editor."""
from fastapi import HTTPException
from pydantic import ValidationError
from ..config.config import BaseChannelConfig


class SharedChannel(BaseChannelConfig):
    streaming_enabled: bool = False
    ignore_mention_all: bool = False
    auto_collapse_thinking: bool = False


CHANNEL_FIELDS = set(SharedChannel.model_fields) - {
    "allow_from",
    "access_control_dm",
    "access_control_group",
    "dm_policy",
    "group_policy",
}


def shared_channel(data):
    if not isinstance(data, dict) or set(data) - CHANNEL_FIELDS:
        raise HTTPException(422, "Account fields are not template settings")
    try:
        fields = SharedChannel.model_validate(data)
        return fields.model_dump(
            include=CHANNEL_FIELDS,
            exclude_unset=True,
        ) | {"enabled": fields.enabled}
    except ValidationError as exc:
        raise HTTPException(422, "Invalid channel settings") from exc
