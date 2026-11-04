from __future__ import annotations

from backend.core import storage

import re
import subprocess
import tempfile
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

from backend.modules.accounts import service as accounts
from backend.modules.music import library
from backend.modules.music import sources as music
from backend.infrastructure import network
from backend.infrastructure.audio import probe_audio
from backend.infrastructure.runtime import executable_name
from backend.modules.music.agent import diagnostics, work


def normalize(value):
    return re.sub(r"[\W_]+", "", str(value or "").casefold())


def same_identity(first, second):
    return (first["provider"] == second["provider"] and first["identifier"] == second["identifier"]
            and normalize(first["title"]) == normalize(second["title"])
            and normalize(first["artist"]) == normalize(second["artist"])
            and (not first.get("duration") or not second.get("duration")
                 or abs(first["duration"]-second["duration"]) <= max(3, first["duration"]*.03)))


def local_path(track):
    if not track.get("filename"):
        return None
    name = track["filename"]
    if Path(name).name != name or any(c in name for c in "\\/:"):
        raise ValueError("本地歌曲路径无效")
    accounts.resource("file", name)
    path = storage.resource_path("file", name)
    if not path.is_file():
        return None
    return path


@contextmanager
def audio_file(track, charge, allow_network, check=None, verify=None):
    if check:
        check()
    local = local_path(track)
    if local:
        if verify:
            verify(local, "本地完整文件")
        yield local, "本地完整文件"
        return
    batch = work.current.get()
    cached = batch.resources.cached_audio(track) if batch else None
    if cached:
        try:
            if verify:
                verify(*cached)
        except Exception as exc:
            network.raise_if_guarded(exc)
            batch.resources.discard_audio(track)
            diagnostics.emit("audio_source", "failed", error=exc, provider=cached[1])
        else:
            batch.resources.record("audio_download", cached=True)
            diagnostics.emit("audio_download", "succeeded", cache_hit=True, song=track.get("title"))
            yield cached
            return
    if not allow_network:
        raise RuntimeError("禁止联网且没有本地完整音频")
    if track["provider"] not in {"netease", "qq", "kugou"}:
        raise RuntimeError("此来源没有可校验的完整音频")
    folder = tempfile.TemporaryDirectory(prefix="videodream-agent-")
    retained = False
    try:
        path = Path(folder.name)/"audio.media"
        def download(url, options, source):
            if check:
                check()
            with work.timing("audio_download"):
                with network.public_get(url, headers=options.get("http_headers"), stream=True, timeout=(5, 3)) as response:
                    with batch.closing(response.close) if batch else nullcontext():
                        response.raise_for_status()
                        total = 0
                        started = time.monotonic()
                        with path.open("wb") as output:
                            for chunk in response.iter_content(256*1024):
                                if check:
                                    check()
                                if time.monotonic()-started > 45:
                                    raise RuntimeError("音频校验下载超时")
                                total += len(chunk)
                                if total > 32*1024*1024:
                                    raise RuntimeError("完整音频超过校验的 32 MiB 上限")
                                output.write(chunk)
                if response.headers.get("Content-Length") and total != int(response.headers["Content-Length"]):
                    raise RuntimeError("音频传输不完整")
            if check:
                check()
            if verify:
                verify(path, source)
        registered = music.Track.model_validate(track)
        _, _, source = music.resolve(registered, {"http_headers": music.HEADERS, "socket_timeout": 10},
                                     public_only=True, validate_source=download)
        if batch:
            retained = batch.resources.retain_audio(track, folder, path, source)
        yield path, source
    finally:
        if not retained:
            folder.cleanup()


def validate(track, charge, allow_network, check=None):
    result = {"checked_at": time.time(), "playable": False, "full": False, "identity": False, "reason": "", "duration": None}
    try:
        if track["provider"] in {"netease", "qq", "kugou"} and allow_network:
            with work.timing("identity"):
                canonical = music.parse_url(track["webpage_url"]).model_dump()
            if not same_identity(track, canonical):
                result["reason"] = "平台身份或歌曲版本不匹配"
                return result
            result["identity"] = True
        elif local_path(track):
            result["identity"] = True
        else:
            result["reason"] = "无法在当前网络设置下核对歌曲身份"
            return result
        verified = False
        def verify(path, source):
            nonlocal verified
            verified = True
            with work.timing("audio_probe"):
                info = work.probe(path, library.FFMPEG_DIR, check) if check else probe_audio(path, library.FFMPEG_DIR)
            duration = info["duration"]
            result.update(playable=True, identity=True, duration=round(duration, 3), source=source)
            expected = track.get("duration")
            if source == "本地完整文件" and not expected:
                expected = duration
            if not expected or expected <= 0:
                result["reason"] = "原始时长未知，无法证明完整播放"
            elif duration < expected-max(3, expected*.03):
                result["reason"] = "音源仅试听或不完整"
            elif duration > expected+max(3, expected*.03):
                result["reason"] = "音源时长与歌曲版本不匹配"
                result["identity"] = False
            else:
                # Decode to the end as well as checking the container duration.
                command = [str(library.FFMPEG_DIR/executable_name("ffmpeg")), "-v", "error", "-xerror", "-nostdin", "-i", str(path), "-map", "0:a:0", "-f", "null", "-"]
                with work.timing("audio_decode"):
                    decoded = work.run_process(command, capture_output=True, timeout=30, check=check)
                if decoded.returncode:
                    result["reason"] = "音轨存在解码错误"
                else:
                    result.update(full=True, reason="完整音频已探测并校验时长")
            if not result["full"] and expected and expected > 0:
                from backend.modules.music.agent.faults import SourceFault
                raise SourceFault("AUDIO_INCOMPLETE", result["reason"])
        with audio_file(track, charge, allow_network, check, verify=verify) as (path, source):
            if not verified:
                verify(path, source)
    except Exception as exc:
        from backend.modules.music.agent.budget import BudgetExceeded
        from fastapi import HTTPException
        if isinstance(exc, (BudgetExceeded, HTTPException)) or getattr(exc, "agent_policy_error", False):
            raise
        result["reason"] = diagnostics.classify(exc, track.get("provider"), "audio_probe")["message"]
    finally:
        batch = work.current.get()
        if batch:
            batch.resources.discard_audio(track)
    return result
