import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from backend.infrastructure import generation, speech
from backend.modules.video import hybrid, schemas, tasks, summary, screen_source, translation
from backend.modules.video.paragraphs import reading_groups


def cue(start, end, text):
    return schemas.SubtitleSegment(start=start, end=end, text=text, timestamp="")


class HybridTests(unittest.TestCase):
    def setUp(self):
        self.task = tasks.SummaryTask("hybridtest", "https://example.com/video")
        self.task.learning = schemas.SummaryRequest(url=self.task.url, transcript_source="hybrid",
            source_language="en", generate_summary=False, generation_mode="bilingual", allow_speech=True)

    def test_requires_consent(self):
        self.task.learning.allow_speech = False
        with self.assertRaises(RuntimeError):
            hybrid.choose(self.task)

    def test_alignment_retains_unmatched_and_normalizes_time(self):
        audio = cue(0, 60, "Well, it's830 get up and have breakfast more words")
        rows = list(hybrid.align(audio, [cue(3, 6, "It's 8.30.Get up and have breakfast!")], False))
        self.assertEqual([r.original for r in rows], ["Well,", "It's 8:30. Get up and have breakfast!", "more words"])
        self.assertEqual([r.end for r in rows], [None, 6, None])

    def test_conflict(self):
        rows = list(hybrid.align(cue(0, 10, "We should leave at 8:30 today."),
                                 [cue(1, 4, "We should leave at 8:40 today.")], False))
        self.assertTrue(rows[0].needs_review)
        self.assertIn("8:30", rows[0].original)

    def test_ordered_callback(self):
        gate = Event()
        def compute(index):
            if index == 0:
                gate.wait(1)
            else:
                gate.set()
            return index
        ordered = []
        with ThreadPoolExecutor(2) as pool:
            generation.bounded_map(compute, range(4), workers=2, executor=pool, on_ordered=ordered.append)
        self.assertEqual(ordered, list(range(4)))

    def test_platform_short_circuit(self):
        result = ({"duration": 4}, "en", "manual", [cue(0, 4, "Hello")])
        with patch.object(screen_source, "platform", return_value=result), patch.object(screen_source, "metadata"), \
                patch.object(summary, "_extract_speech_summary_source") as transcribe:
            self.assertEqual(hybrid.choose(self.task), result)
            transcribe.assert_not_called()

    def test_reuse_and_group(self):
        audio = [cue(0, 8, "Hello there. What time is it?")]
        screen = [cue(0, 3, "Hello there."), cue(3, 8, "What time is it?")]
        with patch.object(screen_source, "platform", return_value=None), \
                patch.object(screen_source, "metadata", return_value=({"duration":8,"title":"test"}, "")), \
                patch.object(hybrid, "history", return_value=(audio, screen, False, "en")), \
                patch.object(summary, "_load_ai_config", return_value={"model":"test"}), \
                patch.object(summary, "_save_summary_files", side_effect=lambda t,r:r), \
                patch.object(translation, "translate", return_value={1:"你好。几点了？"}), \
                patch.object(summary, "_extract_speech_summary_source") as transcribe:
            summary._run_summary(self.task)
            transcribe.assert_not_called()
        self.assertEqual(self.task.status, "finished", self.task.error)
        data = self.task.result.bilingual
        self.assertEqual(len(data.cues), 2)
        self.assertEqual(len(data.paragraphs), 1)
        self.assertEqual(len(list(reading_groups(data))), 1)
        self.assertTrue(data.precise)
        self.assertEqual(data.stats["reused_screen"], 2)

    def test_ocr_failure_keeps_audio(self):
        def transcribe(task, info, on_chunk):
            task.precise = False
            on_chunk([speech.SpeechSegment(0, 10, "Hello!", False)])
            return info, "en", "speech", [cue(0, 10, "Hello!")]
        with patch.object(screen_source, "platform", return_value=None), \
                patch.object(screen_source, "metadata", return_value=({"duration":10,"title":"test"}, "")), \
                patch.object(hybrid, "scan", side_effect=RuntimeError()), \
                patch.object(summary, "_load_ai_config", return_value=None), \
                patch.object(summary, "_extract_speech_summary_source", side_effect=transcribe):
            hybrid.choose(self.task)
        self.assertFalse(self.task.screen_result.precise)
        self.assertEqual(self.task.screen_result.paragraphs[0].original, "Hello!")
        self.assertTrue(self.task.screen_result.warnings)
