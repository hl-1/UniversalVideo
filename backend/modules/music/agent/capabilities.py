"""One registry for MCP schemas, planner capabilities and execution gates."""
from __future__ import annotations

from typing import Literal

from backend.modules.music.agent.faults import ToolInputError

Provider = Literal["netease", "qq", "kugou"]
PROVIDERS = ("netease", "qq", "kugou")
OPERATIONS = {"search_online_playlists": PROVIDERS, "get_playlist_tracks": PROVIDERS,
              "search_online_tracks": PROVIDERS}


def public(sources=None):
    sources = PROVIDERS if sources is None else sources
    return [{"provider": p, "playlist_search": p in OPERATIONS["search_online_playlists"],
             "playlist_read": p in OPERATIONS["get_playlist_tracks"], "track_search": True,
             "category_directory": False, "method": "keyword"} for p in sources if p in PROVIDERS]


def planning_tools(row, tools):
    """Fixed work is scheduled by the backend; the planner only chooses recall queries."""
    from copy import deepcopy
    result = []
    sources = row['context']['limits'].get('sources', [])
    for tool in tools:
        if tool['function']['name'] not in {'search_online_playlists', 'search_online_tracks'}:
            continue
        tool = deepcopy(tool)
        tool['function']['parameters']['properties']['provider']['enum'] = [p for p in sources if p in PROVIDERS]
        if tool['function']['parameters']['properties']['provider']['enum']:
            result.append(tool)
    return result


def validate(name, arguments, sources=None, allowed=None):
    from backend.modules.music.agent import mcp
    from pydantic import ValidationError
    if not isinstance(arguments, dict):
        raise ToolInputError("工具参数必须是 JSON 对象")
    if allowed is not None and name not in allowed:
        raise ToolInputError("当前规划阶段不允许调用此工具")
    tool = mcp.server._tool_manager.get_tool(name)
    if tool is None or name == "save_playlist":
        raise ToolInputError("模型请求的工具未获授权")
    unknown = arguments.keys() - tool.parameters.get("properties", {}).keys()
    if unknown:
        raise ToolInputError("工具包含不支持的参数")
    try:
        tool.fn_metadata.arg_model.model_validate(arguments)
    except ValidationError as exc:
        field = ".".join(str(x) for x in exc.errors()[0]["loc"])
        raise ToolInputError(f"工具参数不正确：{field}") from None
    provider = arguments.get("provider")
    if name in OPERATIONS and (provider not in OPERATIONS[name] or sources is not None and provider not in sources):
        raise ToolInputError("当前任务未授权该平台或尚未接入此操作")
    return arguments
