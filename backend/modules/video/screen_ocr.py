"""Bounded, timestamp-ordered recognition of burned-in captions."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import re
import subprocess
import threading

from backend.core import paths
from backend.infrastructure.runtime import executable_name
from .schemas import SubtitleSegment
from .subtitles import _format_timestamp

FPS = 4
WIDTH, HEIGHT = 960, 540
pool = ThreadPoolExecutor(2, thread_name_prefix="subtitle-ocr")
local = threading.local()


def region(options):
    if options.subtitle_region == "custom":
        return options.crop_top, options.crop_bottom
    return (72 if options.subtitle_region == "bottom" else 55), 100


def recognize(frame, language, retry=True):
    from rapidocr_onnxruntime import RapidOCR
    if not hasattr(local, "engine"):
        local.engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1,
                                det_limit_type="max", det_limit_side_len=960, use_cls=False)
    boxes, _ = local.engine(frame)
    lines, scores = [], []
    for box, text, score in boxes or []:
        text = " ".join(text.split())
        if score < .68 or len(text) < 2:
            continue
        if language == "en" and not re.search("[a-zA-Z0-9]", text):
            continue
        if max(x for x, _ in box) < WIDTH * .23 or min(x for x, _ in box) > WIDTH * .77:
            continue
        lines.append(text)
        scores.append(float(score))
    result = " ".join(lines), min(scores, default=0)
    if retry and lines and result[1] < .85:
        import cv2
        contrast = cv2.equalizeHist(frame)
        alternate = recognize(contrast, language, False)
        if alternate[1] > result[1]:
            return alternate
    return result


def decode(source, options, check, feed=None):
    """FFmpeg only sees a local staging file or bytes from the guarded downloader."""
    import numpy as np
    top, bottom = region(options)
    height = int(HEIGHT * (bottom-top) / 100) // 2 * 2
    filters = f"fps={FPS},scale={WIDTH}:{HEIGHT},crop=iw:{height}:0:{HEIGHT*top//100}"
    command = [str(paths.FFMPEG_DIR / executable_name("ffmpeg")), "-nostdin", "-v", "error",
               "-protocol_whitelist", "file,pipe", "-threads", "2", "-i", "pipe:0" if feed else str(source),
               "-vf", filters, "-an", "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"]
    proc = subprocess.Popen(command, stdin=subprocess.PIPE if feed else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    stop = threading.Event()
    def guard():
        while not stop.wait(.3):
            try:
                check()
            except Exception:
                proc.kill()
                return

    def pump():
        try:
            with proc.stdin:
                for chunk in feed():
                    if stop.is_set():
                        break
                    proc.stdin.write(chunk)
        except (OSError, RuntimeError):
            pass

    threads = [threading.Thread(target=guard, daemon=True)]
    if feed:
        threads.append(threading.Thread(target=pump, daemon=True))
    for thread in threads:
        thread.start()
    try:
        size = WIDTH * height
        while True:
            check()
            buf = proc.stdout.read(size)
            if not buf:
                break
            if len(buf) != size:
                raise RuntimeError("视频解码中断。")
            yield np.frombuffer(buf, dtype=np.uint8).reshape(height, WIDTH)
        if proc.wait(timeout=10):
            raise RuntimeError("画面解码失败。")
    finally:
        stop.set()
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdout.close()
        for thread in threads:
            thread.join(timeout=2)


def caption_strip(frame):
    """Isolate a centered, light caption panel without tracking the animation behind it."""
    import cv2
    h, w = frame.shape
    mask = cv2.threshold(frame, 232, 255, cv2.THRESH_BINARY)[1]
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:6]:
        x, y, width, height = cv2.boundingRect(contour)
        if (width >= w * .15 and width > height * 2 and 26 <= height < h * .92
                and abs(x + width / 2 - w / 2) < w * .16
                and cv2.contourArea(contour) > .88 * width * height):
            panel = frame[y:y+height, x:x+width]
            if cv2.countNonZero(cv2.inRange(panel, 0, 155)) > 45:
                return cv2.copyMakeBorder(panel, 5, 5, x, w-x-width, cv2.BORDER_CONSTANT, value=255)
    return None


def ordered(frames, language, check, stats, *, fast=False):
    import cv2
    pending = deque()
    last = None
    last_panel = False
    def take():
        at, future = pending.popleft()
        while True:
            check()
            try:
                return at, future.result(timeout=.25)
            except TimeoutError:
                if future.done():
                    return at, future.result()
    try:
        for index, frame in enumerate(frames):
            check()
            stats["frames"] = index+1
            panel = caption_strip(frame)
            is_panel = panel is not None
            if is_panel:
                frame = panel
                stats["panel_frames"] = stats.get("panel_frames", 0) + 1
            elif fast and index % FPS and not last_panel:
                stats["skipped"] += 1
                continue
            edges = cv2.Canny(cv2.resize(frame, (480, 96)), 80, 180)
            diff = cv2.absdiff(edges, last) if last is not None else None
            if diff is not None and last_panel == is_panel and index % (FPS*(12 if is_panel else 2)) and max(cv2.countNonZero(b) for b in
                    (diff[y:y+12] for y in range(0,96,12))) < 90:
                stats["skipped"] += 1
                continue
            last, last_panel = edges, is_panel
            stats["calls"] += 1
            pending.append((index/FPS, pool.submit(recognize, frame, language)))
            if len(pending) >= 4:
                yield take()
        while pending:
            yield take()
    finally:
        for _, future in pending:
            future.cancel()


def cues(samples, stats):
    start, text, score = 0, "", 0
    def cue(end):
        return SubtitleSegment(start=start, end=end, timestamp=_format_timestamp(start), text=text)
    for at, (value, confidence) in samples:
        if text and value.replace(" ", "") == text.replace(" ", ""):
            if confidence > score:
                text, score = value, confidence
            continue
        if text:
            if score < .85:
                stats["uncertain"] += 1
            yield cue(at)
        start, text, score = at, value, confidence
    if text:
        if score < .85:
            stats["uncertain"] += 1
        yield cue(stats["frames"]/FPS)
