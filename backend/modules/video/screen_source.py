"""Race the subtitle lookup against a bounded local video scan."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from contextvars import copy_context
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import subprocess
import threading
import time

from backend.core import storage
from backend.infrastructure import generation, video_proxy
from backend.modules.accounts import service as accounts
from . import bilibili_access, bilibili_session, bilingual, parse_cache, parsing, preview_sources, screen_ocr, subtitles, tasks, urls
from .paragraphs import spoken_language
from .schemas import LearningResult, Paragraph, SummaryResult

scan_slot = threading.BoundedSemaphore(1)


def complete_source(source):
    if not source or not source[3] or source[2] == "page_text":
        return False
    info, _, _, segments = source
    duration = info.get("duration")
    if not duration:
        return False
    ends = [s.end or s.start for s in segments]
    margin = max(10, duration * .15)
    return (segments[0].start <= margin and max(ends) >= duration-margin
            and all(s.start-prev <= max(45, duration*.2) for s, prev in zip(segments[1:], ends)))


def platform(task):
    wanted = task.learning.source_language
    with task.timing.stage("caption_probe", "原语言字幕检查", "source"):
        if urls._is_bilibili_url(task.url):
            header = bilibili_session.cookie_header(accounts.current().id)[0] if accounts.principal.get() else ""
            return subtitles._extract_bilibili_api_summary_source(task.url, cookie_header=header, strict=True, wanted=wanted)
        return subtitles._extract_summary_source(task.url, wanted=wanted, speech_fallback=lambda _: None)


def metadata(task):
    parsed = parse_cache._get_sniff_cache(task.url) or parsing.parse_video(task.url)
    if parsed.duration and parsed.duration > 14400:
        raise RuntimeError("画面识别暂支持 4 小时以内的视频。")
    direct = next((f.format_id for f in parsed.formats if f.format_id.startswith(("sniff:", "sniffpair:", "douyin-public"))), None)
    media = preview_sources.resolve(task.url, direct).media_url if direct else task.url
    return dict(title=parsed.title, duration=parsed.duration, webpage_url=task.url), media


@contextmanager
def video_frames(task, media, check, *, interrupted=None):
    stop = threading.Event()
    deadline = time.monotonic()+3600
    def active():
        if stop.is_set() or task.cancel.is_set() or (interrupted and interrupted()):
            raise RuntimeError("已停止画面提取。")
        if time.monotonic() > deadline:
            raise RuntimeError("画面识别超时，请使用更短的视频。")
    job = SimpleNamespace(value={"referer": task.url}, cancelled=stop)
    selected = threading.Event()
    members = []
    def ready(items):
        members.extend(items)
        selected.set()
    def fetch(path):
        with video_proxy.scope(task.url), bilibili_access.scope(task.url, task.bilibili_access):
            return preview_sources.download(job, media, path, active, lambda _: active(),
                format_id="bestvideo[height<=720]/best[height<=720]/bestvideo/best",
                progressive=True, on_selected=ready)[0]
    root = storage.directory("temp", uid=task.user_id or None)
    with TemporaryDirectory(dir=root, prefix="captions-") as tmp, ThreadPoolExecutor(1) as executor:
        future = executor.submit(copy_context().run, fetch, Path(tmp)/"source")
        try:
            while not selected.wait(.1):
                check()
                if future.done():
                    future.result()
                    raise RuntimeError("未获取到视频轨道。")
            member = members[0]
            def feed():
                while not member["path"].exists() and not future.done():
                    active()
                    stop.wait(.05)
                with member["path"].open("rb") as stream:
                    while not stop.is_set():
                        chunk = stream.read(65536)
                        if chunk:
                            yield chunk
                        elif future.done():
                            break
                        else:
                            stop.wait(.05)
            def stream():
                count = 0
                if member["downloader"] is preview_sources.HttpFD:
                    try:
                        for frame in screen_ocr.decode(None, task.learning, active, feed):
                            count += 1
                            yield frame
                    except RuntimeError:
                        if count:
                            raise
                while not future.done():
                    active()
                    check()
                    stop.wait(.1)
                path = future.result()
                if not count:
                    yield from screen_ocr.decode(path, task.learning, active)
            with closing(stream()) as frames:
                yield frames
        finally:
            stop.set()


def gaps(rows, duration):
    end = 0
    for row in rows:
        if row.start-end >= 30:
            yield end, row.start
        end = max(end, row.end or row.start)
    if duration-end >= 30:
        yield end, duration


def fill_gaps(task, data, segments, info, check):
    """Send only long uncaptioned intervals to ASR after explicit opt-in."""
    from backend.core import paths
    from backend.infrastructure import ai, audio, speech
    from backend.infrastructure.runtime import executable_name
    from .schemas import SubtitleSegment
    from .summary import _reusable_audio
    periods = list(gaps(data.paragraphs, info.get("duration") or 0))
    if not periods:
        return
    if task.learning.transcript_source != "auto" or not task.learning.allow_speech:
        data.warnings.append(f"有 {len(periods)} 个超过 30 秒的无字幕区间，请核对是否有遗漏。")
        return
    check()
    tasks._set_summary_task(task, message="正在补充长时间无画面字幕的片段")
    config = ai.load_config("speech")
    if task.learning.source_language != "auto":
        config = dict(config, transcription_options={"language": task.learning.source_language.split("-")[0]})
    options = parsing._ydl_base_options(task.url)
    options["http_headers"]["Referer"] = task.url
    if task.learning.audio_track_id:
        options["audio_track_id"] = task.learning.audio_track_id
    root = storage.directory("temp", uid=task.user_id or None)
    additions = []
    with TemporaryDirectory(dir=root, prefix="gap-") as tmp:
        folder = Path(tmp)
        source = _reusable_audio(task, options) or audio.download_audio(
            url=task.url, title="gap", task_id=task.task_id, output_format="m4a", download_dir=folder,
            ffmpeg_dir=paths.FFMPEG_DIR, options=options, expected_duration=info.get("duration"),
            progress=lambda *_: check())
        for start, end in periods:
            while start < end:
                check()
                length = min(60, end-start)
                wave = folder/"gap.wav"
                command = [str(paths.FFMPEG_DIR/executable_name("ffmpeg")), "-nostdin", "-loglevel", "error",
                           "-y", "-ss", str(start), "-i", str(source), "-t", str(length), "-vn",
                           "-ar", "16000", "-ac", "1", str(wave)]
                with subprocess.Popen(command, stderr=subprocess.DEVNULL) as proc:
                    deadline = time.monotonic()+60
                    try:
                        while proc.poll() is None:
                            check()
                            if time.monotonic() > deadline:
                                raise RuntimeError("补充音频切片超时")
                            time.sleep(.1)
                        if proc.returncode:
                            raise RuntimeError("补充音频切片失败")
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                payload = speech.transcribe_chunk(wave, config, checkpoint=check)
                for item in speech.response_segments(payload, start, length):
                    additions.append(SubtitleSegment(start=item.start, end=item.end,
                        timestamp=subtitles._format_timestamp(item.start), text=item.text))
                start += length
    check()
    if additions:
        segments.extend(additions)
        segments.sort(key=lambda item: item.start)
        data.paragraphs.extend(Paragraph(id=0, start=s.start, end=s.end, original=s.text, needs_review=True)
                               for s in additions)
        data.paragraphs.sort(key=lambda row: row.start)
        for i, row in enumerate(data.paragraphs, 1):
            row.id = i
        data.stats["speech_rows"] = len(additions)
        data.warnings.append("无字幕区间已用语音补充，标记段落的时间可能仅精确到分片。")


def scan(task, info, media, check):
    from .summary import _load_ai_config
    try:
        config = _load_ai_config()
    except RuntimeError:
        config = None
    stats = dict(frames=0, skipped=0, calls=0, uncertain=0, translated=0)
    language = task.learning.source_language
    data = LearningResult(source_language=language, source="ocr", precise=True, paragraphs=[],
        proofread=task.learning.proofread, audio_track_id=task.learning.audio_track_id,
        generate_summary=task.learning.generate_summary, extraction_complete=False)
    rows, segments, pending = data.paragraphs, [], deque()
    duration = info.get("duration") or 0
    def publish():
        check()
        data.stats = stats.copy()
        data.stats["seconds"] = stats["frames"]/screen_ocr.FPS
        task.timing.update("screen", completed_units=int(data.stats["seconds"]), total_units=int(duration))
        result = SummaryResult(title=info["title"], webpage_url=task.url, source="画面字幕 OCR（采样时间）",
            language=data.source_language, transcript=segments, bilingual=data.model_copy(deep=True), summary_markdown="")
        if task.learning.word_target:
            result.bilingual.word_target = task.learning.word_target
        progress = min(64, 12+52*data.stats["seconds"]/max(duration,1)) if duration else 25
        tasks._set_summary_task(task, progress=progress, result=result, transcript=list(segments),
            message=f"画面识别 {int(data.stats['seconds'])} 秒 · {len(rows)} 条字幕"
                    + (" · 提取完成后整段翻译" if task.learning.word_target else f" · 已翻译 {stats['translated']} 条"))

    def drain(wait):
        while pending and (wait or pending[0].done()):
            check()
            if not pending[0].done():
                time.sleep(.1)
                continue
            answer = pending.popleft().result()
            check()
            bilingual.apply_batch(rows, answer)
            stats["translated"] += len(answer)
            publish()
            if wait:
                break

    def submit(batch):
        if not task.learning.word_target and config and data.source_language != "zh":
            if len(pending) >= 2:
                drain(True)
            pending.append(generation.model_executor.submit(copy_context().run, bilingual.process_batch,
                config, list(rows), batch, data.proofread, generation.request_checkpoint.get()))

    cursor = 0
    def checked_frames(frames):
        for frame in frames:
            check()
            drain(False)
            if stats["frames"] and stats["frames"] % 40 == 0:
                if not rows:
                    tasks._set_summary_task(task, message=f"正在查找画面字幕 · {stats['frames']//4} 秒")
                if task.learning.transcript_source == "auto" and not rows and stats["frames"] >= 360:
                    raise NoCaptions("前 90 秒未检出稳定字幕，可手动选择画面字幕扫描全片。")
            yield frame
    try:
        with task.timing.stage("screen", "画面解码与 OCR", "source"), video_frames(task, media, check) as frames:
            samples = screen_ocr.ordered(checked_frames(frames), language, check, stats)
            with closing(samples):
                uncertain = 0
                for item in screen_ocr.cues(samples, stats):
                    check()
                    review = stats["uncertain"] > uncertain
                    uncertain = stats["uncertain"]
                    if item.end-item.start < .5:
                        continue
                    segments.append(item)
                    rows.append(Paragraph(id=len(rows)+1, start=item.start, end=item.end, original=item.text, needs_review=review))
                    if data.source_language == "auto":
                        data.source_language = spoken_language(None, segments, "auto")
                    if len(rows) == 1:
                        stats["first_ms"] = round(task.timing.now()-task.timing.accepted_at_ms)
                        publish()
                    if len(rows)-cursor >= (4 if not cursor else 15):
                        submit(rows[cursor:])
                        cursor = len(rows)
                        publish()
            if duration and stats["frames"]/screen_ocr.FPS < duration-max(3, duration*.03):
                raise RuntimeError("画面时间轴不完整，请重新生成。")
            if not rows:
                raise NoCaptions("没有识别到画面字幕，请调整区域或选择原声转写。")
            if cursor < len(rows):
                submit(rows[cursor:])
            while pending:
                drain(True)
            try:
                fill_gaps(task, data, segments, info, check)
            except PlatformReady:
                raise
            except Exception:
                check()
                data.warnings.append("长间隔语音补充失败，已保留画面文稿。")
            if "speech_rows" in data.stats:
                stats["speech_rows"] = data.stats["speech_rows"]
            data.extraction_complete = True
            publish()
            task.screen_result = data
            return info, data.source_language, "ocr", segments
    finally:
        for item in pending:
            item.cancel()


class NoCaptions(RuntimeError):
    pass


def choose(task):
    from .summary import _extract_speech_summary_source
    check = generation.request_checkpoint.get()
    task.bilibili_access = bilibili_access.capture(task.url)
    auto = task.learning.transcript_source == "auto"
    with ThreadPoolExecutor(2) as executor:
        probe = executor.submit(copy_context().run, platform, task) if auto else None
        video = executor.submit(copy_context().run, metadata, task)
        def prefer_platform():
            check()
            if not task.result and probe and probe.done() and not probe.exception() and complete_source(probe.result()):
                raise PlatformReady()
        try:
            with task.timing.stage("screen_queue", "等待画面识别", "source"):
                while not scan_slot.acquire(timeout=.15):
                    prefer_platform()
            try:
                prefer_platform()
                info, media = video.result()
                prefer_platform()
                tasks._set_summary_task(task, progress=10, message="正在检测画面字幕")
                if not task.learning.word_target:
                    task.timing.start("summary_model", "增量校对、翻译与总结")
                return scan(task, info, media, prefer_platform)
            finally:
                scan_slot.release()
        except PlatformReady:
            return probe.result()
        except Exception:
            check()
            if not auto or task.result:
                raise
            if probe and not probe.exception() and complete_source(probe.result()):
                return probe.result()
            if not task.learning.allow_speech:
                raise RuntimeError("未取得完整原语言字幕或可用画面字幕。请检查登录、调整字幕区域或选择原声转写。") from None
            return _extract_speech_summary_source(task, None)


class PlatformReady(Exception):
    pass
