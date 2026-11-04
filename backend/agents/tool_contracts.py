"""Model tool schemas derived from the executable contract, with explicit provider policy."""
from copy import deepcopy
import json
from urllib.parse import urlparse

from fastapi import HTTPException
from backend.modules.accounts.service import environment


def mode(model):
    host = urlparse(model['base_url']).hostname or ''
    try:
        configured = json.loads(environment('VIDEODREAM_AGENT_TOOL_SCHEMA_MODES', '{}'))
        value = configured.get(host + '/' + model['model'], configured.get(host,
            'strict' if host == 'api.openai.com' else 'validated'))
        if value not in {'strict', 'validated'}:
            raise ValueError('unsupported mode')
        return value
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(503, '工具参数约束模式配置无效') from None


def prepare(tools, model):
    if not tools:
        return tools
    strict = mode(model) == 'strict'
    def schema(value):
        if not isinstance(value, dict):
            return value
        value.pop('default', None)
        if value.get('type') == 'object' or 'properties' in value:
            if value.get('additionalProperties') not in (None, False) or 'properties' not in value:
                raise HTTPException(503, '当前工具包含开放对象，无法使用严格参数模式')
            value['additionalProperties'] = False
            value['required'] = list(value.get('properties', {}))
        for key, child in value.items():
            if isinstance(child, dict):
                schema(child)
            elif isinstance(child, list):
                for item in child:
                    schema(item)
        return value
    result = deepcopy(tools)
    for tool in result:
        function = tool['function']
        function['strict'] = strict
        if strict:
            schema(function['parameters'])
    return result
