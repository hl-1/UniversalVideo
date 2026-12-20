import threading
import unittest
from unittest.mock import patch
from contextlib import contextmanager
import numpy as np

from backend.modules.video import screen_ocr as ocr, screen_source as source, summary, schemas, tasks, translation


class ScreenTests(unittest.TestCase):
    def setUp(self):
        self.task = tasks.SummaryTask("ocr-test", "https://example.com/video")
        self.task.learning = schemas.SummaryRequest(url=self.task.url, generation_mode="bilingual",
            transcript_source="ocr", source_language="en", generate_summary=False)
        self.task.screen_scan = True

    def test_platform_span(self):
        items = [schemas.SubtitleSegment(start=i, end=i+2, timestamp="", text="OK") for i in range(0,120,4)]
        self.assertTrue(source.complete_source(({"duration":120}, "en", "manual", items)))
        self.assertFalse(source.complete_source(({"duration":922}, "en", "manual", items)))
        self.assertEqual(list(source.gaps(items, 922)), [(118,922)])

    def test_ocr_order_and_duplicates(self):
        stats = dict(frames=16, uncertain=0)
        values = [(0, ("Hello!", .99)), (1, ("Hello!", .99)), (2, ("", 0)), (3, ("Hello!", .75))]
        cues = list(ocr.cues(values, stats))
        self.assertEqual([(i.start,i.end) for i in cues], [(0,2),(3,4)])
        self.assertEqual(stats["uncertain"], 1)

    def test_safe_correction(self):
        self.assertTrue(translation.faithful("it's830", "It's 8:30."))
        self.assertFalse(translation.faithful("I should go", "I shouldn't go."))
        self.assertFalse(translation.faithful("I'll be there at 830", "I'll be there at 8:00."))

    def test_cancel_stops_queue(self):
        with patch.object(ocr, "recognize") as model:
            check = lambda: (_ for _ in ()).throw(RuntimeError("cancelled"))
            with self.assertRaisesRegex(RuntimeError,"cancelled"):
                list(ocr.ordered([None], "en", check, {}))
            model.assert_not_called()

    def test_pipeline_publishes_before_last_frame(self):
        self.task.learning.word_target = None  # Legacy streaming mode.
        first = threading.Event()
        frames_done = threading.Event()
        @contextmanager
        def video(*args):
            def stream():
                for index in range(12):
                    if index == 10:
                        self.assertTrue(first.wait(2))
                    for _ in range(8):
                        yield np.full((96,480), index, dtype=np.uint8)
                frames_done.set()
            yield stream()
        def translate(config, batch, context):
            if batch[0].id == 1:
                self.assertFalse(frames_done.is_set())
                first.set()
            return {p.id:"译文" for p in batch}
        def recognize(frame, lang):
            return f"Hello {int(frame[0,0])}", .99
        with patch.object(source, "metadata", return_value=({"title":"test","duration":24}, "local")), \
             patch.object(source, "video_frames", video), patch.object(ocr,"recognize",recognize), \
             patch.object(summary, "_load_ai_config", return_value={"model":"test"}), \
             patch.object(summary,"_save_summary_files",side_effect=lambda task,result:result), \
             patch.object(translation,"translate",side_effect=translate):
            summary._run_summary(self.task)
        self.assertEqual(self.task.status,"finished", self.task.error)
        data = self.task.result.bilingual
        self.assertTrue(data.extraction_complete)
        self.assertEqual(data.stats["calls"],12)
        self.assertEqual(data.stats["skipped"],84)
        self.assertEqual([p.original for p in data.paragraphs],[f"Hello {i}" for i in range(12)])
        self.assertTrue(all(p.translation for p in data.paragraphs))

    def test_auto_no_speech_without_opt_in(self):
        self.task.learning.transcript_source = "auto"
        with patch.object(source,"platform",return_value=None), \
             patch.object(source,"metadata",return_value=({"duration":120},"local")), \
             patch.object(source,"scan",side_effect=source.NoCaptions()), \
             patch.object(summary,"_extract_speech_summary_source") as speech:
            with self.assertRaises(RuntimeError):
                source.choose(self.task)
            speech.assert_not_called()

    def test_corrected_text_keeps_recognition(self):
        row = schemas.Paragraph(id=1,start=0,end=2,original="it's830")
        response = '[{"id":1,"corrected":"It\\u0027s 8:30.","translation":"八点半了。"}]'
        with patch.object(translation,"complete",return_value=response):
            answers = translation.translate({}, [row], [], proofread=True)
        source.bilingual.apply_batch([row], answers)
        self.assertEqual(row.raw_text,"it's830")
        self.assertEqual(row.original,"It's 8:30.")
