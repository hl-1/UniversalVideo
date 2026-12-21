import json
import unittest
from unittest.mock import patch

from backend.infrastructure.speech import response_segments
from backend.modules.video import schemas, subtitles, summary, tasks, translation, transcript_export
from backend.modules.video.paragraphs import paragraphs, spoken_language


class LearningTests(unittest.TestCase):
    def setUp(self):
        self.url = "https://example.com/video"
        self.rows = [schemas.SubtitleSegment(start=i*3, end=i*3+2, timestamp=str(i*3),
                     text=f"I'm gonna try {i}.") for i in range(32)]

    def task(self):
        task = tasks.SummaryTask("abc123abc123", self.url)
        task.learning = schemas.SummaryRequest(url=self.url, generation_mode="bilingual")
        task.bilibili_prepared = True
        task.prepared_source = ({"title": "英语"}, "en", "manual", self.rows)
        return task

    def test_prefer_original_not_translated(self):
        info = {"language": "en", "subtitles": {"zh": [{"url": "zh"}], "en": [{"url": "en"}]}}
        self.assertEqual(subtitles._select_subtitle(info)[0], "zh")
        self.assertEqual(subtitles._select_subtitle(info, "auto")[0], "en")
        info["subtitles"]["en"][0]["url"] = "test?tlang=en"
        self.assertIsNone(subtitles._select_subtitle(info, "en"))
        self.assertIsNone(subtitles._select_subtitle({"subtitles": {"zh": [{"url": "zh"}]}}, "auto"))

    def test_repeated_speech_and_split_cues(self):
        content = json.dumps({"body": [{"from": i, "to": i+1, "content": text}
            for i, text in enumerate(["I am", "ready.", "Yes!", "Yes!"])]})
        items = subtitles._parse_subtitle_content(content, "json", learning=True)
        self.assertEqual([p.original for p in paragraphs(items, True)], ["I am ready.", "Yes!", "Yes!"])

    def test_asr_without_alignment(self):
        self.assertFalse(response_segments({"text": "Hello."}, 0, 60)[0].precise)
        self.assertIsNone(paragraphs(self.rows, False)[0].end)
        self.assertEqual(spoken_language("English", self.rows, "auto"), "en")

    def test_validate_ids(self):
        rows = paragraphs(self.rows[:2], True)
        with patch.object(translation, "complete", return_value='[{"id":1,"translation":"一"},{"id":1,"translation":"二"}]'):
            with self.assertRaises(ValueError):
                translation.translate({}, rows, [])

    @patch.object(summary, "_save_summary_files", side_effect=lambda task, result: result)
    @patch.object(summary, "_load_ai_config", return_value={"model": "test"})
    def test_partial_failure_retry_and_summary_order(self, *_):
        def translate(_, batch, context):
            if batch[0].id == 16:
                raise RuntimeError()
            return {row.id: "译文" for row in reversed(batch)}
        task = self.task()
        task.learning.word_target = None  # Legacy cue-by-cue retry snapshot.
        with patch.object(translation, "translate", side_effect=translate), patch.object(
                translation, "complete", side_effect=["Summary", "总结"]) as model:
            summary._run_summary(task)
            self.assertEqual(task.status, "finished", task.error)
            self.assertEqual(model.call_args.args[-1], "Summary")
        data = task.result.bilingual
        self.assertTrue(data.warnings)
        self.assertEqual(data.paragraphs[15].translation, "")
        self.assertEqual(data.paragraphs[31].original, self.rows[31].text)
        self.assertIn(self.rows[31].text, transcript_export.markdown(task.result))
        retry = self.task()
        retry.retry_result = schemas.SummaryResult.model_validate_json(task.result.model_dump_json())
        with patch.object(translation, "translate", return_value={i:"补译" for i in range(16,31)}) as model:
            summary._run_summary(retry)
            self.assertEqual(model.call_count, 1)
            self.assertEqual(model.call_args.args[1][0].id, 16)
        self.assertFalse(retry.result.bilingual.warnings)
        self.assertEqual(retry.result.bilingual.paragraphs[15].translation, "补译")

    def test_cancel_stops_translation(self):
        task = self.task()
        task.cancel.set()
        with patch.object(translation, "complete") as model:
            summary._run_summary(task)
            model.assert_not_called()
        self.assertNotEqual(task.status, "finished")

    def test_no_model_preserves_original(self):
        task = self.task()
        with patch.object(summary, "_load_ai_config", side_effect=RuntimeError()), patch.object(
                summary, "_save_summary_files", side_effect=lambda t, r: r):
            summary._run_summary(task)
        self.assertEqual(task.status, "finished", task.error)
        self.assertEqual(len(task.result.bilingual.cues), 32)
        self.assertTrue(task.result.bilingual.warnings)

    def test_full_text_plan_batches_and_preserves_cues(self):
        from backend.modules.video import bilingual
        task = self.task()
        task.source_info = {"title":"test", "webpage_url":self.url}
        task.learning.generate_summary = False
        task.transcript = [schemas.SubtitleSegment(start=i, end=i+1, timestamp=str(i),
            text="We have a little time to talk about this today.") for i in range(176)]
        def complete(config, instruction, payload):
            self.assertIn("翻译", instruction)
            return json.dumps([{"id":r["id"], "translation":["译。"] * len(r["text"])} for r in payload["rows"]])
        with patch.object(translation,"complete",side_effect=complete) as model:
            data = bilingual.generate(task,"en","manual",{"model":"test"}).bilingual
        self.assertEqual(len(data.paragraphs),16)
        self.assertEqual(model.call_count,4)
        self.assertEqual([i for p in data.paragraphs for i in p.cue_ids], list(range(1,177)))
        self.assertTrue(all(p.translation == "译。" for p in data.cues))
        self.assertIn("16/16 段",task.message)

    def test_internal_missing_timestamp_does_not_split_dialogue(self):
        from backend.modules.video.paragraphs import prepare_reading
        rows = paragraphs(self.rows[:6],True)
        rows[2].end = None
        data = schemas.LearningResult(source="hybrid",source_language="en",precise=False,paragraphs=rows)
        prepare_reading(data,110)
        self.assertEqual(len(data.paragraphs),1)
        self.assertEqual(data.paragraphs[0].end,rows[-1].end)

    def test_translation_and_summary_follow_text_options(self):
        base = dict(model="deepseek-ai/DeepSeek-V4.1-Flash",
                    base_url="https://api.siliconflow.cn/v1", api_key="test")
        with patch.object(translation, "OpenAI"), patch.object(translation, "_single_model_completion") as client:
            client.return_value.choices[0].message.content = '[{"id": 1, "translation": "你好"}]'
            row = schemas.Paragraph(id=1, start=0, end=1, original="Hello")
            for settings in ({}, {"enable_thinking": False}, {"enable_thinking": True, "stream": True}):
                with self.subTest(settings=settings):
                    config = {**base, **settings}
                    client.reset_mock()
                    self.assertEqual(translation.translate(config, [row], []), {1: "你好"})
                    translation.summarize(config, "en", [row])
                    for call in client.call_args_list:
                        self.assertEqual(call.kwargs.get("extra_body"),
                                         {"enable_thinking": settings["enable_thinking"]}
                                         if settings else None)
                        self.assertEqual(call.kwargs.get("stream", False), settings.get("stream", False))
