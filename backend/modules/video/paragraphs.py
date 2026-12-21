import re
from .schemas import Paragraph
from .subtitles import base_language


def spoken_language(detected, segments, requested):
    if requested != "auto":
        return requested
    if detected:
        tag = base_language(detected)
        return {"english": "en", "chinese": "zh", "japanese": "ja", "korean": "ko"}.get(tag, tag)
    sample = " ".join(s.text for s in segments[:50])[:4000]
    if re.search("[ぁ-ヿ]", sample):
        return "ja"
    if re.search("[가-힣]", sample):
        return "ko"
    if len(re.findall("[一-鿿]", sample)) > len(sample) * .55:
        return "zh"
    if len(set(re.findall(r"\b(?:the|is|to|and|you|are|of|we|what|in|it|i|my|was|a|this|how|your|do|can|hello|good)\b", sample.lower()))) >= 2:
        return "en"
    return "auto"


def paragraphs(segments, precise):
    result = []
    previous = None
    for segment in sorted(segments, key=lambda s: s.start):
        text = " ".join(segment.text.split())
        if not text:
            continue
        if previous and previous.end and previous.end > segment.start and text.startswith(previous.text + " "):
            text = text[len(previous.text):].strip()
        if previous and previous.start == segment.start and previous.text == segment.text:
            continue
        previous = segment
        # A text-only ASR response has no sentence boundaries on the timeline.
        if not precise:
            text = re.sub(r"([.!?])(?=[A-Z])", r"\1 ", text)
        parts = [text] if precise else re.split(r"(?<=[.!?])\s+|(?<=[。！？])", text)
        for part in filter(None, parts):
            last = result[-1] if result else None
            if (precise and last and last.end and segment.end and segment.start - last.end < 1.5
                    and segment.end - last.start <= 30 and len(last.original.split()) + len(part.split()) <= 80
                    and len(last.original) + len(part) < 500 and not part.startswith(("- ", "—"))
                    and not re.search(r'[.!?。！？]["”]?$', last.original)):
                last.original += " " + part
                last.end = max(last.end, segment.end)
            else:
                result.append(Paragraph(id=len(result)+1, original=part, start=segment.start,
                                        end=segment.end if precise else None))
    if not result:
        raise RuntimeError("没有可用的原文。")
    return result


def reading_groups(data):
    """Keep raw cues for SRT and build natural reading paragraphs for Markdown."""
    if data.cues:
        for row in data.paragraphs:
            yield [row]
        return
    group = []
    for row in data.paragraphs:
        if group:
            last = group[-1]
            pause = row.start-last.end if last.end is not None else 0
            text = " ".join(p.original for p in [*group, row])
            size = len(text.split())
            if (len(group) >= 8 or pause >= 3 or last.topic_end or size > 100 or len(text) > 600
                    or (row.end is not None and row.end-group[0].start > 45)
                    or (last.end is None) != (row.end is None)
                    or (len(group) >= 4 and not last.original.endswith(("?", "？"))
                        and (pause >= 1.2 or size > 75 or len(group) >= 6))):
                yield group
                group = []
        group.append(row)
    if group:
        yield group


def word_count(text):
    # Approximate word equivalents for languages without whitespace.
    return max(1, len(text.split()), (len(re.findall(r"[\u3040-\u30ff\u3400-\u9fff]", text))+1)//2)


def boundaries(rows, target):
    """Minimize the total break cost, keeping each source cue intact."""
    weights = [word_count(row.original) for row in rows]
    cost = [0.]
    back = [0]
    for stop, row in enumerate(rows, 1):
        pause = (stop < len(rows) and row.end is not None and rows[stop].end is not None
                 and rows[stop].start-row.end >= 3)
        ending = row.original.rstrip(' "”’')
        penalty = 0 if ending.endswith((".", "!", "。", "！")) else .35
        if ending.endswith(("?", "？")):
            penalty += .35
        if pause or row.topic_end:
            penalty -= .14
        best, start, size = float("inf"), stop-1, 0
        for left in range(stop-1, -1, -1):
            size += weights[left]
            if size > target*1.45 and left < stop-1:
                break
            value = cost[left]+((size-target)/target)**2+penalty+(.8 if size < 45 else 0)
            if value <= best:
                best, start = value, left
        cost.append(best)
        back.append(start)
    ranges = []
    stop = len(rows)
    while stop:
        ranges.append((back[stop], stop))
        stop = back[stop]
    return reversed(ranges)


def prepare_reading(data, target):
    data.word_target = target
    data.cues = data.paragraphs
    data.paragraphs = []
    for index, (start, stop) in enumerate(boundaries(data.cues, target), 1):
        group = data.cues[start:stop]
        first, last = group[0], group[-1]
        # Only the two outer anchors are needed for playing a whole paragraph.
        timed = first.end is not None and last.end is not None and last.end > first.start
        data.paragraphs.append(Paragraph(id=index, start=first.start, end=last.end if timed else None,
            original=" ".join(p.original for p in group),
            raw_text=" ".join(p.raw_text or p.original for p in group),
            cue_ids=[p.id for p in group], needs_review=any(p.needs_review for p in group)))
    data.stats.update(cue_count=len(data.cues), paragraph_count=len(data.paragraphs), translated=0)
