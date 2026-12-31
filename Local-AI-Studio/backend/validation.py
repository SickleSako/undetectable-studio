"""Protected spans and bounded word allocation shared by all rewrite paths."""

from collections import Counter
from dataclasses import dataclass
import re

NUMBER = re.compile(
    r"(?<!\d)[+\-−]?(?:(?:USD|GBP|EUR|CAD|AUD|INR|[$€£¥₹])\s*)?"
    r"(?:\d{1,3}(?:,\d{3})+|\d+|(?=\.\d))(?:\.\d+)?(?:[eE][+-]?\d+)?"
    r"(?:[ \t]*(?:%|‰|°[FC]|(?:percent(?:age points?)?|dollars?|euros?|pounds?|USD|EUR|GBP|CAD|AUD|INR|"
    r"kg|mg|g|mcg|µg|lbs?|oz|tons?|tonnes?|km/h|mph|m/s|km|cm|mm|m|mi|ft|inches|yards?|miles?|meters?|"
    r"ml|l|liters?|gal|hrs?|hours?|minutes?|seconds?|ms|kwh|kw|mw|w|ghz|mhz|hz|kb|mb|gb|tb|million|billion|trillion)\b))?",
    re.I,
)
QUOTE = re.compile(r"""["][^"\n]+["]|“[^”\n]+”|‘[^’\n]+’|(?<!\w)'[^'\n]+'(?!\w)""")
CITE = re.compile(
    r"\[[\d,; –-]+\]|\([^()\n]*(?:\b\d{4}[a-z]?|n\.d\.|[A-Z][\w'-]+(?: et al\.)?,? \d+)[^()\n]*\)"
)
URL = re.compile(r"(?:https?://|www\.)[^\s<>\"“”]+(?<![.,;:!?)])", re.I)


STATISTIC = re.compile(
    r"\b(?:p|r|t|F|SD|N|SE|M|χ²)(?:\s*\(\s*\d+(?:\s*,\s*\d+)*\s*\))?"
    r"\s*(?:[<>]=?|[=≤≥≈])\s*[+−-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?", re.I
)
REFERENCE = re.compile(
    r"\b(?:Table|Figure|Fig\.|Equation|Appendix|Section)\s+(?:\d+(?:\.\d+)*[a-z]?|[A-Z])\b", re.I
)
MATH = re.compile(r"(?<!\\)\$(?!\s)(?:\\.|[^$\n\\])+(?<!\s)\$")
CODE = re.compile(r"\x60[^\x60\n]+\x60")
_PROMPT = re.compile(r"^(?:question|q|part|prompt)\s*(?:\d+|[a-z])(?:[.):\-]|\s*$)", re.I)
_MONTH = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
_HEADER = re.compile(
    r"^(?:(?-i:[A-Z]{2,8})[- ]?\d{2,4}[A-Z]?\b.*|(?:Professor|Prof\.?|Dr\.?|Instructor)\s*:?\s+.+"
    r"|Word\s+Count\s*:\s*[\d,]+(?:\s+words)?|(?:Date\s*:\s*)?(?:\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}"
    rf"|(?:{_MONTH}\s+\d{{1,2}}|\d{{1,2}}\s+{_MONTH}),?\s+\d{{4}}))$", re.I
)


def is_assignment_protected_block(text: str, index: int = 0) -> bool:
    line = text.strip().lstrip("#* \t").rstrip("* ")
    return bool(_PROMPT.match(line) or (index < 5 and _HEADER.fullmatch(line)))


def patterns(options):
    if options.get("assignment_safe"):
        yield "statistics", STATISTIC
        yield "references", REFERENCE
        yield "math", MATH
        yield "code", CODE
    yield "numbers", NUMBER
    yield "urls", URL
    if options.get("preserve_quotes", True):
        yield "quotes", QUOTE
    if options.get("preserve_citations", True):
        yield "citations", CITE
    terms = options.get("locked_terms") or []
    if not isinstance(terms, list) or any(not isinstance(t, str) or not t.strip() for t in terms):
        raise ValueError("locked_terms must contain nonempty strings")
    for t in dict.fromkeys(terms):
        yield "locked_terms", re.compile(re.escape(t))


def differences(source, output, options=None):
    diff = {}
    for name, rx in patterns(options or {}):
        a, b = (Counter(m[0] for m in rx.finditer(s)) for s in (source, output))
        for key, values in (("missing_", a - b), ("added_", b - a)):
            if values:
                diff.setdefault(key + name, []).extend(values.elements())
    return diff


def mask(text, options):
    intervals = []
    for start, end in sorted(m.span() for _, rx in patterns(options) for m in rx.finditer(text)):
        if intervals and start < intervals[-1][1]:
            intervals[-1][1] = max(end, intervals[-1][1])
        else:
            intervals.append([start, end])
    mapping = {}
    prefix = "LOCK"
    while prefix in text:
        prefix = "X" + prefix
    for i, (a, b) in reversed(list(enumerate(intervals, 1))):
        key = f"{prefix}{i}Z"
        mapping[key] = text[a:b]
        text = text[:a] + key + text[b:]
    return text, mapping


def restore(text, mapping):
    missing = [key for key in mapping if text.count(key) != 1]
    for key, value in mapping.items():
        text = text.replace(key, value)
    if re.search(r"X*LOCK\d+Z", text):
        missing.append("unknown_placeholder")
    return text, missing


@dataclass(frozen=True)
class Budget:
    low: int = 0
    high: int | None = None
    target: int | None = None

    @classmethod
    def parse(cls, req):
        mode = req.get("word_count_mode", "flexible")
        if mode not in ("range", "exact", "flexible") or req.get("count_scope", "all") not in (
            "all",
            "body_only",
        ):
            raise ValueError("Invalid word_count_mode or count_scope")
        lo, hi, t = (req.get(k) for k in ("min_words", "max_words", "target_words"))
        if any(v is not None and (type(v) != int or v < 0) for v in (lo, hi, t)):
            raise ValueError("Word limits must be nonnegative integers")
        if mode == "range" and lo is None and hi is None:
            raise ValueError("range requires min_words or max_words")
        if mode == "exact" and not t:
            raise ValueError("exact requires target_words")
        if (hi is not None and hi < (lo or 0)) or (
            t is not None and (t < (lo or 0) or (hi is not None and t > hi))
        ):
            raise ValueError("Conflicting word limits")
        return cls(t, t, t) if mode == "exact" else cls(lo or 0, hi, t)

    def issues(self, n):
        if n < self.low:
            return [f"min_words: {n} < {self.low}"]
        if self.high is not None and n > self.high:
            return [f"max_words: {n} > {self.high}"]
        return []

    def allocate(self, sizes, fixed=0, floors=None):
        """Reserve structural and protected words first. Cumulative rounding conserves totals."""
        floors = floors or [0] * len(sizes)
        reserved = fixed + sum(floors)
        if self.high is not None and self.high < reserved:
            raise ValueError(f"max_words {self.high} cannot fit {reserved} fixed and protected words")
        weights = [max(1, n - f) for n, f in zip(sizes, floors)]
        total = sum(weights) or 1

        def share(n):
            if n is None:
                return [None] * len(sizes)
            left = max(0, n - reserved)
            pos = 0
            out = []
            for w, f in zip(weights, floors):
                out.append(f + round(left * (pos + w) / total) - round(left * pos / total))
                pos += w
            return out

        lows = share(self.low) if self.low else [0] * len(sizes)
        return [Budget(*limits) for limits in zip(lows, share(self.high), share(self.target))]
