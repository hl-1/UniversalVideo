from contextvars import copy_context
from backend.infrastructure import generation
from . import tasks, translation
from .paragraphs import paragraphs, prepare_reading
from .schemas import LearningResult, SummaryResult
from .subtitles import base_language
from .summary import _summary_source_label


def generate(task, language, source, config):
    check = generation.request_checkpoint.get()
    retry = bool(task.retry_result)
    if task.screen_result:
        data = task.screen_result
        task.screen_result = None
    elif task.retry_result:
        data = task.retry_result.bilingual.model_copy(deep=True)
        task.retry_result = None
        data.warnings = [w for w in data.warnings if "区间" in w or "语音补充" in w]
        if task.learning.reproof:
            data.proofread = True
            data.summary.clear()
            if data.cues:
                data.paragraphs = data.cues
                data.cues = []
            for row in data.paragraphs:
                if data.source != "hybrid":
                    row.original = row.raw_text or row.original
                row.translation = ""
                if data.source != "hybrid":
                    row.needs_review = False
    else:
        rows = paragraphs(task.transcript, task.precise)
        data = LearningResult(proofread=task.learning.proofread, source_language=language, source=source, audio_track_id=task.learning.audio_track_id,
            generate_summary=task.learning.generate_summary, paragraphs=rows,
            precise=task.precise and all(p.end and 0 <= p.start < p.end for p in rows))
    if task.learning.word_target and not data.cues and (not retry or task.learning.reproof):
        prepare_reading(data, task.learning.word_target)
    rows = data.paragraphs
    count = f" · {len(data.cues)} 条原始字幕" if data.cues else ""
    result = SummaryResult(**task.source_info, language=language, source=_summary_source_label(source),
                           transcript=task.transcript, bilingual=data, summary_markdown="")
    tasks._set_summary_task(task, result=result, progress=max(task.progress,65), message=f"已整理 {len(rows)} 段原文{count}")
    tasks._persist_task(task, "summary", force=True)
    chinese = base_language(language) == "zh"
    if language == "auto":
        data.warnings.append("无法可靠判断原语言，请核对原文，必要时指定语言重新生成。")
    if not config:
        data.warnings.append("文字模型不可用，已保留原文。配置后可重试。")
        return result
    draft = None
    if source in {"hybrid", "speech"} and data.generate_summary and not data.summary.get("original"):
        # Use an immutable copy so translation completions cannot race the summary input.
        draft = generation.model_executor.submit(copy_context().run, translation.summarize,
            config, language, [p.model_copy() for p in rows])
    if not chinese:
        pending = [p for p in rows if not p.translation]
        size = 5 if data.cues else 15
        batches = [pending[i:i+size] for i in range(0, len(pending), size)]

        def run(batch):
            return process_batch(config, rows, batch, data.proofread, check, data.cues)

        # Commit ordered windows so polling and cancellation can retain finished batches.
        for offset in range(0, len(batches), 2):
            answers = generation.bounded_map(run, batches[offset:offset+2], workers=2,
                executor=generation.model_executor, checkpoint=check)
            check()
            for answer in answers:
                apply_batch(rows, answer, data.cues)
            done = sum(bool(p.translation) for p in rows)
            data.stats["translated"] = done
            tasks._set_summary_task(task, progress=max(task.progress,65+23*done/len(rows)), message=f"已翻译 {done}/{len(rows)} 段{count}")
        if data.stats:
            data.stats["translated"] = sum(bool(p.translation) for p in rows)
        if any(not p.translation for p in rows):
            data.warnings.append("部分段落缺少译文，可重试补齐。")
    if data.generate_summary:
        try:
            tasks._set_summary_task(task, progress=90, message="正在生成原语言总结")
            if not data.summary.get("original"):
                data.summary["original"] = draft.result() if draft else translation.summarize(config, language, rows)
            check()
            if not chinese and not data.summary.get("translation"):
                tasks._set_summary_task(task, progress=96, message="正在翻译原语言总结")
                data.summary["translation"] = translation.complete(config,
                    "将以下总结忠实翻译为简体中文，保留 Markdown 标题、段落和列表，只返回译文。", data.summary["original"], translating=True)
        except Exception:
            check()
            data.warnings.append("总结未完整生成，可重试。")
    result.summary_markdown = "\n\n".join(data.summary.values())
    return result

def process_batch(config, rows, batch, proofread, check, cues=None):
    left, right = batch[0].id - 1, batch[-1].id
    context = [p.original for p in rows[max(0, left-1):left] + rows[right:right+1]]
    for _ in range(2):
        check()
        try:
            if cues:
                return translation.translate(config, batch, context, proofread=proofread, cues=cues)
            if proofread:
                return translation.translate(config, batch, context, proofread=True)
            return translation.translate(config, batch, context)
        except (ValueError, KeyError, TypeError):
            continue
        except Exception:
            check()
            break
    return {}


def apply_batch(rows, answer, cues=None):
    for key, value in answer.items():
        row = rows[key-1]
        if isinstance(value, tuple):
            row.raw_text = row.raw_text or row.original
            row.translation, corrected, review = value[:3]
            if corrected is not None:
                row.original = corrected
            if cues and len(value) > 4 and len(value[4]) == len(row.cue_ids):
                for identity, text in zip(row.cue_ids, value[4]):
                    cues[identity-1].translation = text
            row.topic_end = len(value) > 3 and value[3]
            row.needs_review = row.needs_review or review
        else:
            row.translation = value
