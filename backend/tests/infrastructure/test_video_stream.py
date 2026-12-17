import json
import re
import subprocess
import threading
import time
import unittest
from contextlib import ExitStack
from contextvars import ContextVar, copy_context
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
import requests

from backend.core import paths
from backend.modules.delivery import api, service, video_stream
from backend.tests.infrastructure import test_delivery as fixtures


class VideoStreamTests(unittest.TestCase):
    setUp = fixtures.DeliveryTests.setUp
    plan = fixtures.DeliveryTests.plan

    @classmethod
    def setUpClass(cls):
        import tempfile
        cls.files = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.files.cleanup)
        root = Path(cls.files.name)
        ffmpeg = str(paths.FFMPEG_DIR / "ffmpeg")
        subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24", "-t", "8", "-c:v", "libx264", "-threads", "1", "-g", "24", "-b:v", "1500k", str(root / "v.mp4")], check=True)
        subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "8", "-c:a", "aac", str(root / "a.m4a")], check=True)
        cls.media = {"https://cdn.example.com/v.mp4": (root / "v.mp4").read_bytes(), "https://cdn.example.com/a.m4a": (root / "a.m4a").read_bytes()}

    def inputs(self):
        return [{"url": url, "headers": {}, "video": url.endswith("v.mp4"), "audio": url.endswith("a.m4a"), "total": len(data)} for url, data in self.media.items()]

    def network(self, *, truncate=False, gated=False, parallel_gate=False, slow=False):
        released, blocked, finished = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(released.set)
        def get(url, *, headers, **kwargs):
            data = self.media[url]
            start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", headers["Range"]).groups())
            end = min(end, len(data) - 1)
            closed = threading.Event()
            def chunks(size):
                content = data[start:end + 1]
                if truncate and start == 0 and end == len(data) - 1:
                    content = content[:-200]
                for offset in range(0, len(content), 8192):
                    if closed.is_set():
                        return
                    if slow and url.endswith("v.mp4") and len(content) >= 128 * 1024:
                        time.sleep(.025)
                    if url.endswith("v.mp4") and ((gated and len(content) > len(data) // 2 and offset > len(data) * .75)
                            or (parallel_gate and start > len(data) * .75 and len(content) >= 65536)):
                        blocked.set()
                        while not released.wait(.01):
                            if closed.is_set():
                                return
                    yield content[offset:offset + 8192]
                if gated and url.endswith("v.mp4") and len(content) > len(data) // 2:
                    finished.set()
            return SimpleNamespace(status_code=206, headers={"Content-Range": f"bytes {start}-{end}/{len(data)}", "ETag": '"fixture-v1"'}, iter_content=chunks, close=closed.set)
        self.stack.enter_context(patch.object(video_stream.video_network, "get", side_effect=get))
        return released, blocked, finished

    def test_stream_yields_before_source_finishes_and_produces_lossless_two_track_mp4(self):
        released, blocked, finished = self.network(gated=True)
        plan = self.plan(mode="stream", stream_inputs=self.inputs(), expected_duration=8)
        stream = video_stream.stream(plan)
        first = next(stream)
        self.assertFalse(finished.is_set(), "must not wait for the whole source before writing")
        self.assertNotEqual(service.state(plan).get("stream_status"), "verified")
        released.set()
        output = self.root / "result.mp4"
        output.write_bytes(first + b"".join(stream))
        probe = subprocess.run([str(paths.FFMPEG_DIR / "ffprobe"), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(output)], capture_output=True, check=True)
        info = json.loads(probe.stdout)
        self.assertEqual([(s["codec_type"], s["codec_name"]) for s in info["streams"]], [("video", "h264"), ("audio", "aac")])
        self.assertAlmostEqual(float(info["format"]["duration"]), 8, delta=.1)
        state = service.state(plan)
        self.assertEqual(state["stream_status"], "verified")
        self.assertEqual(int(state["source_bytes"]), sum(len(data) for data in self.media.values()))
        self.assertEqual(int(state["transferred_bytes"]), output.stat().st_size)
        self.assertEqual(list(self.root.rglob("*.pipe")), [])
        self.assertEqual(list(self.root.rglob("mux-*")), [])

    def test_preflight_accepts_tail_indexed_mp4_without_downloading_whole_media(self):
        self.network()
        info = {"duration": 8, "requested_formats": [dict(url=m["url"], ext="mp4" if m["video"] else "m4a", protocol="https", vcodec="h264" if m["video"] else "none", acodec="aac" if m["audio"] else "none") for m in self.inputs()]}
        ydl = SimpleNamespace(params={}, cookiejar=SimpleNamespace(get_cookie_header=lambda url: None), check=Mock(), bilibili_access=None)
        prepared = video_stream.prepare("https://example.com/a", info, ydl)
        self.assertEqual(prepared["mode"], "stream")
        self.assertEqual([m["total"] for m in prepared["stream_inputs"]], [len(data) for data in self.media.values()])
        info["requested_formats"][0]["ext"] = "webm"
        self.assertIsNone(video_stream.prepare("https://example.com/a", info, ydl))

    def test_parallel_ranges_still_mux_complete_two_track_media(self):
        released, _, _ = self.network(parallel_gate=True)
        original = video_stream.Input.chunks
        budgets = []
        def chunks(source, start, end):
            if source.connections > 1:
                budgets.append(source.connections)
            yield from original(source, start, end)
        plan = self.plan(mode="stream", stream_inputs=self.inputs(), expected_duration=8)
        with patch.object(video_stream, "RANGE_THRESHOLD", 128 * 1024), \
             patch.object(video_stream, "RANGE_BLOCK", 64 * 1024), \
             patch.object(video_stream.Input, "chunks", chunks):
            stream = video_stream.stream(plan)
            first = next(stream)
            self.assertNotEqual(service.state(plan).get("stream_status"), "verified")
            released.set()
            output = self.root / "parallel.mp4"
            output.write_bytes(first + b"".join(stream))
        probe = subprocess.run([str(paths.FFMPEG_DIR / "ffprobe"), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(output)], capture_output=True, check=True)
        info = json.loads(probe.stdout)
        self.assertEqual({s["codec_type"] for s in info["streams"]}, {"video", "audio"})
        self.assertAlmostEqual(float(info["format"]["duration"]), 8, delta=.1)
        self.assertEqual(service.state(plan)["stream_status"], "verified")
        self.assertEqual(max(budgets), 3)
        self.assertEqual(list(self.root.rglob("*.pipe")), [])

    def test_receiving_partial_blocks_keeps_slow_stream_alive_without_output(self):
        self.network(slow=True)
        plan = self.plan(mode="stream", stream_inputs=self.inputs(), expected_duration=8)
        # A 256 KiB block takes 0.8 real seconds to fill. The accelerated
        # monotonic clock makes the watchdog see >60 seconds before FFmpeg
        # can output a full read, while source chunks continue arriving.
        clock = SimpleNamespace(monotonic=lambda: time.monotonic() * 200)
        with patch.object(video_stream, "RANGE_THRESHOLD", 128 * 1024), \
             patch.object(video_stream, "RANGE_BLOCK", 256 * 1024), \
             patch.object(video_stream, "time", clock):
            output = b"".join(video_stream.stream(plan))
        self.assertTrue(output)
        self.assertEqual(service.state(plan)["stream_status"], "verified")

    def test_truncated_input_never_becomes_verified(self):
        self.network(truncate=True)
        # Fast-start input exercises an interrupted full response, independently
        # from the tail-index relocation covered above.
        members = self.inputs()
        with patch.object(video_stream.Input, "feed", autospec=True) as feed:
            original = video_stream.Input.chunks
            feed.side_effect = lambda source, limit=None: original(source, 0, source.total - 1)
            plan = self.plan(mode="stream", stream_inputs=members, expected_duration=8)
            with self.assertRaises(Exception):
                list(video_stream.stream(plan))
        self.assertEqual(service.state(plan)["stream_status"], "failed")

    def test_cancel_stops_pipes_and_cannot_complete(self):
        released, _, _ = self.network(gated=True)
        plan = self.plan(mode="stream", stream_inputs=self.inputs(), expected_duration=8)
        stream = video_stream.stream(plan)
        next(stream)
        stream.close()
        self.assertEqual(service.state(plan)["status"], "cancelled")
        self.assertEqual(list(self.root.rglob("*.pipe")), [])
        with self.assertRaises(HTTPException):
            api.complete(plan["id"], api.CompletionRequest(status="completed", completion_source="filesystem", transferred_bytes=1))

    def test_complete_requires_verified_matching_bytes_even_after_start_plan_expires(self):
        plan = self.plan(mode="stream")
        self.client.delete(service.key("plan", 1, plan["id"]))
        self.assertEqual(api.download_state(plan["id"])["status"], "ready")
        completion = api.CompletionRequest(status="completed", completion_source="filesystem", transferred_bytes=100)
        with self.assertRaises(HTTPException):
            api.complete(plan["id"], completion)
        service.update(plan, stream_status="verified", transferred_bytes=99)
        with self.assertRaises(HTTPException):
            api.complete(plan["id"], completion)
        service.update(plan, stream_status="verified", transferred_bytes=100)
        self.assertEqual(api.complete(plan["id"], completion), {"status": "completed"})

    def test_rebound_account_is_rejected_before_media_transfer(self):
        plan = self.plan(mode="stream", access_revision="old")
        with patch.object(video_stream.bilibili_access, "capture", return_value=SimpleNamespace(revision="new")), patch.object(video_stream.video_network, "get") as get:
            with self.assertRaises(HTTPException):
                next(video_stream.stream(plan))
            get.assert_not_called()
        self.assertEqual(service.state(plan)["status"], "failed")

    def test_stream_mode_requires_new_client_capability_and_keeps_sources_private(self):
        members = self.inputs()
        info = {"title": "video", "requested_formats": members}
        ydl = MagicMock()
        ydl.__enter__.return_value.extract_info.return_value = info
        with patch.object(service.network, "public_url"), patch.object(service.platform_access, "require"), patch('backend.modules.video.history.validate_relation'), patch.object(service.parsing, "_ydl_base_options", return_value={}), patch.object(service, "YoutubeDL", return_value=ydl), patch.object(video_stream, "prepare", return_value={"mode": "stream", "stream_inputs": members}), patch('backend.modules.video.api.download_endpoint', return_value=SimpleNamespace(task_id="legacy")) as legacy:
            old = service.resolve(api.PlanRequest(url="https://example.com/video"))
            self.assertEqual(old["mode"], "task")
            legacy.assert_called_once()
            new = service.resolve(api.PlanRequest(url="https://example.com/video", stream_video=True))
            self.assertEqual(new["mode"], "stream")
            public = service.public(new)
            self.assertIn("state_url", public)
            self.assertNotIn("cdn.example.com", json.dumps(public))
            self.assertNotIn("stream_inputs", public)

    def test_head_and_range_do_not_start_or_duplicate_a_stream(self):
        from starlette.requests import Request
        plan = self.plan(mode="stream", stream_inputs=self.inputs())
        with patch.object(video_stream, "stream") as stream:
            response = api.content(plan["id"], Request({"type": "http", "method": "HEAD", "headers": []}))
            self.assertEqual(response.media_type, "video/mp4")
            self.assertEqual(response.headers["accept-ranges"], "none")
            stream.assert_not_called()
            with self.assertRaises(HTTPException) as error:
                api.content(plan["id"], Request({"type": "http", "method": "GET", "headers": [(b"range", b"bytes=0-")]}))
            self.assertEqual(error.exception.status_code, 416)
        service.update(plan, status="running")
        with self.assertRaises(HTTPException):
            next(video_stream.stream(plan))
        self.assertEqual(service.state(plan)["status"], "running")

    def test_range_rejects_same_length_media_when_source_version_changes(self):
        member = self.inputs()[0] | {"etag": '"version-one"'}
        response = SimpleNamespace(status_code=206, headers={"Content-Range": f"bytes 0-15/{member['total']}", "ETag": '"version-two"'}, close=Mock())
        with patch.object(video_stream.video_network, "get", return_value=response) as get:
            source = video_stream.Input("https://example.com/a", member, lambda: None)
            with self.assertRaises(video_stream.preview_streams.Unavailable):
                source.open(0, 15)
        self.assertEqual(get.call_args.kwargs["headers"]["If-Range"], '"version-one"')
        response.close.assert_called_once()

    def test_real_http_stream_preserves_context_through_eof_and_completion(self):
        plan = self.plan(mode="stream")
        app = FastAPI()
        app.include_router(api.router)
        def produce(_plan, _access, _service):
            yield b"first"
            yield b"second"
            service.update(plan, status="running", stream_status="verified", transferred_bytes=11)
        with patch.object(service, "load", return_value=plan), patch.object(video_stream, "_stream", side_effect=produce):
            with TestClient(app) as client:
                response = client.get(f"/api/downloads/{plan['id']}/content")
                self.assertEqual(response.content, b"firstsecond")
                self.assertEqual(service.state(plan)["stream_status"], "verified")
                complete = client.post(f"/api/downloads/{plan['id']}/complete", json={"status": "completed", "completion_source": "filesystem", "transferred_bytes": 11})
                self.assertEqual(complete.status_code, 200)
                self.assertEqual(complete.json()["status"], "completed")

    def test_stream_close_uses_original_context_after_worker_context_changes(self):
        plan = self.plan(mode="stream")
        closed = []
        def produce(_plan, _access, _service):
            try:
                yield b"first"
                yield b"second"
            finally:
                closed.append(True)
        with patch.object(video_stream, "_stream", side_effect=produce):
            iterator = video_stream.stream(plan)
            self.assertEqual(copy_context().run(next, iterator), b"first")
            copy_context().run(iterator.close)
        self.assertEqual(closed, [True])
        self.assertNotEqual(service.state(plan).get("status"), "failed")

    def test_real_http_stream_preserves_original_producer_failure(self):
        plan = self.plan(mode="stream")
        app = FastAPI()
        app.include_router(api.router)
        def produce(_plan, _access, _service):
            yield b"first"
            raise RuntimeError("fixture source failed")
        with patch.object(service, "load", return_value=plan), patch.object(video_stream, "_stream", side_effect=produce):
            with TestClient(app) as client:
                with self.assertRaisesRegex(RuntimeError, "fixture source failed"):
                    client.get(f"/api/downloads/{plan['id']}/content")
        self.assertEqual(service.state(plan)["status"], "failed")


class RangeInputTests(unittest.TestCase):
    """Generated bytes only: exercise concurrent reads without Redis or a CDN."""

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.block = 65536
        self.data = b"".join(bytes([index]) * self.block for index in range(12))
        self.stack.enter_context(patch.object(video_stream, "RANGE_BLOCK", self.block))
        self.stack.enter_context(patch.object(video_stream, "RANGE_THRESHOLD", self.block))
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.lock = threading.Lock()
        self.requests, self.closed, self.finished = [], [], []
        self.active = self.peak = 0
        self.fail_start = None
        self.gate_first = self.gate_all = False
        self.gated = threading.Event()
        self.mode = "normal"
        self.identity = {"ETag": '"fixture-v1"'}
        self.context = ContextVar("range-test-owner", default=None)
        self.contexts = []
        self.stack.enter_context(patch.object(video_stream.video_network, "get", side_effect=self.get))
        self.source = video_stream.Input("https://example.com/a", {"url": "https://cdn.example.com/v.mp4", "headers": {}}, lambda: None)
        self.addCleanup(self.source.close)
        probe = self.source.open(0, 15)
        self.source.release(probe)
        self.requests.clear()
        self.closed.clear()
        self.contexts.clear()
        self.peak = 0
        self.source.connections = 3

    def get(self, url, *, headers, **kwargs):
        start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", headers["Range"]).groups())
        end = min(end, len(self.data) - 1)
        with self.lock:
            attempt = sum(request[0] == start for request in self.requests)
            self.requests.append((start, end, headers))
            self.contexts.append(self.context.get())
            self.active += 1
            self.peak = max(self.peak, self.active)
        closed = threading.Event()
        def chunks(size):
            if self.gate_all or (self.gate_first and start == 0):
                self.gated.set()
                while not self.release.wait(.005):
                    if closed.is_set():
                        return
            content = self.data[start:end + 1]
            if self.fail_start == start and attempt == 0:
                yield content[:len(content) // 2]
                raise requests.ConnectionError("fixture interrupted")
            if self.mode == "short":
                content = content[:-1]
            if self.mode == "long":
                content += b"extra"
            for offset in range(0, len(content), 8192):
                if closed.is_set():
                    return
                yield content[offset:offset + 8192]
            with self.lock:
                self.finished.append(start)
        def close():
            with self.lock:
                if not closed.is_set():
                    closed.set()
                    self.closed.append((start, end))
                    self.active -= 1
        extent = f"bytes {start}-{end}/{len(self.data)}"
        if self.mode == "range":
            extent = f"bytes {start+1}-{end}/{len(self.data)}"
        identity = self.identity if self.mode != "changed" else {"ETag": '"fixture-v2"'}
        return SimpleNamespace(status_code=200 if self.mode == "ignored" else 206,
            headers={"Content-Range": extent, **identity}, iter_content=chunks, close=close)

    def wait_for(self, predicate):
        deadline = time.monotonic() + 3
        while not predicate() and time.monotonic() < deadline:
            self.release.wait(.005)
        self.assertTrue(predicate())

    def consume(self, iterator):
        self.result, self.errors = [], []
        def run():
            try:
                self.result.extend(iterator)
            except Exception as exc:
                self.errors.append(exc)
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        def cleanup():
            self.release.set()
            self.source.close()
            worker.join(3)
        self.addCleanup(cleanup)
        return worker

    def test_out_of_order_blocks_remain_ordered_bounded_and_keep_request_context(self):
        self.gate_first = True
        marker = self.context.set("owner-and-route")
        iterator = self.source.chunks(0, len(self.data) - 1)
        output, errors = [], []
        def first():
            try:
                output.append(next(iterator))
            except Exception as exc:
                errors.append(exc)
        worker = threading.Thread(target=copy_context().run, args=(first,), daemon=True)
        worker.start()
        self.addCleanup(lambda: worker.join(3))
        try:
            self.wait_for(lambda: len(self.finished) == 2)
            self.assertEqual(len(self.requests), 3, "a blocked first block must bound lookahead")
            self.assertEqual(output, [])
            self.assertGreaterEqual(self.peak, 2)
            self.assertLessEqual(self.peak, 3)
            self.release.set()
            worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            # Pausing the consumer must not submit blocks outside its window.
            self.assertEqual(len(self.requests), 3)
            self.assertEqual(output[0] + b"".join(iterator), self.data)
            self.assertEqual(set(self.contexts), {"owner-and-route"})
            self.assertTrue(all(request[2].get("If-Range") == '"fixture-v1"' for request in self.requests))
            self.assertEqual(self.active, 0)
        finally:
            self.release.set()
            iterator.close()
            self.context.reset(marker)

    def test_retry_discards_partial_block_without_duplicate_output(self):
        self.fail_start = self.block
        output = b"".join(self.source.chunks(0, len(self.data) - 1))
        self.assertEqual(output, self.data)
        self.assertEqual(sum(start == self.block for start, _, _ in self.requests), 2)
        self.assertEqual(self.active, 0)

    def test_cancel_closes_every_inflight_response_and_stops_workers(self):
        self.gate_all = True
        worker = self.consume(self.source.chunks(0, len(self.data) - 1))
        self.wait_for(lambda: self.active == 3)
        self.source.close()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertTrue(self.errors)
        self.assertEqual(self.active, 0)
        self.assertEqual(len(self.closed), len(self.requests))

    def test_late_response_after_cancel_is_closed_without_consumption(self):
        self.source.close()
        # Exercise a request which returns after cancellation, past checkpoint.
        response = self.get(self.source.url, headers={"Range": "bytes=0-15"})
        with patch.object(self.source, "checkpoint"), patch.object(video_stream.video_network, "get", return_value=response):
            with self.assertRaises(RuntimeError):
                self.source.open(0, 15)
        self.assertEqual(self.active, 0)

    def test_missing_or_weak_identity_keeps_one_contiguous_connection(self):
        for identity in ({}, {"ETag": 'W/"weak"'}):
            with self.subTest(identity=identity):
                self.identity = identity
                source = video_stream.Input("https://example.com/a", {"url": self.source.url}, lambda: None)
                self.addCleanup(source.close)
                probe = source.open(0, 15)
                source.release(probe)
                source.connections = 4
                self.requests.clear()
                self.assertEqual(b"".join(source.chunks(0, len(self.data) - 1)), self.data)
                self.assertEqual(len(self.requests), 1)

    def test_small_source_uses_one_connection(self):
        with patch.object(video_stream, "RANGE_THRESHOLD", len(self.data)):
            self.assertEqual(b"".join(self.source.chunks(0, len(self.data) - 1)), self.data)
        self.assertEqual(len(self.requests), 1)

    def test_bad_range_version_and_lengths_fail_without_exposing_invalid_block(self):
        for mode in ("ignored", "range", "changed", "short", "long"):
            with self.subTest(mode=mode):
                self.mode = mode
                source = video_stream.Input("https://example.com/a", {"url": self.source.url, "total": len(self.data), "etag": '"fixture-v1"'}, lambda: None)
                source.total, source.validator, source.connections = len(self.data), ("ETag", '"fixture-v1"'), 3
                output = []
                try:
                    with self.assertRaises(Exception):
                        for chunk in source.chunks(0, len(self.data) - 1):
                            output.append(chunk)
                    self.assertEqual(output, [])
                    self.assertEqual(self.active, 0)
                finally:
                    source.close()


class ResumableApiTests(unittest.TestCase):
    setUp = fixtures.DeliveryTests.setUp
    plan = fixtures.DeliveryTests.plan

    def resumable(self):
        from backend.modules.delivery import resumable_video as resume
        self.stack.enter_context(patch.object(resume, "_jobs", {}))
        plan = self.plan(mode="stream", resumable=True, stream_inputs=[{
            "url": "https://cdn.example.com/fixture.mp4", "video": True, "audio": True,
            "total": 1024, "etag": '"fixture-v1"'}], request={"url": "https://example.com/a", "format_id": "fixture"})
        resume.create(plan)
        job = resume._job(plan)
        app = FastAPI()
        app.include_router(api.router)
        return plan, job, self.stack.enter_context(TestClient(app))

    def test_chunks_validate_generation_offset_and_checksum(self):
        import hashlib
        plan, job, http = self.resumable()
        data = b"generated fixture bytes"
        generation = job.meta["generation"]
        (job.root / f"output.{generation}.mp4").write_bytes(data)
        job.meta.update(status="verified", stage="verified", verified=True, output_bytes=len(data))
        job.persist()
        base = f"/api/downloads/{plan['id']}"
        response = http.get(base + "/chunk", params={"generation": generation, "offset": 3, "limit": 7})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, data[3:10])
        self.assertEqual(response.headers["X-Generation"], generation)
        self.assertEqual(response.headers["X-Chunk-SHA256"], hashlib.sha256(data[3:10]).hexdigest())
        self.assertEqual(http.get(base + "/chunk", params={"generation": generation, "offset": len(data)}).status_code, 204)
        self.assertEqual(http.get(base + "/chunk", params={"generation": generation, "offset": len(data) + 1}).status_code, 416)
        self.assertEqual(http.get(base + "/chunk", params={"generation": "different", "offset": 0}).status_code, 409)
        self.assertEqual(http.get(base + "/content").status_code, 409)

    def test_completion_is_generation_bound_verified_and_idempotent(self):
        plan, job, http = self.resumable()
        generation = job.meta["generation"]
        base = f"/api/downloads/{plan['id']}"
        completion = {"status": "completed", "completion_source": "filesystem", "transferred_bytes": 20, "generation": generation}
        self.assertEqual(http.post(base + "/complete", json=completion).status_code, 409)
        job.meta.update(status="verified", stage="verified", verified=True, output_bytes=20)
        job.persist()
        self.assertEqual(http.post(base + "/complete", json=completion | {"generation": "old"}).status_code, 409)
        self.assertEqual(http.post(base + "/complete", json=completion | {"transferred_bytes": 19}).status_code, 409)
        for _ in range(2):
            response = http.post(base + "/complete", json=completion)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], "completed")
        self.assertEqual(http.get(base + "/state").json()["status"], "completed")

    def test_expired_short_plan_keeps_device_owned_resume_state(self):
        plan, job, http = self.resumable()
        self.client.delete(service.key("plan", 1, plan["id"]))
        base = f"/api/downloads/{plan['id']}"
        self.assertEqual(http.get(base + "/state").status_code, 200)
        marker = service.accounts.principal.set(service.accounts.Principal(1, "test", "super_admin", device_id="22222222-2222-4222-8222-222222222222", client_kind="web"))
        try:
            self.assertEqual(http.get(base + "/state").status_code, 404)
            self.assertEqual(http.post(base + "/control", json={"action": "pause"}).status_code, 404)
        finally:
            service.accounts.principal.reset(marker)

    def test_resume_refreshes_source_without_registering_a_second_task(self):
        from backend.modules.delivery import resumable_video as resume
        plan, job, http = self.resumable()
        with patch.object(resume, "needs_refresh", return_value=True), \
             patch.object(service, "refresh_resume_plan", return_value=plan) as refresh, \
             patch.object(resume, "control", return_value={"status": "running", "generation": job.meta["generation"]}) as control:
            response = http.post(f"/api/downloads/{plan['id']}/control", json={"action": "resume"})
        self.assertEqual(response.status_code, 200)
        refresh.assert_called_once()
        self.assertEqual(control.call_args.kwargs["refreshed_plan"], plan)
        self.assertEqual(len(self.records), 1)

    def test_refreshed_source_validity_outlives_short_start_credential(self):
        import time
        plan = self.plan(mode="stream", resumable=True, request={"url": "https://example.com/a"})
        now = time.time()
        fresh = {"mode": "stream", "destination": "device", "filename": "a.mp4", "resumable": True,
                 "stream_inputs": [{"url": f"https://cdn.example.com/a.mp4?deadline={int(now + 3600)}"}]}
        with patch.object(service, "resolve", return_value=fresh) as resolve:
            refreshed = service.refresh_resume_plan(plan)
        self.assertFalse(resolve.call_args.kwargs["persist"])
        self.assertLessEqual(refreshed["expires_at"], time.time() + 600)
        self.assertGreater(refreshed["source_expires_at"], now + 3500)
        self.assertNotIn("source_expires_at", service.public(refreshed))
