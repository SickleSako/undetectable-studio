"""Deterministic lexical checks. No detector, model files or network required."""

from collections import Counter
from math import sqrt
import re


_WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)?")
_STOP = set("""
a an the and or but of to in for with on from as at by is are was were be being been
has have had do does did will would can could should may might shall this that these those
it its i we you he she they my our your his her their them us who which what when where
how than then so also there here into about over through up out some all each
""".split())
_NEG = re.compile(
    r"\b(?:not(?!\s+only\b)|never|cannot|\w+n['’]t|without|neither|no(?:\s+longer)?|"
    r"fail(?:s|ed|ing)?\s+to|lack(?:s|ed|ing)?(?:\s+of)?)\b", re.I
)
_ENTITY = re.compile(
    r"\b(?:(?i:table|fig(?:ure)?\.?|equation|appendix|section)\s+(?:\d+(?:\.\d+)*[a-zA-Z]?|[A-Z])"
    r"|[A-Z]{2,}\d*(?:[-‐‑][A-Z0-9]+)*"
    r"|[A-Z][a-z]+(?:[-'][A-Z]?[a-z]+)*(?:(?:\s+v\.)?\s+[A-Z][a-z]+)*)\b"
)
_TELL = re.compile(
    r"\b(?:delv(?:e[ds]?|ing)|tapestr(?:y|ies)|underscor(?:e[ds]?|ing)|testament|pivotal|"
    r"multifaceted|realms?|embark|foster|harness|leverag(?:e[ds]?|ing)|intricate|paramount|"
    r"holistic|ever[- ]evolving|in today['’]s fast-paced|it is important to note|it is worth noting)\b",
    re.I,
)
_PAIR = re.compile(r"\bnot only\b[^.!?]*?\bbut also\b", re.I)


def _stem(word):
    if len(word) > 5 and word.endswith("ies"):
        return word[:-3] + "y"
    for suffix in ("ing", "ed", "s"):
        if len(word) > len(suffix) + 3 and word.endswith(suffix) and not word.endswith("ss"):
            return word[:-len(suffix)]
    return word


def _features(text):
    words = _WORD.findall(text.casefold())
    content = [_stem(w) for w in words if w not in _STOP]
    chars = " ".join(words)
    return content, Counter(chars[i:i + 3] for i in range(len(chars) - 2))


def _dice(left, right):
    a, b = Counter(left), Counter(right)
    return 2 * (a & b).total() / max(1, a.total() + b.total())


def _meaning(source, candidate):
    if source == candidate:
        return 1.0
    a, x = _features(source)
    b, y = _features(candidate)
    norm = sqrt(sum(n*n for n in x.values()) * sum(n*n for n in y.values()))
    cosine = sum(n*y[t] for t, n in x.items()) / norm if norm else 0
    overlap = _dice(a, b)
    pairs = _dice(zip(a, a[1:]), zip(b, b[1:])) if min(len(a), len(b)) > 1 else overlap
    # Reward shared vocabulary even when clauses move. Penalize severe length loss in either direction.
    coverage = min(len(a), len(b)) / max(1, len(a), len(b))
    score = (0.52 * overlap + 0.13 * pairs + 0.35 * cosine) ** 0.75
    return round(min(1.0, score * min(1, coverage / 0.65)), 4)


def _entities(source):
    found = {}
    for m in _ENTITY.finditer(source):
        name = m[0]
        start = m.start()
        if " " in name and name.split()[0].lower() in _STOP:
            name = name.split(" ", 1)[1]
        elif " " not in name and not name.isupper():
            if not start or re.search(r"(?:[.!?]\s+|\n[ \t]*)\Z", source[max(0, start-5):start]):
                continue
        found[name] = None
    return found


def _flips(source, candidate):
    # Normalize explicit negative synonyms and exclude the additive "not only" idiom.
    def markers(text, other):
        if re.search(r"\b(?:poor|bad)\b", other, re.I):
            text = re.sub(r"\bnot (?:very )?good\b", "poor", text, flags=re.I)
        return _NEG.findall(text)
    a, b = markers(source, candidate), markers(candidate, source)
    if len(a) == len(b):
        return []
    if len(source.split()) > 150 and abs(len(a) - len(b)) == 1:
        return []
    return ["dropped negation" if len(a) > len(b) else "added negation"]


def evaluate_candidate(source: str, candidate: str, options: dict | None = None) -> dict:
    opts = options or {}
    safe = opts.get("assignment_safe", False)
    minimum = float(opts.get("min_meaning_score", 0.45 if safe else 0.36))
    if not 0 <= minimum <= 1:
        raise ValueError("min_meaning_score must be between 0 and 1")
    score = _meaning(source, candidate)
    flips = _flips(source, candidate)
    entities = _entities(source)
    missing = [name for name in entities if not re.search(r"\b" + re.escape(name) + r"\b", candidate)]
    tells = [s.casefold() for s in _TELL.findall(candidate)]
    dashes = candidate.count("—")
    if dashes > source.count("—") or (dashes >= 2 and len(candidate.split()) <= 150):
        tells.append("em_dash_spam")
    pairs = len(_PAIR.findall(candidate))
    if pairs >= 2:
        tells.extend(["not only ... but also"] * pairs)
    reasons = []
    if score < minimum:
        reasons.append("meaning_drift")
    if flips and (safe or score < 0.60):
        reasons.append("polarity_flip")
    if safe and missing:
        reasons.append("missing_entities")
    rejected = bool(reasons)
    if missing and not safe:
        reasons.append("missing_entities")
    if len(tells) >= 2:
        reasons.append("ai_tells")
    return dict(
        meaning_score=score, polarity_ok=not flips, polarity_flips=flips,
        missing_entities=missing, entity_retention=1 - len(missing) / max(1, len(entities)),
        ai_tells=tells, ai_tell_count=len(tells),
        verdict="reject" if rejected else "warn" if reasons else "approve", reasons=reasons,
    )
