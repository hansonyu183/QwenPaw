# -*- coding: utf-8 -*-
"""ModelScope market provider."""

from ._skill_api import SkillApiProvider


class ModelScopeProvider(SkillApiProvider):
    key = "modelscope"
    label = "ModelScope"
    base_url = "https://www.modelscope.cn"
    skill_url = "https://modelscope.cn"
    category_param = "filter.category"
    prefer_slug_owner = True


provider = ModelScopeProvider()
