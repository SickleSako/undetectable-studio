import re
import statistics


def statistics_for(text):
    words = re.findall(r"\b\w+\b", text.casefold())
    lengths = [len(s.split()) for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]
    mean = statistics.mean(lengths) if lengths else 0
    var = statistics.pvariance(lengths) if lengths else 0
    return dict(
        words=len(words),
        sentences=len(lengths),
        avg_sentence_length=mean,
        sentence_length_variance=var,
        burstiness=var**0.5 / mean if mean else 0,
        type_token_ratio=len(set(words)) / max(1, len(words)),
        blocks=dict(
            paragraphs=sum(bool(x.strip()) for x in re.split(r"\n\s*\n", text)),
            headings=len(re.findall(r"(?m)^#{1,6}\s+", text)),
            list_items=len(re.findall(r"(?m)^\s*(?:[-*•]|\d+\.)\s+", text)),
        ),
    )


def insufficient(status="insufficient_text", reason=None):
    return dict(
        status=status,
        reason=reason,
        verdict=None,
        probs=dict(human=None, ai=None, ai_edited=None),
        sentences=[],
        flagged_fraction=None,
    )
