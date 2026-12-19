# -*- coding: utf-8 -*-
"""Bind native runtime objects to one delivered workspace generation."""
from __future__ import annotations

from ..providers.hub_managed import hub_mode, runtime_directory
from ..utils.io_utils import run_sync_io


class WorkspaceGrants:
    def __init__(self, agent_id, items):
        self.agent_id = agent_id
        self.revisions = {
            key: item["grant"]
            for key, item in items.items()
            if item.get("enabled") and item.get("grant")
        }
        self.credentials = {
            key: item["credential"]
            for key, item in items.items()
            if key in self.revisions and item.get("credential")
        }
        self.local = {
            key for key, item in items.items() if item.get("preserve_local")
        }
        self.services = {}

    def current(self):
        """Never let retained tools or connections inherit a new deployment."""
        if installed.get(self.agent_id) is not self:
            return set()
        grants = runtime_directory("grants", agent_id=self.agent_id)
        return {
            key
            for key, expected in self.revisions.items()
            if grants.get(key) == expected
        }

    async def require(self, *keys):
        if not set(keys).issubset(await run_sync_io(self.current)):
            raise PermissionError("Workspace resource authorization changed")


installed: dict[str, WorkspaceGrants] = {}


def managed_grants(agent_id: str) -> WorkspaceGrants | None:
    if not hub_mode():
        return None
    if agent_id not in installed:
        raise PermissionError("No active workspace grants")
    return installed[agent_id]
