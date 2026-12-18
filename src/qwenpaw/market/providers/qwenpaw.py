# -*- coding: utf-8 -*-
"""QwenPaw market provider."""

from ._skill_api import SkillApiProvider


class QwenPawProvider(SkillApiProvider):
    key = "qwenpaw"
    label = "QwenPaw"
    base_url = "https://platform.agentscope.io"
    skill_url = base_url
    category_param = "category"


provider = QwenPawProvider()
