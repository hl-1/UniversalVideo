import io
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import requests
from fastapi import HTTPException
from yt_dlp.utils import DownloadError

from backend.infrastructure.ytdlp import YoutubeDL, BilibiliBangumiApiIE, BilibiliVideoError
from backend.modules.accounts import service as accounts
from backend.modules.video import (bilibili_access as access, bilibili_session, cache, formats,
                                  parse_cache, parse_runtime, parsing, preview_cache, schemas)

URL = "https://www.bilibili.com/bangumi/play/ep733317"


def session(secret="fixture", created=1):
    return {"uid": 42, "bilibili_uid": "7", "created_at": created, "expires_at": time.time() + 3600,
            "last_verified_at": time.time(), "cookies": [
                {"name": "SESSDATA", "value": secret, "domain": ".bilibili.com", "path": "/", "expires": None}]}


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        marker = accounts.principal.set(accounts.Principal(42, "actor", "super_admin"))
        self.addCleanup(accounts.principal.reset, marker)
        self.value = session()
        self.stack.enter_context(patch.object(accounts, "signing_key", return_value="test-secret" * 8))
        self.read = self.stack.enter_context(patch.object(bilibili_session, "session", side_effect=lambda *a, **kw: (deepcopy(self.value), "ciphertext")))

    def test_identity_is_stable_across_verification_but_changes_on_rebinding(self):
        before = access.current_revision(URL)
        self.value["last_verified_at"] += 300
        self.assertEqual(access.current_revision(URL), before)
        self.value["cookies"][0]["value"] = "replacement"
        self.assertNotEqual(access.current_revision(URL), before)
        self.assertNotIn("fixture", before)

    def test_admin_uses_actor_credentials_and_separates_cache_under_same_owner(self):
        owner = accounts.data_owner.set(99)
        self.addCleanup(accounts.data_owner.reset, owner)
        first = cache.parse_key(URL)
        self.assertIn(":99:", first)
        marker = accounts.principal.set(accounts.Principal(43, "other-actor", "super_admin"))
        try:
            second = cache.parse_key(URL)
            self.assertEqual(self.read.call_args.args[0], 43)
            self.assertNotEqual(first, second)
        finally:
            accounts.principal.reset(marker)

    def test_disconnect_invalidates_inflight_result_before_cache_write(self):
        started, release = threading.Event(), threading.Event()
        def extract(url):
            started.set()
            release.wait(2)
            return schemas.ParseResponse(title="old", webpage_url=url, formats=[])
        from contextvars import copy_context
        with patch.object(parse_cache, "_get_sniff_cache", return_value=None), \
                patch.object(parse_cache, "_set_sniff_cache") as store, \
                patch.object(parse_runtime, "flights", {}), patch.object(parse_runtime, "epochs", {}), \
                ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(copy_context().run, parse_runtime.resolve, URL, extract)
            self.assertTrue(started.wait(1))
            self.value = None
            release.set()
            with self.assertRaises(HTTPException) as caught:
                pending.result()
            self.assertEqual(caught.exception.status_code, 409)
            store.assert_not_called()

    def test_network_verification_failure_does_not_turn_binding_into_guest(self):
        with patch.object(bilibili_session, "session", side_effect=[(self.value, "raw"), HTTPException(502, "network")]):
            with self.assertRaises(HTTPException) as caught:
                access.capture(URL)
            self.assertEqual(caught.exception.status_code, 502)

    def test_invalid_verified_binding_is_reported_as_expired(self):
        with patch.object(bilibili_session, "session", side_effect=[(self.value, "raw"), (None, None)]):
            result = access.capture(URL)
            self.assertEqual(result.mode, "expired")
            self.assertEqual(result.cookies, [])

    def test_cookies_are_scoped_to_bilibili_even_after_redirect_to_cdn(self):
        captured = []
        def send(request, **kwargs):
            captured.append(request)
            response = requests.Response()
            response.status_code = 302 if len(captured) == 1 else 200
            response.url, response.raw = request.url, io.BytesIO(b"{}")
            if len(captured) == 1:
                response.headers["Location"] = "https://cdn.bilivideo.com/video.m4s"
            return response
        with YoutubeDL({"quiet": True, "cachedir": False, "bilibili_access": access.capture(URL)}, auto_init=False) as ydl, \
                patch.object(ydl.session, "send", side_effect=send), \
                patch("backend.infrastructure.ytdlp.video_network.validate"), \
                patch("backend.infrastructure.ytdlp.platform_access.require"):
            ydl.urlopen("https://api.bilibili.com/fixture").close()
        self.assertIn("SESSDATA=fixture", captured[0].headers.get("Cookie", ""))
        self.assertNotIn("Cookie", captured[1].headers)

    def test_preview_reuse_and_tokens_reject_changed_binding(self):
        scope = access.current_revision(URL)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.mp4"
            source.write_bytes(b"fixture media")
            value = dict(user_id=42, parse_record_id="record", referer=URL, has_audio=True, duration=10,
                         alternate=False, expires_at=time.time() + 100, credential_scope=scope)
            preview_cache.store(root, source, value, "1080p")
            self.assertIsNotNone(preview_cache.find(root, 42, "record", URL, "1080p"))
            self.value = None
            self.assertIsNone(preview_cache.find(root, 42, "record", URL, "1080p"))
            with self.assertRaises(HTTPException):
                access.validate(URL, scope)

    def test_capture_pins_one_binding_for_repeated_options(self):
        with access.scope(URL) as current:
            first = parsing._ydl_base_options(URL)
            self.assertIs(first["bilibili_access"], current)
            self.value = None
            with self.assertRaises(HTTPException):
                current.check(force=True)
        self.assertNotIn("Cookie", first["http_headers"])

    def test_automatic_selection_keeps_muxed_fallback(self):
        self.assertEqual(access.strict_format(URL, "bestvideo+bestaudio/best"), "bestvideo+bestaudio/best")
        self.assertEqual(access.strict_format(URL, "30080+bestaudio/best"), "30080+bestaudio")


class BangumiTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.play = {"code": 0, "result": {"play_check": {"play_detail": "PLAY_WHOLE"}, "video_info": {
            "timelength": 10000,
            "support_formats": [{"quality": 80, "new_description": "1080P 高清", "need_login": True},
                                {"quality": 32, "new_description": "480P 标清"}],
            "dash": {"video": [{"id": 32, "baseUrl": "https://cdn.bilivideo.com/video-30032.m4s",
                                "width": 852, "height": 480, "mimeType": "video/mp4", "codecs": "avc1.64001f"}],
                     "audio": [{"id": 30280, "baseUrl": "https://cdn.bilivideo.com/audio.m4s",
                                "mimeType": "audio/mp4", "codecs": "mp4a.40.2"}]}}}}
        self.metadata = {"code": 0, "result": {"title": "series", "episodes": [
            {"id": 733317, "cid": 1, "aid": 2, "title": "2", "long_title": "episode"}]}}
        def respond(ie, url, video_id, **kwargs):
            return deepcopy(self.play if "playurl" in url else self.metadata)
        self.api = self.stack.enter_context(patch.object(BilibiliBangumiApiIE, "_download_json", autospec=True, side_effect=respond))
        self.stack.enter_context(patch.object(BilibiliBangumiApiIE, "extract_subtitles", return_value={}))
        self.stack.enter_context(patch.object(BilibiliBangumiApiIE, "_download_webpage", side_effect=AssertionError("must use API")))
        self.ydl = self.stack.enter_context(YoutubeDL({"quiet": True, "cachedir": False}, auto_init=False))

    def test_api_checks_episode_and_reports_actual_permission_requirements(self):
        info = self.ydl.extract_info(URL, download=False)
        self.assertEqual(info["id"], "733317")
        self.assertEqual(self.api.call_args_list[0].kwargs["query"]["qn"], 127)
        self.assertEqual(self.ydl.bilibili_restricted_qualities,
                         [{"quality": 80, "label": "1080P 高清", "requirement": "login"}])
        self.assertIn("480P 标清", formats._extract_formats(info)[0].label)

    def test_wrong_episode_and_preview_are_rejected(self):
        self.metadata["result"]["episodes"][0]["id"] = 999
        with self.assertRaises(BilibiliVideoError):
            self.ydl.get_info_extractor("BiliBiliBangumi")._real_extract(URL)
        self.play["result"]["play_check"]["play_detail"] = "PLAY_PREVIEW"
        with self.assertRaises(BilibiliVideoError):
            self.ydl.get_info_extractor("BiliBiliBangumi")._real_extract(URL)

    def test_explicit_hd_selection_cannot_fall_back_to_480p(self):
        pinned = access.Access(0, "guest:0")
        with YoutubeDL({"quiet": True, "cachedir": False, "bilibili_access": pinned,
                        "format": "30080+bestaudio/best"}, auto_init=False) as ydl:
            with self.assertRaises(DownloadError):
                ydl.extract_info(URL, download=False)

    def test_all_qualities_and_codecs_survive_format_limit(self):
        video = self.play["result"]["video_info"]["dash"]["video"][0]
        items = [{**video, "format_id": str(i), "height": height, "quality": quality,
                  "vcodec": codec, "acodec": "none", "fps": 60, "tbr": i,
                  "filesize": 1000000 if height == 480 else 1}
                 for i, (height, quality, codec) in enumerate(
                     [(h, q, c) for h, q in ((480, 32), (720, 64), (1080, 80), (1080, 112), (2160, 120))
                      for c in ("avc1", "hvc1", "av01")], 1)]
        result = formats._extract_formats({"webpage_url": URL, "formats": items})
        self.assertEqual(len(result), 15)
        self.assertEqual(result[0].resolution, "2160p")
        self.assertTrue(all("fps" in item.label for item in result))
        self.assertTrue(any("AV1" in item.label for item in result))
        self.assertTrue(any("H.265" in item.label for item in result))
