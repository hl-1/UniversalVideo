import hashlib
import json
import threading
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from backend.modules.delivery import resumable_video as resume, service, video_stream
from backend.tests.infrastructure import test_video_stream as fixtures


class ResumableVideoTests(unittest.TestCase):
    setUpClass = classmethod(fixtures.VideoStreamTests.setUpClass.__func__)
    inputs = fixtures.VideoStreamTests.inputs
    network = fixtures.VideoStreamTests.network
    plan = fixtures.VideoStreamTests.plan

    def setUp(self):
        fixtures.VideoStreamTests.setUp(self)
        resume._jobs.clear()
        self.addCleanup(resume._jobs.clear)

    def make(self):
        return self.plan(mode="stream", resumable=True, stream_inputs=self.inputs(), expected_duration=8,
                         request={"format_id": "fixture+hq", "media_type": "video"})

    def wait(self, job):
        job.thread.join(20)
        self.assertFalse(job.thread.is_alive())

    def test_background_mux_ranges_and_completion_survive_browser_disconnect(self):
        self.network()
        plan = self.make()
        created = resume.create(plan)
        self.assertEqual(created["status"], "ready")
        self.assertIsNone(resume._job(plan).thread)
        resume.control(plan, "start", generation=created["generation"])
        job = resume._job(plan)
        self.wait(job)
        status = resume.state(plan)
        self.assertEqual(status["status"], "verified", status)
        pieces, offset = [], 0
        while offset < status["output_bytes"]:
            data, headers = resume.chunk(plan, status["generation"], offset, 65536)
            self.assertEqual(headers["X-Chunk-SHA256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(headers["Content-Range"], f"bytes {offset}-{offset+len(data)-1}/{status['output_bytes']}")
            pieces.append(data)
            offset += len(data)
        self.assertIsNone(resume.chunk(plan, status["generation"], offset))
        self.assertEqual(offset, status["output_bytes"])
        manifest = (job.root / "manifest.json").read_text()
        self.assertNotIn("https://", manifest)
        self.assertNotIn("headers", manifest)
        with self.assertRaises(HTTPException):
            resume.finish(plan, status["generation"], offset-1)
        self.assertEqual(resume.finish(plan, status["generation"], offset), {"status": "completed"})
        self.assertEqual(resume.finish(plan, status["generation"], offset), {"status": "completed"})
        self.assertFalse(list(job.root.glob("output.*")))
        self.assertEqual(resume.state(plan)["status"], "completed")

    def test_pause_keeps_generation_and_continue_resumes_same_worker(self):
        gate, blocked, _ = self.network(gated=True)
        plan = self.make()
        created = resume.create(plan)
        resume.control(plan, "start")
        job = resume._job(plan)
        deadline = time.monotonic() + 5
        while not blocked.is_set() and job.live() and time.monotonic() < deadline:
            gate.wait(.01)
        self.assertTrue(blocked.is_set())
        paused = resume.control(plan, "pause", generation=created["generation"])
        self.assertEqual(paused["status"], "paused")
        thread = job.thread
        gate.set()
        resume.control(plan, "resume", generation=created["generation"])
        self.assertIs(thread, job.thread)
        self.wait(job)
        self.assertEqual(resume.state(plan)["status"], "verified")
        self.assertEqual(resume.state(plan)["generation"], created["generation"])

    def test_cached_block_hash_and_fixed_version_gate_reuse(self):
        self.network()
        plan = self.make()
        plan["stream_inputs"][0]["etag"] = '"fixture-v1"'
        resume.create(plan)
        job = resume._job(plan)
        member = plan["stream_inputs"][0]
        source = resume.CachedInput(job, 0, plan["page"], member, lambda: None)
        self.addCleanup(source.close)
        first = b"".join(source._chunks(0, 63))
        with patch.object(video_stream.video_network, "get") as get:
            self.assertEqual(b"".join(source._chunks(0, 63)), first)
            get.assert_not_called()
        (job.root / "blocks" / "0-0-63.bin").write_bytes(b"corrupt")
        self.assertEqual(b"".join(source._chunks(0, 63)), first)
        fresh = plan | {"stream_inputs": [dict(m) for m in plan["stream_inputs"]]}
        fresh["stream_inputs"][0]["etag"] = '"changed"'
        with self.assertRaises(HTTPException):
            resume.control(plan, "resume", refreshed_plan=fresh)

    def test_missing_validator_is_learned_and_expired_sources_need_refresh(self):
        self.network()
        plan = self.make()
        resume.create(plan)
        job = resume._job(plan)
        source = resume.CachedInput(job, 0, plan["page"], plan["stream_inputs"][0], lambda: None)
        self.addCleanup(source.close)
        self.assertIsNone(source.validator)
        self.assertTrue(b"".join(source._chunks(0, 15)))
        self.assertEqual(job.meta["sources"][0]["validator"], ["ETag", '"fixture-v1"'])
        self.assertFalse(resume.needs_refresh(plan))
        job.plan["expires_at"] = time.time() - 1
        self.assertTrue(resume.needs_refresh(plan))
        job.plan["source_expires_at"] = time.time() + 3600
        self.assertFalse(resume.needs_refresh(plan), "start URL expiry must not interrupt a valid CDN source")
        self.assertTrue(b"".join(source._chunks(64, 79)))

    def test_process_restore_marks_retryable_and_never_reuses_output_generation(self):
        plan = self.make()
        created = resume.create(plan)
        job = resume._job(plan)
        job.meta.update(status="paused", output_bytes=10)
        (job.root / f"output.{created['generation']}.mp4").write_bytes(b"old-output")
        job.persist()
        resume._jobs.clear()
        old = {key: value for key, value in plan.items() if key != "stream_inputs"}
        self.assertEqual(resume.state(old)["status"], "retryable")
        self.assertTrue(resume.needs_refresh(old))
        self.network()
        resume.control(old, "resume", refreshed_plan=plan)
        restored = resume._job(old)
        self.wait(restored)
        self.assertNotEqual(restored.meta["generation"], created["generation"])
        self.assertEqual(restored.meta["status"], "verified", restored.snapshot())
        with self.assertRaises(HTTPException):
            resume.chunk(old, created["generation"], 0)

    def test_preflight_quota_and_cross_device_rejected_before_media_requests(self):
        plan = self.make()
        with patch.object(resume, "_quota", return_value=1), patch.object(video_stream.video_network, "get") as get:
            with self.assertRaises(HTTPException) as error:
                resume.create(plan)
            self.assertEqual(error.exception.status_code, 507)
            get.assert_not_called()
        resume.create(plan)
        with self.assertRaises(HTTPException):
            resume.state(plan | {"device_id": "other-device"})
        before = resume.state(plan)["generation"]
        cancelled = resume.control(plan, "cancel", generation=before)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(service.state(plan)["status"], "cancelled")

    def test_failed_source_reuses_valid_blocks_but_creates_new_output_generation(self):
        self.network()
        plan = self.make()
        created = resume.create(plan)
        original = resume.CachedInput._chunks
        fail = {"enabled": True}
        threshold = len(self.media[self.inputs()[0]["url"]]) // 2
        def chunks(source, start, end):
            if fail["enabled"] and source.index == 0 and start > threshold:
                raise resume.ResumeError("network", "fixture stopped")
            yield from original(source, start, end)
        with patch.object(resume, "BLOCK", 65536), patch.object(resume.CachedInput, "_chunks", chunks), \
                patch.object(video_stream, "RANGE_THRESHOLD", 65536), patch.object(video_stream, "RANGE_BLOCK", 65536):
            resume.control(plan, "start")
            job = resume._job(plan)
            self.wait(job)
            failed = resume.state(plan)
            self.assertEqual(failed["status"], "retryable", failed)
            self.assertTrue(job.meta["blocks"])
            self.assertEqual(service.state(plan)["status"], "running")
            cached = set(job.meta["blocks"])
            fail["enabled"] = False
            resume.control(plan, "resume")
            self.wait(job)
        self.assertEqual(job.meta["status"], "verified", job.snapshot())
        self.assertNotEqual(job.meta["generation"], created["generation"])
        self.assertTrue(cached.issubset(job.meta["blocks"]))

    def test_cancel_stops_paused_worker_and_cleans_cached_media(self):
        gate, blocked, _ = self.network(gated=True)
        plan = self.make()
        resume.create(plan)
        resume.control(plan, "start")
        job = resume._job(plan)
        self.assertTrue(blocked.wait(5))
        resume.control(plan, "pause")
        resume.control(plan, "cancel")
        gate.set()
        self.wait(job)
        self.assertEqual(job.meta["status"], "cancelled")
        self.assertFalse(list(job.root.glob("output.*")))
        self.assertFalse((job.root / "blocks").exists())

    def test_revocation_removes_restored_caches_after_short_plan_expires(self):
        plan = self.make()
        plan["request"]["parse_record_id"] = "parse-fixture"
        resume.create(plan)
        job = resume._job(plan)
        output = job.root / f"output.{job.meta['generation']}.mp4"
        output.write_bytes(b"partial")
        resume._jobs.clear()
        self.client.delete(service.key("plan", plan["uid"], plan["id"]))
        resume.cancel_user(plan["uid"], "parse-fixture")
        self.assertFalse(output.exists())
        manifest = json.loads((job.root / "manifest.json").read_text())
        self.assertEqual(manifest["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
