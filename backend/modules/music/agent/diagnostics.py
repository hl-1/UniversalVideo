"""Bounded scene diagnostics; public messages never contain transport secrets."""
from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler

import requests
from fastapi import HTTPException

from backend.modules.music.agent.faults import ModelFault, SourceFault

logger = logging.getLogger("videodream.music-agent.trace")
current_run = ContextVar("music_diagnostic_run", default=None)
current_song = ContextVar("music_diagnostic_song", default=None)
_setup_lock = threading.Lock()
MAX_EVENTS = 120
STAGES = {
    "lifecycle": "任务", "parse": "理解听歌需求", "planning": "规划检索", "tools": "执行工具",
    "parameters": "校验工具参数", "search_online_playlists": "搜索歌单", "get_playlist_tracks": "读取歌单",
    "search_online_tracks": "搜索单曲", "search_my_music": "检索个人音乐库", "list_music_categories": "查询平台能力",
    "get_track_features": "分析歌曲", "validate_tracks": "校验完整播放", "lyrics": "获取歌词",
    "lyrics_prefetch": "预取歌词", "semantic": "分析歌词", "features": "读取歌曲特征",
    "audio_features": "分析音频特征", "audio_download": "下载完整音频", "identity": "核对歌曲身份",
    "audio_probe": "检查音频时长", "audio_decode": "完整解码校验", "source_request": "请求音乐来源",
    "audio_source": "解析音源", "budget": "结算预算", "done": "生成结束",
}
PROVIDERS = {"netease": "网易云", "qq": "QQ 音乐", "kugou": "酷狗", "lrclib": "LRCLIB"}
STATUSES = {"started": "开始", "succeeded": "完成", "failed": "失败", "empty": "无结果",
            "rejected": "已拒绝", "skipped": "已跳过", "switching": "切换来源", "cancelled": "已取消", "limited":"达到上限",
            'usage_pending':'待核对用量'}


def configure():
    with _setup_lock:
        if logger.handlers:
            return
        from backend.core.paths import ROOT_DIR
        folder = ROOT_DIR / ".run"
        folder.mkdir(exist_ok=True)
        handlers = [logging.StreamHandler(), RotatingFileHandler(folder / "music-agent.log", maxBytes=10*1024*1024,
                                                                backupCount=3, encoding="utf-8")]
        for handler in handlers:
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False


def safe(value, limit=200):
    text = str(value or "")
    text = re.sub(r"https?://[^\s<>]+", "[链接已隐藏]", text)
    text = re.sub(r"(?i)bearer\s+[^\s,;]+", "Bearer [已隐藏]", text)
    text = re.sub(r"(?i)(bearer\s+|(?:api[_-]?key|token|password|secret|authorization)\s*[:=]\s*)[^\s,;]+", r"\1[已隐藏]", text)
    return text[:limit]


def leaves(error):
    if isinstance(error, BaseExceptionGroup):
        return [leaf for child in error.exceptions for leaf in leaves(child)]
    return [error]


def unwrap(error):
    errors = leaves(error)
    # Policy failures must never become a recoverable source failure because a
    # transport also raised an error while closing its task group.
    return next((e for e in errors if isinstance(e, (ModelFault, HTTPException)) or getattr(e, "agent_policy_error", False)), errors[0])


def classify(error, provider=None, stage=None):
    error = unwrap(error)
    prefix = PROVIDERS.get(provider, safe(provider, 40))
    prefix = prefix + "：" if prefix else ""
    code, message, retryable = "EXECUTION_FAILED", "当前步骤执行失败，请查看执行记录后重试", False
    status = getattr(error, "status_code", None)
    if getattr(error, 'public_error', None):
        return error.public_error | {'message':safe(error.public_error['message'])}
    if isinstance(error, SourceFault):
        code, message, retryable = error.code, safe(error.message), error.retryable
    elif type(error).__name__ == "BudgetExceeded":
        code, message = "LIMIT_REACHED", safe(str(error))
    elif isinstance(error, ModelFault):
        code, message = "MODEL_STOP", safe(str(error))
    elif type(error).__name__ == "UsagePending":
        code, message = "MODEL_USAGE_PENDING", safe(str(error))
    elif getattr(error, "agent_policy_error", False):
        code, message = "TASK_STOPPED", safe(str(error))
    elif isinstance(error, HTTPException):
        code = {401: "AUTH_REQUIRED", 403: "ACCESS_DENIED", 409: "TASK_STOPPED", 413: "SNAPSHOT_LIMIT", 422: "INVALID_ARGUMENTS", 503: "SERVICE_UNAVAILABLE"}.get(status, "REQUEST_FAILED")
        message = safe(error.detail)
    elif isinstance(error, (requests.Timeout, TimeoutError)) or type(error).__name__ in {"ReadTimeout", "ConnectTimeout", "APITimeoutError"}:
        code, message, retryable = (("MODEL_TIMEOUT", "模型请求超时，已停止后续调用", False) if stage in {"parse", "planning", "semantic"}
                                    else ("SOURCE_TIMEOUT", "来源请求超时", True))
    elif isinstance(error, requests.HTTPError) or status is not None:
        response = getattr(error, "response", None)
        status = status if status is not None else getattr(response, "status_code", None)
        code, message = {401: ("SOURCE_AUTH_REQUIRED", "来源要求登录或授权"), 403: ("SOURCE_ACCESS_DENIED", "来源拒绝访问"),
                         429: ("SOURCE_RATE_LIMITED", "来源请求受限"), 404: ("SOURCE_NOT_FOUND", "来源资源不存在")}.get(status, ("SOURCE_HTTP_ERROR", "来源服务请求失败"))
        retryable = status == 429 or (status is not None and status >= 500)
        if stage in {"parse", "planning", "semantic"}:
            code, message, retryable = {400:("MODEL_PARAMETERS_REJECTED", "模型服务不接受当前请求参数，请检查模型和工具配置", False),
                401:("MODEL_AUTH_FAILED", "模型密钥无效，请更新模型配置", False),
                402:("MODEL_BALANCE_INSUFFICIENT", "模型服务余额不足", False),
                403:("MODEL_ACCESS_DENIED", "模型服务拒绝授权", False),
                404:("MODEL_NOT_FOUND", "模型名称或接口地址不存在，请检查模型配置", False),
                422:("MODEL_PARAMETERS_REJECTED", "模型服务不接受当前请求参数，请检查模型和工具配置", False),
                429:("MODEL_RATE_LIMITED", "模型服务请求受限，请稍后重试", False)}.get(status,
                    ("MODEL_SERVICE_UNAVAILABLE", "模型服务暂时不可用，请稍后重试", False) if status and status >= 500 else
                    ("MODEL_REQUEST_FAILED", "模型接口调用失败，请查看对应请求的执行记录", False))
    elif isinstance(error, requests.ConnectionError) or type(error).__name__ in {"APIConnectionError", "ConnectError"}:
        code, message, retryable = (("MODEL_CONNECTION_FAILED", "无法连接模型服务", False) if stage in {"parse", "planning", "semantic"}
                                    else ("SOURCE_CONNECTION_FAILED", "无法连接音乐来源", True))
    elif isinstance(error, (ValueError, KeyError, TypeError)):
        code, message, retryable = (('MODEL_INVALID_RESPONSE','模型返回的数据格式异常',False) if stage in {'parse','planning','semantic'} else
                                  ('SOURCE_INVALID_RESPONSE','来源返回的数据格式异常',True))
    elif stage in {"audio_download", "audio_probe", "audio_decode", "audio_features", "audio_source"}:
        code, message, retryable = "AUDIO_INVALID", "音源不可用、音频不完整或版本不匹配", True
    result = {"code": code, "message": prefix + message, "retryable": retryable}
    if status is not None:
        result["http_status"] = status
    if isinstance(error, SourceFault) and error.business_code is not None:
        result["business_code"] = safe(error.business_code, 32)
    if type(error).__name__ == 'UsagePending':
        result['details'] = error.details
    return result


def build(stage, status, *, run_id=None, error=None, message=None, **fields):
    if current_song.get():
        fields.setdefault("song", current_song.get())
    payload = {"id": secrets.token_hex(8), "at": time.time(), "stage": stage, "status": status}
    allowed = {"tool", "provider", "query", "song", "count", "elapsed_ms", "http_status", "business_code",
               "request_id", "actual", "reserved", "unconfirmed", "exception_type", "cache_hit", "reason", "page", "playlist_id",
               "input_tokens", "input_limit", "output_tokens", "output_limit", "phase", 'dispatched'}
    payload.update({k: safe(v, 150) if isinstance(v, str) else v for k, v in fields.items() if k in allowed and v is not None})
    label = " · ".join(filter(None, [PROVIDERS.get(payload.get("provider"), payload.get("provider")), STAGES.get(stage, stage)]))
    payload["message"] = safe(message) if message else f"{label}：{STATUSES.get(status, status)}"
    if error:
        payload["error"] = error
        payload["message"] = error["message"]
    logger.log(logging.WARNING if status in {"failed", "rejected"} else logging.INFO,
               json.dumps({"run_id": run_id, **payload}, ensure_ascii=False, default=str))
    return payload


def append(context, event):
    return context | {"diagnostics": (context.get("diagnostics", []) + [event])[-MAX_EVENTS:]}


def emit(stage, status, *, run_id=None, error=None, persist=True, **fields):
    run_id = run_id or current_run.get()
    if not run_id:
        return None
    if isinstance(error, BaseException):
        fields["exception_type"] = type(unwrap(error)).__name__
        error = classify(error, fields.get("provider"), stage)
    event = build(stage, status, run_id=run_id, error=error, **fields)
    if persist:
        # This function is used outside business transactions. Ledger code uses
        # build/append in its existing transaction to avoid nested row locks.
        try:
            from backend.modules.music import library
            from backend.modules.music.agent import store
            from backend.modules.music.discovery import usage
            with library.database() as cursor:
                usage.lock_run(cursor, run_id)
                row = store.get(cursor, run_id, lock=True)
                if row["status"] not in {"pending", "running"}:
                    return event
                store.update(cursor, row, context=append(row["context"], event))
        except Exception as exc:
            logger.warning("diagnostic_publish_failed run=%s type=%s", run_id, type(exc).__name__)
    return event


@contextmanager
def scope(run_id):
    token = current_run.set(run_id)
    try:
        yield
    finally:
        current_run.reset(token)


@contextmanager
def song(track):
    token = current_song.set(f"{track.get('title', '')} · {track.get('artist', '')}"[:150])
    try:
        yield
    finally:
        current_song.reset(token)


@contextmanager
def span(stage, **fields):
    started = time.monotonic()
    emit(stage, "started", **fields)
    try:
        yield fields
    except BaseException as exc:
        emit(stage, "limited" if classify(exc)["code"] == "LIMIT_REACHED" else "failed",
             error=exc, elapsed_ms=round((time.monotonic()-started)*1000), **fields)
        raise
    else:
        emit(stage, "succeeded", elapsed_ms=round((time.monotonic()-started)*1000), **fields)
