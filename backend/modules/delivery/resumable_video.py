"""Account-owned resumable input blocks and one immutable growing MP4 generation.

The worker owns FFmpeg independently of browser requests.  A restarted muxer
always gets a new generation; only validated source blocks can cross generations.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import threading
import time
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace

import requests
from fastapi import HTTPException

from backend.core import paths, storage
from backend.infrastructure import video_proxy
from backend.infrastructure.ytdlp import PreparationError
from backend.modules.delivery import video_stream
from backend.modules.video import bilibili_access, preview_streams


TTL = 24 * 3600
COMPLETE_TTL = 3600
BLOCK = 2 * 1024 * 1024
MIN_FREE = 512 * 1024 * 1024
DEFAULT_QUOTA = 20 * 1024 ** 3
MAX_CHUNK = 1024 * 1024
_guard = threading.RLock()
_jobs = {}


class ResumeError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _service():
    from backend.modules.delivery import service
    return service


def _root(plan, *, create=False):
    identity = str(plan["id"])
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", identity):
        raise HTTPException(404, "下载不存在。")
    root = storage.contained(storage.directory("temp", uid=int(plan["uid"]), create=create) / "resumable" / identity)
    if create:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def _validator(member):
    etag = member.get("etag", "")
    if etag and not etag.startswith("W/"):
        return ["ETag", etag]
    identity = member.get("validator")
    if isinstance(identity, (tuple, list)) and len(identity) == 2 and identity[0] == "Last-Modified" and identity[1] == member.get("last_modified"):
        return list(identity)
    return []


def _specs(plan):
    members = plan.get("stream_inputs") or []
    if not 1 <= len(members) <= 2:
        raise HTTPException(409, "下载源已过期，请刷新下载源后继续。")
    result = []
    for member in members:
        total = member.get("total")
        if isinstance(total, bool) or not isinstance(total, int) or total <= 0:
            raise HTTPException(422, "视频源长度未知，无法建立恢复任务。")
        result.append({"total": total, "video": bool(member.get("video")), "audio": bool(member.get("audio")), "validator": _validator(member)})
    return result


def _identity(plan):
    request = plan.get("request", {})
    value = [plan.get("page") or plan.get("source_url"), plan.get("media_identity"), request.get("format_id"), request.get("media_type", "video")]
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _size(directory):
    return sum(path.stat().st_size for path in directory.rglob("*") if path.is_file() and not path.is_symlink()) if directory.is_dir() else 0


def _quota():
    try:
        return max(MIN_FREE, int(_service().accounts.environment("VIDEODREAM_VIDEO_RESUME_QUOTA_BYTES", str(DEFAULT_QUOTA))))
    except (ValueError, TypeError):
        return DEFAULT_QUOTA


def _space(plan, budget):
    parent = _root(plan, create=True).parent
    occupied = 0
    for directory in parent.iterdir():
        if not directory.is_dir() or directory.is_symlink() or directory.name == str(plan["id"]):
            continue
        actual, reserved = _size(directory), 0
        try:
            manifest = json.loads((directory / "manifest.json").read_text("utf-8"))
            if manifest.get("status") not in {"completed", "cancelled"} and manifest.get("expires_at", 0) > time.time():
                reserved = int(manifest.get("budget_bytes", 0))
        except (OSError, ValueError, TypeError):
            pass
        occupied += max(actual, reserved)
    current = _size(_root(plan))
    if occupied + max(current, budget) > _quota():
        raise HTTPException(507, "本账号下载缓存超过配额，请清理旧任务后重试。")
    if shutil.disk_usage(parent).free < max(0, budget - current) + MIN_FREE:
        raise HTTPException(507, "磁盘空间不足，下载缓存需要预留约两倍视频大小及 512 MiB 余量。")


def _failure(error):
    if isinstance(error, ResumeError):
        return error.code, str(error)
    if isinstance(error, HTTPException):
        if error.status_code in {401, 403}:
            return "authorization", "登录或账号权限已失效，请重新登录后重试。"
        return "source_changed", "账号或视频源状态已变化，请刷新下载源后继续。"
    if isinstance(error, OSError) and error.errno in {errno.ENOSPC, errno.EDQUOT}:
        return "disk_space", "磁盘空间不足，清理空间后可继续。"
    if isinstance(error, (requests.RequestException, PreparationError)):
        return "network", "源站连接中断，已保留下载缓存，可继续重试。"
    if isinstance(error, preview_streams.Unavailable):
        return "source_changed", "视频源范围或版本校验失败，请刷新下载源后继续。"
    return "mux_failed", "合并或完整性校验失败，已保留源缓存，可继续重新生成视频。"


class Job:
    def __init__(self, plan, meta):
        self.plan, self.meta = dict(plan), meta
        self.plan.setdefault("sid", meta.get("origin_sid"))
        self.root = _root(plan)
        self.lock, self.stop = threading.RLock(), threading.Event()
        self.thread = None
        self.block_locks = {}
        self.paused_since, self.paused_total = None, 0.0
        self.last_check, self.last_saved = 0.0, 0.0
        self.network_bytes, self.speed_bytes, self.speed_time = 0, 0, time.monotonic()
        self.last_failure = None
        self.clock = SimpleNamespace(monotonic=self.logical_time)

    def logical_time(self):
        with self.lock:
            now = time.monotonic()
            return now - self.paused_total - (now - self.paused_since if self.paused_since is not None else 0)

    def paused(self):
        return self.meta["status"] == "paused"

    def live(self):
        return self.thread is not None and self.thread.is_alive()

    def verify(self, plan):
        session = plan.get("origin_sid", plan.get("sid"))
        if (int(plan["uid"]) != self.meta["uid"] or str(plan["id"]) != self.meta["id"]
                or session != self.meta.get("origin_sid")
                or plan.get("device_id") != self.meta.get("device_id")):
            raise HTTPException(404, "本设备没有此下载记录。")

    def snapshot(self):
        with self.lock:
            result = {name: self.meta.get(name) for name in (
                "status", "generation", "stage", "source_bytes", "source_total", "source_speed", "output_bytes",
                "committed_bytes", "error", "error_code", "expires_at", "source_cached_bytes")}
            result["resumable"] = True
            return result

    def persist(self, *, touch=True):
        with self.lock:
            now = time.time()
            if touch:
                self.meta["updated_at"] = now
                self.meta["expires_at"] = now + (COMPLETE_TTL if self.meta["status"] in {"completed", "cancelled"} else TTL)
            temporary = storage.contained(self.root / "manifest.tmp")
            with temporary.open("w", encoding="utf-8") as target:
                json.dump(self.meta, target, ensure_ascii=False, separators=(",", ":"))
                target.flush()
                os.fsync(target.fileno())
            temporary.replace(self.root / "manifest.json")
            client = _service().accounts.redis_client()
            client.hset(_service().key("resume", self.meta["uid"], self.meta["id"]), mapping={key: "" if value is None else str(value) for key, value in self.snapshot().items()})
            client.expire(_service().key("resume", self.meta["uid"], self.meta["id"]), max(1, int(self.meta["expires_at"] - now)))
            self.last_saved = time.monotonic()

    def check(self, plan=None):
        while True:
            if self.stop.is_set():
                raise ResumeError("cancelled", "下载已取消。")
            now = time.monotonic()
            with self.lock:
                if time.time() > self.meta["expires_at"]:
                    raise ResumeError("expired", "恢复任务已过期，请重新下载。")
                needs_check = now - self.last_check >= .5
                if needs_check:
                    self.last_check = now
                paused = self.paused()
            if needs_check:
                try:
                    _service().check(self.plan)
                except Exception as error:
                    self.last_failure = error
                    raise
            if not paused:
                return
            self.stop.wait(.1)

    def update(self, plan, **changes):
        with self.lock:
            if self.stop.is_set() or self.meta["status"] in {"cancelled", "completed"}:
                return False
            if changes.get("status") == "failed":
                return False
            self.meta["source_bytes"] = min(self.meta["source_total"], max(self.meta["source_cached_bytes"], int(changes.get("source_bytes", self.meta["source_bytes"]))))
            if changes.get("stream_status") == "verified":
                self.meta["verified"] = True
                self.meta["stage"] = "verifying"
            elif self.meta["status"] != "paused":
                phase = changes.get("phase")
                self.meta["stage"] = {"preparing": "preparing", "transferring": "transferring", "delivered": "verifying"}.get(phase, self.meta["stage"])
            if time.monotonic() - self.last_saved >= .5 or self.meta.get("verified"):
                self.persist()
            return True

    def receive(self, size):
        with self.lock:
            self.network_bytes += size
            elapsed = time.monotonic() - self.speed_time
            if elapsed >= .5:
                self.meta["source_speed"] = max(0, (self.network_bytes - self.speed_bytes) / elapsed)
                self.speed_time, self.speed_bytes = time.monotonic(), self.network_bytes

    def coverage(self):
        total = 0
        for index in range(len(self.meta["sources"])):
            right = -1
            for block in sorted((entry for entry in self.meta["blocks"].values() if entry["source"] == index), key=lambda entry: entry["start"]):
                total += max(0, block["end"] - max(right, block["start"] - 1))
                right = max(right, block["end"])
        self.meta["source_cached_bytes"] = self.meta["source_bytes"] = min(total, self.meta["source_total"])

    def source(self, index, page, member, check, receive=None):
        return CachedInput(self, index, page, member, check, receive)

    def run(self):
        try:
            self.check()
            page = self.plan.get("page") or self.plan.get("source_url")
            access = bilibili_access.capture(page, verify=False)
            if access and access.revision != self.meta.get("access_revision"):
                raise ResumeError("source_changed", "B站账号绑定已变化，请重新下载。")
            adapter = SimpleNamespace(check=self.check, update=self.update, clock=self.clock, paused=self.paused)
            indexes = {id(member): index for index, member in enumerate(self.plan["stream_inputs"])}
            def factory(page, member, check, receive=None):
                return self.source(indexes[id(member)], page, member, check, receive)
            output = storage.contained(self.root / f"output.{self.meta['generation']}.mp4")
            with video_proxy.scope(page), bilibili_access.scope(page, access), output.open("wb", buffering=0) as target:
                stream = video_stream._stream(self.plan, access, adapter, input_factory=factory)
                try:
                    for data in stream:
                        self.check()
                        if shutil.disk_usage(self.root).free < MIN_FREE + len(data):
                            raise ResumeError("disk_space", "磁盘空间不足，清理空间后可继续。")
                        position = 0
                        while position < len(data):
                            written = target.write(data[position:])
                            if not written:
                                raise ResumeError("disk_space", "视频缓存写入失败，清理空间后可继续。")
                            position += written
                        with self.lock:
                            self.meta["output_bytes"] += len(data)
                            if self.meta["output_bytes"] + self.meta["source_cached_bytes"] > self.meta["budget_bytes"]:
                                raise ResumeError("quota", "下载缓存超过预留配额，请清理空间后重试。")
                            if time.monotonic() - self.last_saved >= .5:
                                self.persist()
                    os.fsync(target.fileno())
                finally:
                    stream.close()
            with self.lock:
                if not self.meta.get("verified") or not self.meta["output_bytes"]:
                    raise ResumeError("mux_failed", "视频完整性校验失败，已保留源缓存，可继续重试。")
                self.meta.update(status="verified", stage="verified", source_speed=0, source_bytes=self.meta["source_total"])
                self.persist()
            _service().update(self.plan, status="running", phase="delivered", stream_status="verified", transferred_bytes=self.meta["output_bytes"], source_bytes=self.meta["source_bytes"], source_total=self.meta["source_total"], source_speed=0)
        except Exception as error:
            with self.lock:
                if self.stop.is_set():
                    self.meta.update(status="cancelled", stage="cancelled", error="", error_code="", source_speed=0)
                else:
                    code, message = _failure(self.last_failure or error)
                    self.meta.update(status="retryable", stage="retryable", error=message, error_code=code, source_speed=0, verified=False)
                self.persist()
        finally:
            if self.stop.is_set():
                self.clear_media()

    def clear_media(self):
        with self.lock:
            for path in self.root.iterdir():
                if path.name.startswith("output.") or path.name == "blocks":
                    if path.is_dir() and not path.is_symlink():
                        shutil.rmtree(path)
                    else:
                        path.unlink(missing_ok=True)
            self.meta["blocks"] = {}
            self.meta["source_cached_bytes"] = 0
            self.persist(touch=False)

    def start(self, *, replace=False):
        if self.live():
            return
        if not self.plan.get("stream_inputs"):
            raise HTTPException(409, "下载源已过期，请刷新下载源后继续。")
        _refresh(self, self.plan)
        _space(self.plan, self.meta["budget_bytes"])
        if replace:
            for path in self.root.glob("output.*.mp4"):
                path.unlink(missing_ok=True)
            self.meta.update(generation=secrets.token_hex(16), output_bytes=0, committed_bytes=0, verified=False)
            # A weak/missing validator cannot establish identity across muxers.
            discarded = {index for index, spec in enumerate(self.meta["sources"]) if not spec["validator"]}
            for name, block in list(self.meta["blocks"].items()):
                if block["source"] in discarded:
                    (self.root / "blocks" / name).unlink(missing_ok=True)
                    del self.meta["blocks"][name]
            self.coverage()
        self.stop.clear()
        self.last_failure = None
        self.paused_since, self.paused_total = None, 0.0
        self.meta.update(status="running", stage="preparing", error="", error_code="", source_speed=-1)
        self.persist()
        _service().update(self.plan, status="running", phase="preparing", stream_status="running")
        self.thread = threading.Thread(target=copy_context().run, args=(self.run,), daemon=True, name=f"delivery-resume-{self.meta['id']}")
        self.thread.start()


class CachedInput(video_stream.Input):
    def __init__(self, job, index, page, member, check, receive=None):
        self.cache_job, self.index = job, index
        def received(size):
            job.receive(size)
            if receive:
                receive(size)
        super().__init__(page, member, check, received)
        spec = job.meta["sources"][index]
        self.total = spec["total"]
        self.validator = tuple(spec["validator"]) if spec["validator"] else None
        self.member = dict(member)
        if self.validator:
            self.member["etag" if self.validator[0] == "ETag" else "last_modified"] = self.validator[1]
        self.cache_root = storage.contained(job.root / "blocks")
        self.cache_root.mkdir(exist_ok=True, mode=0o700)

    def open(self, start, end):
        with self.cache_job.lock:
            member = self.cache_job.plan["stream_inputs"][self.index]
            if (self.cache_job.plan.get("source_expires_at") or self.cache_job.plan.get("expires_at") or 0) <= time.time():
                raise ResumeError("source_expired", "下载源已过期，请刷新下载源后继续。")
            self.member.update(member)
            if self.validator:
                self.member["etag" if self.validator[0] == "ETag" else "last_modified"] = self.validator[1]
            self.url = member["url"]
        try:
            response = super().open(start, end)
            with self.cache_job.lock:
                spec = self.cache_job.meta["sources"][self.index]
                if not spec["validator"] and self.validator and self.validator[1]:
                    spec["validator"] = list(self.validator)
                current = self.cache_job.plan["stream_inputs"][self.index]
                current["validator"] = list(self.validator or ())
                for key in ("etag", "last_modified"):
                    if self.member.get(key):
                        current[key] = self.member[key]
            return response
        except Exception as error:
            self.cache_job.last_failure = error
            raise

    def _cached(self, start, end):
        with self.cache_job.lock:
            entries = sorted(((name, dict(block)) for name, block in self.cache_job.meta["blocks"].items()
                              if block["source"] == self.index and block["end"] >= start and block["start"] <= end), key=lambda item: item[1]["start"])
        position, result = start, bytearray()
        for name, block in entries:
            if block["start"] > position:
                break
            if block["end"] < position:
                continue
            target = storage.contained(self.cache_root / storage.filename(name))
            try:
                data = target.read_bytes()
                valid = len(data) == block["end"] - block["start"] + 1 and hashlib.sha256(data).hexdigest() == block["sha256"]
            except OSError:
                valid = False
            if not valid:
                with self.cache_job.lock:
                    self.cache_job.meta["blocks"].pop(name, None)
                    self.cache_job.coverage()
                target.unlink(missing_ok=True)
                return None
            right = min(end, block["end"])
            result.extend(data[position - block["start"]:right - block["start"] + 1])
            position = right + 1
            if position > end:
                return bytes(result)
        return None

    def _chunks(self, start, end):
        # Without a stable source identity a single contiguous response is the
        # only safe read. It may not be cached or reconstructed across retries.
        if not self.validator:
            yield from super()._chunks(start, end)
            return
        for left in range(start, end + 1, BLOCK):
            right = min(end, left + BLOCK - 1)
            self.checkpoint()
            name = f"{self.index}-{left}-{right}.bin"
            with self.cache_job.lock:
                block_lock = self.cache_job.block_locks.setdefault(name, threading.Lock())
            with block_lock:
                data = self._cached(left, right)
                if data is None:
                    for attempt in range(3):
                        try:
                            data = b"".join(super()._chunks(left, right))
                            break
                        except (requests.RequestException, PreparationError) as error:
                            self.cache_job.last_failure = error
                            if attempt == 2:
                                raise
                            self.cache_job.stop.wait(.1 * (attempt + 1))
                    self.checkpoint()
                    if shutil.disk_usage(self.cache_job.root).free < MIN_FREE + len(data):
                        raise ResumeError("disk_space", "磁盘空间不足，清理空间后可继续。")
                    temporary = storage.contained(self.cache_root / (name + ".tmp"))
                    with temporary.open("wb") as output:
                        output.write(data)
                        output.flush()
                        os.fsync(output.fileno())
                    temporary.replace(self.cache_root / name)
                    with self.cache_job.lock:
                        self.cache_job.meta["blocks"][name] = {"source": self.index, "start": left, "end": right, "sha256": hashlib.sha256(data).hexdigest()}
                        self.cache_job.coverage()
                        # A crash may discard the most recent manifest entries;
                        # their orphaned blocks are never treated as verified.
                        if time.monotonic() - self.cache_job.last_saved >= .5:
                            self.cache_job.persist()
                for offset in range(0, len(data), 65536):
                    self.checkpoint()
                    yield data[offset:offset + 65536]


def _job(plan):
    identity = (int(plan["uid"]), str(plan["id"]))
    with _guard:
        job = _jobs.get(identity)
        if job is None:
            path = _root(plan) / "manifest.json"
            try:
                if path.stat().st_size > 8 * 1024 * 1024:
                    raise ValueError()
                meta = json.loads(path.read_text("utf-8"))
                if meta.get("version") != 1 or not re.fullmatch(r"[a-f0-9]{32}", meta["generation"]):
                    raise ValueError()
                job = Job(plan, meta)
                job.verify(plan)
                if meta["expires_at"] <= time.time():
                    raise HTTPException(410, "恢复任务已过期，请重新下载。")
                if meta["status"] in {"running", "paused"}:
                    meta.update(status="retryable", stage="retryable", error="服务已重启，已保留源缓存，可继续重新生成视频。", error_code="worker_restarted", verified=False, source_speed=0)
                    job.persist(touch=False)
                if meta["status"] == "verified":
                    output = storage.contained(job.root / f"output.{meta['generation']}.mp4")
                    if not output.is_file() or output.stat().st_size != meta["output_bytes"]:
                        meta.update(status="retryable", stage="retryable", error="视频缓存缺失，已保留源缓存，可继续重新生成视频。", error_code="cache_missing", verified=False, source_speed=0)
                        job.persist(touch=False)
                _jobs[identity] = job
            except (OSError, ValueError, KeyError, TypeError):
                raise HTTPException(404, "恢复下载不存在。") from None
        job.verify(plan)
        if job.meta["expires_at"] <= time.time():
            raise HTTPException(410, "恢复任务已过期，请重新下载。")
        return job


def create(plan):
    specs = _specs(plan)
    with _guard:
        if (_root(plan) / "manifest.json").is_file():
            return _job(plan).snapshot()
        budget = sum(source["total"] for source in specs) * 2 + 8 * 1024 * 1024
        try:
            _space(plan, budget)
        except Exception:
            root = _root(plan)
            if root.is_dir() and not any(root.iterdir()):
                root.rmdir()
            raise
        meta = {"version": 1, "uid": int(plan["uid"]), "id": str(plan["id"]), "origin_sid": plan.get("origin_sid", plan.get("sid")),
                "device_id": plan.get("device_id"), "identity": _identity(plan), "access_revision": plan.get("access_revision"),
                "parse_record_id": plan.get("request", {}).get("parse_record_id"),
                "sources": specs, "budget_bytes": budget, "blocks": {}, "status": "ready", "stage": "ready",
                "generation": secrets.token_hex(16), "source_bytes": 0, "source_cached_bytes": 0,
                "source_total": sum(source["total"] for source in specs), "source_speed": -1, "output_bytes": 0,
                "committed_bytes": 0, "verified": False, "error": "", "error_code": ""}
        job = Job(plan, meta)
        job.persist()
        _jobs[(meta["uid"], meta["id"])] = job
        return job.snapshot()


def state(plan):
    return _job(plan).snapshot()


def needs_refresh(plan):
    job = _job(plan)
    with job.lock:
        if job.meta["status"] in {"verified", "completed", "cancelled"}:
            return False
        return (not job.plan.get("stream_inputs")
                or (job.plan.get("source_expires_at") or job.plan.get("expires_at") or 0) <= time.time()
                or job.meta.get("error_code") in {"source_expired", "source_changed"})


def _refresh(job, refreshed):
    job.verify(refreshed)
    if _identity(refreshed) != job.meta["identity"] or refreshed.get("access_revision") != job.meta.get("access_revision"):
        raise HTTPException(409, "视频或账号绑定已变化，请重新下载。")
    specs = _specs(refreshed)
    if len(specs) != len(job.meta["sources"]):
        raise HTTPException(409, "音视频轨道已变化，请重新下载。")
    for old, new in zip(job.meta["sources"], specs):
        if any(old[key] != new[key] for key in ("total", "video", "audio")) or (old["validator"] and old["validator"] != new["validator"]):
            raise HTTPException(409, "视频源版本已变化，不能复用旧分段，请重新下载。")
    job.plan = dict(refreshed)
    job.plan.setdefault("sid", job.meta.get("origin_sid"))
    job.meta["access_revision"] = refreshed.get("access_revision")


def control(plan, action, generation=None, committed_bytes=None, refreshed_plan=None):
    job = _job(plan)
    if action == "restart":
        with job.lock:
            if generation is not None and generation != job.meta["generation"]:
                raise HTTPException(409, "视频文件已重新生成，请从头保存新文件。")
            previous = job.thread
            if job.live():
                job.stop.set()
        if previous and previous.is_alive():
            previous.join(timeout=15)
            if previous.is_alive():
                raise HTTPException(409, "正在停止旧下载，请稍后重试。")
    with _guard, job.lock:
        if generation is not None and generation != job.meta["generation"]:
            raise HTTPException(409, "视频文件已重新生成，请从头保存新文件。")
        if committed_bytes is not None:
            if isinstance(committed_bytes, bool) or not isinstance(committed_bytes, int) or not 0 <= committed_bytes <= job.meta["output_bytes"]:
                raise HTTPException(422, "本机已提交字节数无效。")
            job.meta["committed_bytes"] = committed_bytes
        if action not in {"start", "pause", "resume", "cancel", "restart"}:
            raise HTTPException(422, "不支持的下载操作。")
        if action == "cancel":
            if job.meta["status"] in {"completed", "cancelled"}:
                return job.snapshot()
            job.stop.set()
            job.meta.update(status="cancelled", stage="cancelled", source_speed=0)
            job.persist()
            if not job.live():
                job.clear_media()
            _service().update(job.plan, status="cancelled", phase="cancelled")
            return job.snapshot()
        if job.meta["status"] in {"completed", "cancelled"} and action != "restart":
            raise HTTPException(409, "此任务已结束，请创建新的下载。")
        if refreshed_plan is not None:
            _refresh(job, refreshed_plan)
        elif not job.plan.get("stream_inputs") and plan.get("stream_inputs"):
            _refresh(job, plan)
        if action == "pause":
            if job.meta["status"] == "running" and job.live():
                job.paused_since = time.monotonic()
                job.meta.update(status="paused", stage="paused", source_speed=0)
                job.persist()
        elif action == "restart":
            job.clear_media()
            job.meta["blocks"] = {}
            job.start(replace=True)
        elif job.live():
            if job.paused_since is not None:
                job.paused_total += time.monotonic() - job.paused_since
                job.paused_since = None
            job.speed_time, job.speed_bytes = time.monotonic(), job.network_bytes
            job.meta.update(status="running", stage="transferring", source_speed=-1)
            job.persist()
        elif job.meta["status"] not in {"verified", "completed"}:
            job.start(replace=job.meta["status"] != "ready")
        return job.snapshot()


def chunk(plan, generation, offset, limit=MAX_CHUNK):
    job = _job(plan)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise HTTPException(416, "读取偏移无效。")
    limit = max(1, min(MAX_CHUNK, int(limit)))
    with job.lock:
        if generation != job.meta["generation"]:
            raise HTTPException(409, "视频文件已重新生成，请从头保存新文件。")
        if job.meta["status"] == "cancelled":
            raise HTTPException(410, "下载已取消。")
        if job.meta.get("error_code") in {"worker_restarted", "cache_missing"}:
            raise HTTPException(409, "视频需要重新生成，请先继续下载。")
        available = job.meta["output_bytes"]
        if offset > available:
            raise HTTPException(416, "读取偏移超过已生成内容。")
        if offset == available:
            return None
        output = storage.contained(job.root / f"output.{generation}.mp4")
        try:
            with output.open("rb") as source:
                source.seek(offset)
                data = source.read(min(limit, available - offset))
        except OSError:
            raise HTTPException(410, "视频缓存已清理，请重新下载。") from None
        if not data:
            raise HTTPException(409, "视频缓存尚未就绪，请重试。")
        complete = job.meta["status"] in {"verified", "completed"}
        headers = {"Content-Range": f"bytes {offset}-{offset + len(data) - 1}/{available if complete else '*'}",
                   "X-Generation": generation, "X-Chunk-SHA256": hashlib.sha256(data).hexdigest(),
                   "X-Output-Bytes": str(available), "X-Output-Complete": "1" if complete else "0",
                   "Cache-Control": "private, no-store", "Content-Type": "video/mp4"}
        return data, headers


def finish(plan, generation, bytes):
    job = _job(plan)
    with job.lock:
        if generation != job.meta["generation"] or job.meta["status"] not in {"verified", "completed"} or not job.meta.get("verified"):
            raise HTTPException(409, "视频尚未完成完整性校验，不能确认保存。")
        if isinstance(bytes, bool) or not isinstance(bytes, int) or bytes != job.meta["output_bytes"] or bytes <= 0:
            raise HTTPException(409, "本机写入量与视频大小不符。")
        job.meta.update(status="completed", stage="completed", committed_bytes=bytes, source_speed=0)
        job.persist()
        _service().update(job.plan, status="completed", phase="delivered", stream_status="verified", completion_source="filesystem", transferred_bytes=bytes)
        job.clear_media()
        return {"status": "completed"}


def maintenance():
    users = paths.DOWNLOAD_DIR / "users"
    if not users.is_dir():
        return
    for directory in users.glob("*/tmp/resumable/*"):
        if not directory.is_dir() or directory.is_symlink() or not directory.parents[2].name.isdigit():
            continue
        try:
            storage.contained(directory)
            meta = json.loads((directory / "manifest.json").read_text("utf-8"))
            if meta["expires_at"] > time.time():
                continue
            identity = (int(directory.parents[2].name), directory.name)
            with _guard:
                job = _jobs.get(identity)
                if job and job.live():
                    job.stop.set()
                    continue
                shutil.rmtree(directory)
                _jobs.pop(identity, None)
            _service().accounts.redis_client().delete(_service().key("resume", *identity))
        except (OSError, ValueError, KeyError, TypeError):
            continue


def cancel_user(uid, key=None):
    """Account/session revocation stops workers even after start URLs expire."""
    uid = int(uid)
    with _guard:
        root = storage.directory("temp", uid=uid, create=False) / "resumable"
        if root.is_dir():
            for directory in root.iterdir():
                if directory.is_symlink() or not directory.is_dir() or (uid, directory.name) in _jobs:
                    continue
                try:
                    storage.contained(directory)
                    meta = json.loads((directory / "manifest.json").read_text("utf-8"))
                    if meta.get("uid") == uid and meta.get("id") == directory.name:
                        plan = {"uid": uid, "id": directory.name, "origin_sid": meta.get("origin_sid"), "device_id": meta.get("device_id")}
                        _jobs[(uid, directory.name)] = Job(plan, meta)
                except (OSError, ValueError, KeyError, TypeError):
                    continue
        jobs = [job for (owner, _), job in _jobs.items() if owner == uid and
                (key is None or key in {job.meta["id"], job.meta.get("origin_sid"), job.meta.get("parse_record_id"),
                                       job.plan.get("request", {}).get("parse_record_id"), job.plan.get("task_id")})]
    for job in jobs:
        with job.lock:
            job.stop.set()
            job.meta.update(status="cancelled", stage="cancelled", source_speed=0)
            job.persist()
            if not job.live():
                job.clear_media()
