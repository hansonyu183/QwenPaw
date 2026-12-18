# -*- coding: utf-8 -*-
"""Shared /openapi/v1/skills search and result mapping."""

from __future__ import annotations

import urllib.parse

import httpx

from ...agents.skill_system.hub import http_json_get
from ..schema import MarketResult
from .base import MARKET_SEARCH_TIMEOUT_S


class SkillApiProvider:
    key: str
    label: str
    base_url: str
    skill_url: str
    category_param: str
    prefer_slug_owner = False
    supports_browse = True

    def available(self) -> tuple[bool, str | None]:
        return True, None

    async def search(
        self,
        query: str,
        limit: int,
        page: int,
        lang: str = "en",
        category: str | None = None,
    ) -> tuple[list[MarketResult], bool, int | None]:
        url = f"{self.base_url}/openapi/v1/skills"
        page_size = max(1, min(int(limit), 100))
        params: dict[str, str | int] = {
            "page_size": page_size,
            "page_number": max(1, int(page)),
        }
        needle = query.strip()
        if needle:
            params["search"] = needle
        cat = (category or "").strip()
        if cat:
            params[self.category_param] = cat
        try:
            body = await http_json_get(
                url,
                params=params,
                timeout=MARKET_SEARCH_TIMEOUT_S,
            )
        except httpx.HTTPStatusError as e:
            raise RuntimeError(
                f"{self.label} search returned HTTP {e.response.status_code}",
            ) from e
        if not isinstance(body, dict):
            raise RuntimeError(
                f"{self.label} search failed: non-JSON response",
            )
        if not body.get("success", True):
            message = body.get("message", "unknown error")
            raise RuntimeError(f"{self.label} search failed: {message}")

        data = body.get("data")
        if not isinstance(data, dict):
            data = {}
        results: list[MarketResult] = []
        skills = data.get("skills")
        if isinstance(skills, list):
            for item in skills:
                if isinstance(item, dict):
                    converted = self._to_market_result(item, lang)
                    if converted is not None:
                        results.append(converted)

        raw_total = data.get("total")
        total = (
            raw_total
            if isinstance(raw_total, int) and raw_total >= 0
            else len(results)
        )
        has_more = page * page_size < total
        return results, has_more, total

    def _to_market_result(
        self,
        item: dict[str, object],
        lang: str,
    ) -> MarketResult | None:
        skill_id = _text(item.get("id"))
        if not skill_id:
            return None
        display_name = _text(item.get("display_name")) or skill_id
        description = _localized(item, "description", lang) or _opt_str(
            item.get("description"),
        )
        developer = _text(item.get("developer"))
        if not developer:
            if (
                self.prefer_slug_owner
                and skill_id.startswith("@")
                and "/" in skill_id
            ):
                developer = skill_id.split("/", 1)[0].lstrip("@")
            else:
                developer = _text(item.get("owner"))
        # Use the stable `id` (@owner/name), not details_url's UUID — the
        # install resolver must parse owner/name back out of source_url.
        quoted_id = urllib.parse.quote(skill_id, safe="@/")
        source_url = f"{self.skill_url}/skills/{quoted_id}"
        stats: dict[str, str | int] = {}
        downloads = _opt_int(item.get("downloads"))
        if downloads is not None:
            stats["downloads"] = downloads
        views = _opt_int(item.get("view_count"))
        if views is not None:
            stats["views"] = views
        category = _localized(item, "category", lang) or _opt_str(
            item.get("category"),
        )
        if category:
            stats["category"] = category
        return MarketResult(
            source=self.key,
            slug=skill_id,
            name=display_name,
            description=description,
            source_url=source_url,
            version=_opt_str(item.get("version")),
            author=developer or None,
            icon_url=_opt_str(item.get("logo_url")),
            stats=stats or None,
        )


def _localized(
    item: dict[str, object],
    field: str,
    lang: str,
) -> str | None:
    """Pick `locales[lang][field]`, falling back to the other locale."""
    locales = item.get("locales")
    if not isinstance(locales, dict):
        return None
    primary = "zh" if str(lang).lower().startswith("zh") else "en"
    fallback = "en" if primary == "zh" else "zh"
    for code in (primary, fallback):
        entry = locales.get(code)
        if isinstance(entry, dict):
            text = _opt_str(entry.get(field))
            if text:
                return text
    return None


def _text(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    return ""


def _opt_str(value: object) -> str | None:
    s = _text(value)
    return s or None


def _opt_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        value = value.strip()
        if value.lstrip("-").isdigit():
            return int(value)
    return None
