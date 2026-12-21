"""Speech-first learning transcript with optional, time-bounded screen evidence."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import copy_context
from difflib import SequenceMatcher
from threading import Event
import re
import time

from backend.infrastructure import generation
from backend.modules.accounts import service as accounts
from . import bilingual, screen_ocr, screen_source, store, tasks, translation
from .paragraphs import spoken_language
from .schemas import LearningResult, Paragraph, SubtitleSegment, SummaryResult
from .subtitles import _format_timestamp


def history(task, duration):
    if not duration or not task.user_id or task.user_id != task.actor or not task.parse_record_id:
        return [], [], False, None
    with accounts.database() as cursor:
        records = store.learning_history(cursor, task.user_id, task.parse_record_id)
    audio, screen, precise, lang = [], [], False, None
    for record in records:
        result = record.get("result") or {}
        data = result.get("bilingual") or {}
        language = data.get("source_language")
        if (record.get("url") != task.url or not language or language == "auto"
                or task.learning.source_language not in ("auto", language)
                or data.get("audio_track_id") != task.learning.audio_track_id
                or (lang and language != lang)):
            continue
        source = data.get("source")
        def read(key, original):
            items = result.get("transcript") if source == original else data.get(key)
            try:
                rows = [SubtitleSegment.model_validate(x) for x in items or []]
            except ValueError:
                return []
            if any(not r.text.strip() or not r.end or not 0 <= r.start < r.end <= duration+2
                   or (i and r.start < rows[i-1].start) for i, r in enumerate(rows)):
                return []
            return rows
        speech = read("speech_segments", "speech")
        if (not audio and record.get("status") == "finished" and data.get("extraction_complete", True)
                and speech and speech[0].start <= 2 and speech[-1].end >= duration-2
                and all(b.start-a.end <= 2 for a, b in zip(speech, speech[1:]))):
            audio, lang = speech, language
            precise = data.get("stats", {}).get("speech_precise", data.get("precise", False))
        frames = read("screen_segments", "ocr")
        if frames and not data.get("stats", {}).get("speech_rows") and (not screen or frames[-1].end > screen[-1].end):
            screen, lang = frames, language
    return audio, screen, precise, lang


def normalized(text):
    return "".join(c.lower() for c in text if c.isalnum())


def align(segment, frames, precise):
    """Anchor matching words in source order. Keep unmatched speech, including repetitions."""
    raw = segment.text
    def residual(text):
        text = re.sub(r"([.!?])(?=[A-Z])", r"\1 ", text)
        for part in re.split(r"(?<=[.!?。！？])\s+(?=[A-Z\u4e00-\u9fff])", text.strip()):
            if normalized(part):
                # A chunk timestamp cannot locate a leftover phrase within a matched cue.
                yield Paragraph(id=0, start=segment.start, end=None, original=part)
    if precise and not frames:
        yield Paragraph(id=0, start=segment.start, end=segment.end, original=raw)
        return
    if not segment.end or not frames:
        yield from residual(raw)
        return
    indices = [i for i, c in enumerate(raw) if c.isalnum()]
    source = normalized(raw)
    cursor = offset = 0
    for cue in frames:
        middle = (cue.start + cue.end)/2
        if not segment.start <= middle < segment.end:
            continue
        needle = normalized(cue.text)
        if len(needle) < 3:
            continue
        pos = source.find(needle, cursor)
        if pos >= 0:
            left, right = pos, pos+len(needle)
        else:
            blocks = SequenceMatcher(None, needle, source[cursor:], autojunk=False).get_matching_blocks()[:-1]
            if not blocks or sum(b.size for b in blocks) < .87*len(needle):
                continue
            left = cursor+blocks[0].b
            right = cursor+blocks[-1].b+blocks[-1].size
            if right-left > len(needle)*1.12 or blocks[0].a or blocks[-1].a+blocks[-1].size != len(needle):
                continue
        if right > len(indices):
            continue
        start, end = indices[left], indices[right-1]+1
        if (start and raw[start-1].isalpha()) or (end < len(raw) and raw[end].isalpha()):
            continue
        while end < len(raw) and raw[end] in ".,?!;:。！？":
            end += 1
        before = raw[offset:start].strip()
        yield from residual(before)
        original = raw[start:end]
        # Only accept lexical differences for a missing infinitive marker.
        safe = translation.faithful(original, cue.text) or translation.faithful(
            original, re.sub(r"\bgoing\s+to\b", "going", cue.text, count=1, flags=re.I))
        corrected = re.sub(r"([.!?])(?=[A-Z])", r"\1 ", cue.text)
        corrected = re.sub(r"(?i)\b(it's|it is|at)\s+([01]?\d|2[0-3])\.([0-5]\d)\b",
                           r"\1 \2:\3", corrected)
        yield Paragraph(id=0, start=cue.start, end=cue.end, original=corrected if safe else original,
                        raw_text=original, needs_review=not safe)
        cursor, offset = right, end
    if precise and not offset:
        yield Paragraph(id=0, start=segment.start, end=segment.end, original=raw)
    else:
        yield from residual(raw[offset:])


def scan(task, media, screen, stats, stopped, duration):
    deadline = time.monotonic() + 75
    def interrupted():
        return stopped.is_set() or time.monotonic() >= deadline
    def check():
        if task.cancel.is_set() or interrupted():
            raise InterruptedError()
    if not screen_source.scan_slot.acquire(blocking=False):
        raise InterruptedError("画面识别忙")
    try:
        resume = screen[-1].end if screen else 0
        with screen_source.video_frames(task, media, check, interrupted=interrupted) as frames:
            def remaining():
                for i, frame in enumerate(frames):
                    check()
                    if i / screen_ocr.FPS >= resume:
                        yield frame
            samples = screen_ocr.ordered(remaining(), task.learning.source_language, check, stats, fast=True)
            with closing(samples):
                for item in screen_ocr.cues(samples, stats):
                    check()
                    if item.end-item.start < .5:
                        continue
                    item.start += resume
                    item.end += resume
                    item.timestamp = _format_timestamp(item.start)
                    screen.append(item)
                    task.timing.update("hybrid_screen", completed_units=int(item.end), total_units=int(duration))
    finally:
        screen_source.scan_slot.release()


def choose(task):
    from .summary import _extract_speech_summary_source, _load_ai_config
    fast = task.learning.transcript_source == "speech"
    if not fast and not task.learning.allow_speech:
        raise RuntimeError("智能混合需要允许语音转写。")
    check = generation.request_checkpoint.get()
    task.bilibili_access = screen_source.bilibili_access.capture(task.url)
    pool = ThreadPoolExecutor(2, thread_name_prefix="hybrid")
    stopped = Event()
    pending = []
    try:
        probe = None if fast else pool.submit(copy_context().run, screen_source.platform, task)
        video = pool.submit(copy_context().run, screen_source.metadata, task)
        while probe and not probe.done():
            check()
            time.sleep(.1)
        check()
        if probe and not probe.exception() and screen_source.complete_source(probe.result()):
            return probe.result()
        check()
        try:
            info, media = video.result()
        except RuntimeError:
            check()
            return _extract_speech_summary_source(task, None)
        duration = info.get("duration") or 0
        with task.timing.stage("reuse", "检查历史转写与画面字幕", "source"):
            audio, screen, precise, lang = history(task, duration) if not fast else ([], [], False, None)
        stats = dict(frames=0, calls=0, skipped=0, uncertain=0, translated=0,
                     reused_audio=len(audio), reused_screen=len(screen))
        task.timing.update("reuse", reused=bool(audio or screen))
        check()
        worker = None
        if not fast and (not screen or screen[-1].end < duration-2):
            task.timing.start("hybrid_screen", "辅助画面识别（限时）", "source")
            def run_screen():
                try:
                    scan(task, media, screen, stats, stopped, duration)
                finally:
                    task.timing.stop("hybrid_screen")
            worker = pool.submit(copy_context().run, run_screen)
        try:
            config = _load_ai_config()
        except RuntimeError:
            config = None
        label = "快速音频转写" if fast else "智能混合"
        source = "speech" if fast else "hybrid"
        data = LearningResult(source_language=lang or task.learning.source_language, source=source,
            precise=False, paragraphs=[], extraction_complete=False, proofread=task.learning.proofread,
            generate_summary=task.learning.generate_summary, audio_track_id=task.learning.audio_track_id)
        rows = data.paragraphs
        def collect(wait=False):
            for future in pending[:]:
                while wait and not future.done():
                    check()
                    time.sleep(.1)
                if future.done():
                    check()
                    bilingual.apply_batch(rows, future.result())
                    pending.remove(future)

        def publish():
            check()
            stats["translated"] = sum(bool(p.translation) for p in rows)
            stats.setdefault("first_ms", round(task.timing.now()-task.timing.accepted_at_ms))
            if not fast and not data.extraction_complete:
                data.screen_segments = list(screen)
            data.word_target = task.learning.word_target
            data.stats = stats.copy()
            data.stats["seconds"] = screen[-1].end if screen else 0
            snapshot = SummaryResult(title=info["title"], webpage_url=task.url, language=data.source_language,
                source=label, transcript=[SubtitleSegment(start=p.start, end=p.end, text=p.original, timestamp=_format_timestamp(p.start)) for p in rows], bilingual=data.model_copy(deep=True), summary_markdown="")
            detail = "提取完成后整段翻译" if task.learning.word_target else f"已翻译 {stats['translated']} 条"
            tasks._set_summary_task(task, result=snapshot, message=f"{label} · 已整理 {len(rows)} 条字幕 · {detail}")

        def append(batch):
            check()
            start = len(rows)
            for segment in batch:
                for row in align(segment, list(screen), getattr(segment, "precise", precise)):
                    row.id = len(rows)+1
                    rows.append(row)
            if start == len(rows):
                return
            if data.source_language == "auto":
                data.source_language = spoken_language(None, batch, "auto")
            collect()
            if not task.learning.word_target and config and data.source_language not in ("zh", "auto"):
                for i in range(start, len(rows), 15):
                    if len(pending) >= 2:
                        break  # Remaining rows are translated by bilingual.generate.
                    task.timing.start("summary_model", "增量校对、翻译与总结")
                    pending.append(generation.model_executor.submit(copy_context().run, bilingual.process_batch,
                        config, list(rows), rows[i:i+15], data.proofread, check))
            publish()

        def stop_screen():
            if worker:
                limit = time.monotonic()+10
                while not worker.done() and time.monotonic() < limit:
                    check()
                    collect()
                    time.sleep(.1)
                stopped.set()
                task.timing.stop("hybrid_screen")
                if not worker.done() or worker.exception():
                    data.warnings.append("画面识别超时或不可用，未对齐部分保留原声转写。")

        if audio:
            tasks._set_summary_task(task, progress=35, message="复用历史语音转写，补充画面字幕")
            split = next((i for i, a in enumerate(audio) if not screen or a.end > screen[-1].end), len(audio))
            append(audio[:split])
            stop_screen()
            append(audio[split:])
        else:
            waiting = []
            def flush(batch):
                waiting.extend(batch)
                # Allow a short lead for screen evidence without blocking ASR workers.
                count = 0
                for item in waiting:
                    if worker and not worker.done() and (not screen or item.end > screen[-1].end) and waiting[-1].end-item.end < 60:
                        break
                    count += 1
                if count:
                    append(waiting[:count])
                    del waiting[:count]
            _, lang, _, audio = _extract_speech_summary_source(task, info, on_chunk=flush)
            precise = task.precise
            stop_screen()
            append(waiting)
            if not rows:
                append(audio)
        if not rows:
            raise RuntimeError("没有可用的原声文稿。")
        if pending:
            with task.timing.stage("translation_wait", "等待首批翻译收尾", "summary_model"):
                collect(True)
        check()
        data.source_language = lang or data.source_language
        data.precise = all(p.end is not None for p in rows) and all(a.end <= b.start for a, b in zip(rows, rows[1:]))
        stats["speech_precise"] = precise
        if not fast:
            data.speech_segments = audio
        data.screen_segments = list(screen)
        data.extraction_complete = True
        publish()
        task.screen_result = data
        segments = [SubtitleSegment(start=p.start, end=p.end, text=p.original, timestamp=_format_timestamp(p.start)) for p in rows]
        return info, data.source_language, source, audio if fast else segments
    finally:
        stopped.set()
        for future in pending:
            future.cancel()
        pool.shutdown(wait=False, cancel_futures=True)
