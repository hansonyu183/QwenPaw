# -*- coding: utf-8 -*-
"""Trusted Hub extensions, separate from user-uploaded runtime archives."""
import os
from dataclasses import dataclass
from typing import Callable

from pydantic import ImportString, TypeAdapter


@dataclass(frozen=True)
class PluginAdmin:
    plugin_id: str
    html: str
    handle: Callable[[str, dict | None], dict] | None
    credentials: Callable[[str, str, dict | None], dict] | None = None


class PluginAdmins:
    def __init__(self, root, auth):
        self._auth = auth
        self._pages: dict[str, PluginAdmin] = {}
        for name in os.environ.get("QWENPAW_HUB_PLUGIN_ADMINS", "").split():
            factory = TypeAdapter(ImportString).validate_python(name)
            self.register(factory(root, self.users))

    def users(self):
        return {
            user.user_id: user.username
            for user in self._auth.list_users()
            if not user.disabled
        }

    def register(self, admin: PluginAdmin):
        key = "plugin/" + admin.plugin_id
        if key in self._pages:
            raise ValueError("Duplicate plugin admin: " + key)
        self._pages[key] = admin

    def for_resource(self, row):
        if row["enabled"]:
            return self._pages.get(row["key"])
        return None
