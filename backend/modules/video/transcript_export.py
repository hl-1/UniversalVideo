from .paragraphs import reading_groups


def markdown(result):
    data = result.bilingual
    lines = [f"# {result.title}", f"{result.language} · {result.source}", *data.warnings,
             result.summary_markdown, "## 双语文稿"]
    for index, group in enumerate(reading_groups(data), 1):
        label = str(index)
        if (data.precise or data.source == "hybrid") and all(p.end is not None for p in group):
            label += f" | {group[0].start:.2f} – {group[-1].end:.2f} s"
        if any(p.needs_review for p in group):
            label += " · 请核对原声"
        lines.extend([f"### {label}", " ".join(p.original for p in group), "".join(p.translation for p in group)])
    return "\n\n".join(filter(None, lines)) + "\n"
