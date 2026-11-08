import json
import re
import subprocess
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from fastapi import HTTPException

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

    def network(self, *, truncate=False, gated=False):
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
                    if gated and url.endswith("v.mp4") and len(content) > len(data) // 2 and offset > len(data) * .75:
                        blocked.set()
                        while not released.wait(.01):
                            if closed.is_set():
                                return
                    yield content[offset:offset + 8192]
                if gated and url.endswith("v.mp4") and len(content) > len(data) // 2:
                    finished.set()
            return SimpleNamespace(status_code=206, headers={"Content-Range": f"bytes {start}-{end}/{len(data)}"}, iter_content=chunks, close=closed.set)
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
