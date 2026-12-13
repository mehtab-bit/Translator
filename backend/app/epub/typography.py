"""Deterministic, idempotent typography applied when an export is built.

Stored text is never modified, so early and final exports follow the same rules
and running the pass twice produces identical output. The rules are deliberately
conservative: they touch ASCII punctuation, casing and spacing only, so
untranslated CJK text passes through unchanged apart from whitespace.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

DEFAULT_HEADING_FORMAT = "Chapter {n}: {title}"

# Small words that stay lowercase inside a title-cased heading.
SMALL_WORDS = frozenset(
    "a an and as at but by for from in into nor of on onto or over per the to up via with".split()
)

# Sentence-initial capitalisation must not fire after these.
ABBREVIATIONS = frozenset(
    """mr mrs ms dr prof sr jr st vs etc no vol ch p pp fig al approx dept
    gen col capt lt sgt rev hon messrs mmes""".split()
)

# Private-use sentinels wrap glossary terms and inline markers while the rules
# run, so a protected name is never recased and `[[i:1]]` markers are not
# mistaken for text.
_PUA = "\ue000"
_MASK_RE = re.compile(rf"{_PUA}(\d+){_PUA}")
_PUA_MARKER = "\ue001"
_MARKER_MASK_RE = re.compile(rf"{_PUA_MARKER}(\d+){_PUA_MARKER}")
_INLINE_MARKER_RE = re.compile(r"\[\[/?(?:i|b|fn):\d+\]\]")
# Code-like strings typography must never touch.
_URL_RE = re.compile(r"(?:https?://|www\.)\S+|\b[\w.+-]+@[\w-]+\.[\w.-]+\b")

_DOUBLE_OPEN = "“"
_DOUBLE_CLOSE = "”"
_SINGLE_OPEN = "‘"
_SINGLE_CLOSE = "’"

_SPACE_BEFORE_PUNCT = re.compile(r"[ \t]+([,.;:!?%)\]}”’])")
_SPACE_AFTER_OPEN = re.compile(r"([(\[{“‘])[ \t]+")
_SPACES = re.compile(r"[ \t\u00a0\u3000]+")
# US convention: periods and commas belong inside the closing quote.
_CLOSING_QUOTE_PUNCT = re.compile(r"([”’])[ \t]*([.,])")


@dataclass(frozen=True)
class Heading:
    """A parsed chapter heading."""

    number: int | None
    title: str


_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_CN_NUMERAL = "[0-9零〇一二三四五六七八九十百千两]+"

_HEADING_CN_RE = re.compile(
    rf"^第\s*(?P<num>{_CN_NUMERAL})\s*[章节回话卷幕集部話節編]"
    r"[\s:：.、,，\-—]*(?P<title>.*)$"
)
_HEADING_EN_RE = re.compile(
    r"^(?:chapter|ch\.?)\s*(?P<num>[0-9]+)[\s.:：\-—]*(?P<title>.*)$",
    re.IGNORECASE,
)
_EN_SPECIALS = {
    "prologue": "Prologue",
    "epilogue": "Epilogue",
    "afterword": "Afterword",
    "interlude": "Interlude",
    "side story": "Side Story",
    "extra": "Side Story",
}
_SPECIAL_HEADINGS = {
    "序": "Prologue",
    "序章": "Prologue",
    "序言": "Prologue",
    "序幕": "Prologue",
    "楔子": "Prologue",
    "引子": "Prologue",
    "尾声": "Epilogue",
    "终章": "Epilogue",
    "尾章": "Epilogue",
    "后记": "Afterword",
    "後記": "Afterword",
}
_SIDE_STORY = re.compile(r"^番外(?P<rest>.*)$")
_NUM_WORDS = (
    "one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|"
    "fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|"
    "fifty|sixty|seventy|eighty|ninety|hundred|first|second|third|fourth|fifth|"
    "sixth|seventh|eighth|ninth|tenth"
)
_LEADING_CHAPTER_RE = re.compile(
    rf"^(?:chapter|ch\.?)\s*(?:[0-9]+|(?:{_NUM_WORDS})(?:[\s-]+(?:{_NUM_WORDS}))*)"
    r"[\s.:：\-—]*",
    re.IGNORECASE,
)


def _cn_number(text: str) -> int | None:
    """Parse a Chinese numeral (``十二``, ``一百零五``) into an integer."""
    total = 0
    section = 0
    number = 0
    saw_digit = False
    for ch in text:
        if ch.isdigit():
            number = number * 10 + int(ch)
            saw_digit = True
        elif ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
            saw_digit = True
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if number == 0:
                number = 1
            section += number * unit
            number = 0
            saw_digit = True
        else:
            return None
    if not saw_digit:
        return None
    return section + number


def parse_chapter_heading(text: str) -> Heading | None:
    """Recognise ``第12章 破阵`` / ``Chapter 12: Breaking the Formation``."""
    stripped = (text or "").strip()
    if not stripped or len(stripped) > 120:
        return None

    side = _SIDE_STORY.match(stripped)
    if side:
        rest = side.group("rest").strip(" :：-—")
        title = "Side Story" + (f": {rest}" if rest else "")
        return Heading(None, title)

    for label in sorted(_SPECIAL_HEADINGS, key=len, reverse=True):
        if stripped.startswith(label):
            rest = stripped[len(label):].strip(" :：.-—")
            return Heading(None, f"{_SPECIAL_HEADINGS[label]}: {rest}" if rest else _SPECIAL_HEADINGS[label])

    m = _HEADING_EN_RE.match(stripped)
    if m:
        return Heading(int(m.group("num")), m.group("title").strip(" :：-—"))

    lowered = stripped.lower()
    for label, english in _EN_SPECIALS.items():
        if lowered == label:
            return Heading(None, english)
        if lowered.startswith(label + ":") or lowered.startswith(label + " "):
            rest = stripped[len(label):].strip(" :：-—")
            return Heading(None, f"{english}: {rest}" if rest else english)

    m = _HEADING_CN_RE.match(stripped)
    if m:
        return Heading(_cn_number(m.group("num")), m.group("title").strip(" :：-—"))
    return None


def _case_word(word: str, first: bool, last: bool) -> str:
    m = re.match(r"^(\W*)(.*?)(\W*)$", word, re.UNICODE)
    if not m:
        return word
    lead, core, trail = m.groups()
    if not core:
        return word
    if re.search(r"\d", core) or _MASK_RE.search(core):
        return word  # numbers and protected glossary terms keep their casing
    if not (first or last) and core.lower() in SMALL_WORDS:
        # Only *add* capitals: an author's capitalised small word is kept.
        return word if not core.islower() else f"{lead}{core}{trail}"
    if len(core) > 1 and core.isupper():
        return word  # acronyms (NASA, RPG)
    if any(ch.isupper() for ch in core[1:]):
        return word  # internal capitals (iPhone, McDonald)
    return f"{lead}{core[0].upper()}{core[1:].lower()}{trail}"


def title_case(text: str) -> str:
    """Title-case a heading while keeping small words and acronyms intact."""
    if not text:
        return text
    words = text.split(" ")
    last = len(words) - 1
    return " ".join(
        _case_word(word, index == 0, index == last) for index, word in enumerate(words)
    )


def format_chapter_title(
    number: int | None,
    title: str | None,
    pattern: str = DEFAULT_HEADING_FORMAT,
) -> str:
    """Render ``Chapter 12: Breaking the Formation`` from a translated title."""
    raw = (title or "").strip()
    parsed = parse_chapter_heading(raw)
    if parsed is not None:
        raw = parsed.title
        if parsed.number is None:
            # Prologue / Epilogue / Side Story: no chapter number.
            return title_case(raw) or "Chapter"
        number = parsed.number
    else:
        raw = _LEADING_CHAPTER_RE.sub("", raw)
    raw = raw.strip(" :：-—")

    if number is None:
        return title_case(raw) or "Chapter"

    try:
        rendered = pattern.format(n=number, title=raw)
    except (KeyError, IndexError, ValueError):
        rendered = DEFAULT_HEADING_FORMAT.format(n=number, title=raw)
    if not raw:
        rendered = re.sub(r"[\s:：\-—]*\{title\}", "", pattern)
        try:
            rendered = rendered.format(n=number)
        except (KeyError, IndexError, ValueError):
            rendered = f"Chapter {number}"
    return title_case(re.sub(r"\s+", " ", rendered).strip(" :：-—"))


def _mask_terms(text: str, terms: tuple[str, ...]) -> tuple[str, list[str]]:
    if not terms:
        return text, []
    saved: list[str] = []
    out = text
    for term in sorted({t for t in terms if t}, key=len, reverse=True):
        left = r"(?<![A-Za-z])" if re.match(r"[A-Za-z]", term) else ""
        right = r"(?![A-Za-z])" if re.search(r"[A-Za-z]$", term) else ""
        pattern = re.compile(left + re.escape(term) + right, re.IGNORECASE)

        def _swap(match: re.Match[str]) -> str:
            # Glossary casing is authoritative: keep the term, not the match.
            saved.append(term)
            return f"{_PUA}{len(saved) - 1}{_PUA}"

        out = pattern.sub(_swap, out)
    return out, saved


def _mask_markers(text: str) -> tuple[str, list[str]]:
    """Hide inline markers, URLs and e-mail addresses: they are not prose."""
    saved: list[str] = []

    def _swap(match: re.Match[str]) -> str:
        saved.append(match.group(0))
        return f"{_PUA_MARKER}{len(saved) - 1}{_PUA_MARKER}"

    text = _INLINE_MARKER_RE.sub(_swap, text)
    return _URL_RE.sub(_swap, text), saved


def _unmask(text: str, saved: list[str]) -> str:
    if not saved:
        return text

    def _restore(match: re.Match[str]) -> str:
        index = int(match.group(1))
        return saved[index] if 0 <= index < len(saved) else ""

    return _MASK_RE.sub(_restore, text)


def _unmask_markers(text: str, saved: list[str]) -> str:
    if not saved:
        return text

    def _restore(match: re.Match[str]) -> str:
        index = int(match.group(1))
        return saved[index] if 0 <= index < len(saved) else ""

    return _MARKER_MASK_RE.sub(_restore, text)


def _normalize_spacing(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for line in text.split("\n"):
        line = _SPACES.sub(" ", line).strip()
        line = _SPACE_BEFORE_PUNCT.sub(r"\1", line)
        line = _SPACE_AFTER_OPEN.sub(r"\1", line)
        lines.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _normalize_ellipsis_and_dashes(text: str) -> str:
    text = re.sub(r"\.{3,}", "…", text)
    text = re.sub(r"…{2,}", "…", text)
    text = re.sub(r"-{2,}", "—", text)
    text = re.sub(r"—{2,}", "—", text)
    text = re.sub(r"\s+—\s+", " — ", text)
    return text


def _smart_quotes(text: str) -> str:
    """Convert straight quotes to curly ones, honouring nesting and apostrophes."""
    out: list[str] = []
    in_double = False
    in_single = False
    length = len(text)
    for index, ch in enumerate(text):
        prev = text[index - 1] if index else ""
        if ch == '"':
            if prev.isdigit():
                out.append(ch)  # inches: 5" tall
            elif in_double:
                out.append(_DOUBLE_CLOSE)
                in_double = False
            else:
                out.append(_DOUBLE_OPEN)
                in_double = True
            continue
        if ch == "'":
            nxt = text[index + 1] if index + 1 < length else ""
            if prev.isdigit() and nxt.isdigit():
                out.append(ch)  # feet/inches: 5'6"
            elif prev.isalnum() and (nxt.isalnum() or nxt == ""):
                out.append(_SINGLE_CLOSE)  # apostrophe: don't, the boys'
            elif in_single:
                out.append(_SINGLE_CLOSE)
                in_single = False
            else:
                out.append(_SINGLE_OPEN)
                in_single = True
            continue
        if ch == _DOUBLE_OPEN:
            in_double = True
        elif ch == _DOUBLE_CLOSE:
            in_double = False
        elif ch == _SINGLE_OPEN:
            in_single = True
        elif ch == _SINGLE_CLOSE:
            in_single = False
        out.append(ch)
    return "".join(out)


SPEECH_TAGS = frozenset(
    """said asked replied answered whispered murmured muttered shouted yelled cried called
    added continued began started explained insisted repeated offered suggested admitted
    agreed argued demanded observed ordered pleaded protested responded stammered stated
    told warned wondered laughed sighed growled snapped thought""".split()
)


def _following_is_speech_tag(text: str, index: int) -> bool:
    """Look past a closing quote for ``she said`` / ``he asked softly``."""
    words = re.findall(r"[A-Za-z']+", text[index : index + 40])
    return any(word.lower() in SPEECH_TAGS for word in words[:2])


def _is_abbreviation(word: str) -> bool:
    core = word.strip(".,;:!?\"'()[]").lower()
    if not core:
        return False
    if len(core) == 1:
        return True  # initials: J. R. R. Tolkien
    return core in ABBREVIATIONS


def _sentence_case(text: str) -> str:
    chars = list(text)
    total = len(chars)
    at_start = True
    prev_word = ""
    index = 0
    while index < total:
        ch = chars[index]
        if ch == _PUA:
            end = text.find(_PUA, index + 1)
            if end == -1:
                index += 1
                continue
            index = end + 1
            at_start = False
            prev_word = ""
            continue
        if ch == _PUA_MARKER:
            end = text.find(_PUA_MARKER, index + 1)
            if end == -1:
                index += 1
                continue
            index = end + 1
            continue
        if ch.isalpha():
            word_end = index
            while word_end < total and (chars[word_end].isalpha() or chars[word_end] in "'’"):
                word_end += 1
            word = "".join(chars[index:word_end])
            if at_start and ch.islower():
                tail = word[1:]
                if not (tail and tail.isupper()):
                    chars[index] = ch.upper()
            at_start = False
            prev_word = word
            index = word_end
            continue
        if ch in ".!?":
            if not _is_abbreviation(prev_word):
                at_start = True
            index += 1
            continue
        if ch == "…":
            at_start = True
            index += 1
            continue
        if ch in "”’":
            # `"Where to?" she asked.` keeps the dialogue tag lowercase.
            if at_start and _following_is_speech_tag(text, index + 1):
                at_start = False
            index += 1
            continue
        if ch.isspace() or ch in "“”‘’\"'([{":
            index += 1
            continue
        at_start = False
        index += 1
    return "".join(chars)


def apply_typography(text: str | None, *, protect: tuple[str, ...] = ()) -> str | None:
    """Apply the full deterministic pass. Idempotent: ``f(f(x)) == f(x)``."""
    if text is None or not text.strip():
        return text
    masked, saved = _mask_terms(text, protect)
    masked, markers = _mask_markers(masked)
    out = _normalize_spacing(masked)
    out = _normalize_ellipsis_and_dashes(out)
    out = _smart_quotes(out)
    out = _CLOSING_QUOTE_PUNCT.sub(r"\2\1", out)
    out = _sentence_case(out)
    out = re.sub(r"(?<![A-Za-z'’])i(?![A-Za-z'’])", "I", out)
    out = _normalize_spacing(out)
    return _unmask_markers(_unmask(out, saved), markers)


__all__ = [
    "DEFAULT_HEADING_FORMAT",
    "Heading",
    "apply_typography",
    "format_chapter_title",
    "parse_chapter_heading",
    "title_case",
]
