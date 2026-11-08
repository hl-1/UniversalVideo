"""Lossless MP4 delivery through bounded local pipes, without a full-file spool."""
from __future__ import annotations

import errno
import json
import math
import re
import subprocess
import tempfile
import threading
import time
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException

from backend.core import paths, storage
from backend.infrastructure import runtime, video_network, video_proxy
from backend.infrastructure.ytdlp import PreparationError
from backend.modules.video import bilibili_access, preview_streams


class Input(preview_streams.RemoteMP4):
    def __init__(self, page, member, check):
        super().__init__(SimpleNamespace(value={"referer": page}), member["url"], check, lambda size: None)
        self.member, self.response = member, None

    def open(self, start, end):
        self.check()
        headers = self.member.get("headers", {}) | {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
        validator = self.member.get("etag") or self.member.get("last_modified")
        if validator and not validator.startswith("W/"):
            headers["If-Range"] = validator
        response = video_network.get(self.url, referer=self.job.value["referer"],
            headers=headers,
            stream=True, timeout=(5, 5))
        self.response = response
        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
        if (response.status_code != 206 or not match or int(match[1]) != start
                or int(match[2]) != min(end, int(match[3]) - 1)
                or (self.total is not None and self.total != int(match[3]))
                or (self.member.get("total") and self.member["total"] != int(match[3]))
                or any(self.member.get(key) and self.member[key] != response.headers.get(header)
                       for key, header in (("etag", "ETag"), ("last_modified", "Last-Modified")))):
            response.close()
            raise preview_streams.Unavailable()
        self.total = int(match[3])
        for key, header in (("etag", "ETag"), ("last_modified", "Last-Modified")):
            if response.headers.get(header):
                self.member[key] = response.headers[header]
        return response

    def close(self):
        if self.response:
            self.response.close()


def prepare(page, info, ydl):
    """Check bounded metadata before choosing a pipeline or opening a target writer."""
    members = info.get("requested_formats") or [info]
    if not 1 <= len(members) <= 2 or not any(m.get("vcodec") not in {None, "none"} for m in members):
        return None
    candidates = []
    for member in members:
        if (member.get("ext") not in {"mp4", "m4a"} or member.get("has_drm")
                or member.get("protocol") not in {None, "http", "https"} or not member.get("url")):
            return None
        headers = dict(ydl.params.get("http_headers", {})) | member.get("http_headers", {})
        cookie = ydl.cookiejar.get_cookie_header(member["url"])
        if cookie:
            headers["Cookie"] = cookie
        candidates.append({"url": member["url"], "headers": headers,
            "video": member.get("vcodec") not in {None, "none"},
            "audio": member.get("acodec") not in {None, "none"}})
    access = ydl.bilibili_access
    def check():
        ydl.check()
    root = storage.directory("temp")
    try:
        with tempfile.TemporaryDirectory(prefix="mux-check-", dir=root) as directory:
            for index, member in enumerate(candidates):
                source = Input(page, member, check)
                try:
                    sample = Path(directory) / f"{index}.mp4"
                    source.inspect(sample)
                    probe = subprocess.run([str(paths.FFMPEG_DIR / runtime.executable_name("ffprobe")),
                        "-v", "error", "-show_streams", "-of", "json", str(sample)], capture_output=True, timeout=8, check=True)
                    tracks = json.loads(probe.stdout).get("streams", [])
                    for kind in ("video", "audio"):
                        if member[kind] and not any(s.get("codec_type") == kind for s in tracks):
                            raise preview_streams.Unavailable()
                    if any(s.get("codec_name") not in {"h264", "hevc", "av1", "aac", "alac", "mp3"} for s in tracks if s.get("codec_type") in {"video", "audio"}):
                        raise preview_streams.Unavailable()
                    member["total"] = source.total
                finally:
                    source.close()
    except HTTPException:
        raise
    except (OSError, ValueError, subprocess.SubprocessError, preview_streams.Unavailable, PreparationError):
        return None
    duration = float(info.get("duration") or 0)
    check()
    return {"mode": "stream", "stream_inputs": candidates,
            "expected_duration": duration if math.isfinite(duration) and duration > 0 else 0,
            "access_revision": access.revision if access else None}


def stream(plan):
    from backend.modules.delivery import service
    claimed = service.accounts.redis_client().eval("""if redis.call('HGET',KEYS[1],'status') ~= 'ready' then return 0 end;
        redis.call('HSET',KEYS[1],'status','running','stream_status','running'); return 1""", 1, service.key("state", plan["uid"], plan["id"]))
    if not claimed:
        raise HTTPException(409, "本次下载已启动或结束，请重新点击下载。")
    try:
        access = bilibili_access.capture(plan["page"], verify=False)
        if access and access.revision != plan.get("access_revision"):
            raise HTTPException(409, "B站连接状态已变化，请刷新画质后重新下载。")
        with video_proxy.scope(plan["page"]), bilibili_access.scope(plan["page"], access):
            yield from _stream(plan, access, service)
    except Exception:
        service.update(plan, status="failed", phase="failed", stream_status="failed", error="音视频下载失败，请刷新画质后重试。")
        raise


def _stream(plan, access, service):
    stopped, errors, lock = threading.Event(), [], threading.Lock()
    inputs, pipes, threads, completed = [], [], [], []
    process = None
    source_bytes, output_bytes, duration = 0, 0, 0.0
    last_bytes, last_time = 0, time.monotonic()
    speed, last_output = -1.0, time.monotonic()
    checked_at = 0.0
    total = sum(m["total"] for m in plan["stream_inputs"])
    directory = None

    def check():
        nonlocal checked_at
        if stopped.is_set():
            raise RuntimeError("下载已停止。")
        now = time.monotonic()
        if now - checked_at >= .5:
            service.check(plan)
            checked_at = now
        if access:
            access.check()

    def publish(*, final=False):
        nonlocal speed, last_bytes, last_time
        with lock:
            now = time.monotonic()
            elapsed = now - last_time
            if elapsed >= .5:
                speed = (source_bytes - last_bytes) / elapsed
                last_bytes, last_time = source_bytes, now
            snapshot = dict(source_bytes=source_bytes, source_total=total, source_speed=speed,
                transferred_bytes=output_bytes, stream_status="verified" if final else "running")
        service.update(plan, status="running", phase="delivered" if final else "transferring", **snapshot)

    def feed(source, pipe, done):
        nonlocal source_bytes
        def chunks():
            nonlocal source_bytes
            for chunk in source.feed():
                with lock:
                    source_bytes += len(chunk)
                yield chunk
        iterator = chunks()
        try:
            try:
                pipe.send(iterator)
            except OSError as exc:
                if exc.errno not in {errno.EPIPE, 109, 232}:
                    raise
                # A demuxer can finish before trailing index bytes. Still verify
                # the entire guarded response rather than treating EPIPE as EOF.
                for _ in iterator:
                    check()
            done.set()
        except Exception as exc:
            errors.append(exc)
            if process and process.poll() is None:
                process.kill()
        finally:
            source.close()

    def progress():
        nonlocal duration
        for line in process.stderr:
            if line.startswith(b"out_time_us="):
                try:
                    duration = max(duration, int(line.partition(b"=")[2]) / 1_000_000)
                except ValueError:
                    pass

    def watch():
        try:
            while not stopped.wait(.5):
                check()
                if time.monotonic() - last_output > 60:
                    raise RuntimeError("下载超过 60 秒没有输出，请重试。")
                publish()
        except Exception as exc:
            errors.append(exc)
            if process and process.poll() is None:
                process.kill()
            for source in inputs:
                source.close()

    def start(target, *args):
        thread = threading.Thread(target=copy_context().run, args=(target, *args), daemon=True, name="delivery-mux")
        threads.append(thread)
        thread.start()

    try:
        service.update(plan, status="running", phase="preparing", stream_status="running", source_bytes=0, source_total=total, source_speed=-1)
        directory = tempfile.TemporaryDirectory(prefix="mux-", dir=storage.directory("temp", uid=plan["uid"]))
        command = [str(paths.FFMPEG_DIR / runtime.executable_name("ffmpeg")), "-nostdin", "-hide_banner", "-loglevel", "error", "-progress", "pipe:2"]
        for index, member in enumerate(plan["stream_inputs"]):
            source = Input(plan["page"], member, check)
            inputs.append(source)
            source.inspect(Path(directory.name) / f"{index}.mp4")
            pipe = preview_streams.LocalPipe(Path(directory.name), f"{plan['id']}-{index}", check)
            pipes.append(pipe)
            command += ["-thread_queue_size", "32", "-protocol_whitelist", "file,pipe", "-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0", "-i", pipe.path]
        video = next(i for i, m in enumerate(plan["stream_inputs"]) if m["video"])
        audio = next((i for i, m in enumerate(plan["stream_inputs"]) if m["audio"]), None)
        command += ["-map", f"{video}:v:0"]
        if audio is not None:
            command += ["-map", f"{audio}:a:0"]
        command += ["-c", "copy", "-sn", "-dn", "-flush_packets", "1", "-movflags", "+empty_moov+default_base_moof+frag_keyframe", "-frag_duration", "2000000", "-f", "mp4", "pipe:1"]
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        start(progress)
        start(watch)
        for source, pipe in zip(inputs, pipes):
            done = threading.Event()
            completed.append(done)
            start(feed, source, pipe, done)
        while chunk := process.stdout.read(64 * 1024):
            check()
            output_bytes += len(chunk)
            last_output = time.monotonic()
            yield chunk
        code = process.wait(timeout=10)
        for thread in threads:
            if thread is not threads[1]:
                thread.join(timeout=6)
        expected = plan.get("expected_duration", 0)
        if (code or errors or not all(done.is_set() for done in completed) or source_bytes != total
                or not output_bytes or duration <= 0 or (expected and abs(duration - expected) > max(3, expected * .03))):
            raise RuntimeError("音视频不完整或合并失败，请重新下载。")
        check()
        stopped.set()
        threads[1].join(timeout=6)
        if threads[1].is_alive():
            raise RuntimeError("下载进度尚未停止，无法确认完整性。")
        publish(final=True)
    except GeneratorExit:
        service.update(plan, status="cancelled", phase="cancelled", stream_status="cancelled")
        raise
    except Exception:
        service.update(plan, status="failed", phase="failed", stream_status="failed", error="音视频传输或完整性校验失败，请重新下载。")
        raise
    finally:
        stopped.set()
        if process and process.poll() is None:
            process.kill()
        for source in inputs:
            source.close()
        for thread in threads:
            thread.join(timeout=6)
        for pipe in pipes:
            pipe.close()
        if process:
            process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()
        if directory:
            directory.cleanup()
