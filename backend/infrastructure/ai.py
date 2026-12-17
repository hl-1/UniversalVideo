from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Literal

from backend.modules.accounts import service as accounts


def _boolean_option(name: str, *, default: bool | None) -> bool | None:
    raw = accounts.environment(name)
    value = str(raw).strip().lower() if raw is not None else ""
    if not value:
        return default
    if value in {"true", "1", "yes", "on"}:
        return True
    if value in {"false", "0", "no", "off"}:
        return False
    raise RuntimeError(f"{name} 只能配置为 true 或 false。")


def load_config(modality: Literal["text", "vision", "speech"] = "text", *, legacy_path: Path | None = None) -> dict[str, Any]:
    prefix, variable, label = accounts.AI_GROUPS[modality]
    if accounts.principal.get():
        settings = accounts.settings()
    else:
        settings = accounts.resolve_ai_settings({})
        environment_connection = any(accounts.environment(f"{variable}_{field}") is not None
                                     for field in ("BASE_URL", "API_KEY"))
        if not settings[f"{prefix}_api_key"] and not environment_connection:
            path = legacy_path or accounts.ROOT / "config" / "ai.json"
            if not path.is_file():
                raise RuntimeError("缺少 AI 配置：请填写 .env.universal-video.local 或根据 config/ai.example.json 创建 config/ai.json。")
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, OSError) as exc:
                raise RuntimeError("AI 配置文件不是合法 JSON。") from exc
            saved = {f"ai_{field}": value for field, value in payload.items()}
            saved["ai_api_key"] = payload.get("api_key") or os.getenv("OPENAI_API_KEY") or ""
            saved["ai_model"] = str(payload.get("model") or "").strip()
            settings = accounts.resolve_ai_settings(saved)
    config = {field: str(settings[f"{prefix}_{field}"] or "").strip() for field in ("api_key", "model", "base_url")}
    if not config["api_key"]:
        raise RuntimeError(f"{label}配置缺少 api_key，请填写对应的 {variable}_API_KEY。")
    if not config["model"]:
        if modality != "text":
            raise RuntimeError(f"请在管理后台配置{label}模型，或填写 {variable}_MODEL。")
        raise RuntimeError("AI 配置缺少 model。")
    if not config["base_url"]:
        raise RuntimeError(f"{label}配置缺少 base_url。")
    if modality == "text":
        # Request protocol switches live in configuration instead of model-name rules.
        config["stream"] = _boolean_option("LLM_STREAM", default=False)
        config["enable_thinking"] = _boolean_option("LLM_ENABLE_THINKING", default=None)
    return config
