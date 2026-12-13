from __future__ import annotations

import re

# Common Chinese scraped webnovel ad/watermark patterns
DEFAULT_WATERMARK_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"请记住本书首发域名.*"),
    re.compile(r"天才一秒记住.*"),
    re.compile(r"手机版阅读网址.*"),
    re.compile(r"本章未完[，,]点击下一页继续阅读.*"),
    re.compile(r"喜欢.*请大家收藏.*"),
    re.compile(r"^[\(\[（【]?(?:求月票|求推荐票|求订阅|求收藏|求打赏|PS[：:]|ps[：:]).*$"),
    re.compile(r"https?://\S+"),
    re.compile(r"www\.[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}"),
]

ORNAMENTAL_DIVIDER_RE = re.compile(
    r"^[\s\*＊◇◆○●◎□■△▲▽▼☆★\-—–_~=＝・･·•.。]{1,40}$"
)

CHAPTER_HEADING_RE = re.compile(
    r"^(?:第[零一二三四五六七八九十百千万〇两0-9]+[章节回话卷幕集部]|"
    r"序[章言幕]?|楔子|尾声|后记|番外.*|"
    r"Chapter\s+\d+|Prologue|Epilogue|Interlude|"
    r"第[0-9０-９]+[話章幕節編])",
    re.IGNORECASE,
)


def is_watermark_line(text: str, extra_patterns: list[re.Pattern[str]] | None = None) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    for pat in DEFAULT_WATERMARK_PATTERNS:
        if pat.search(stripped):
            return True
    if extra_patterns:
        for pat in extra_patterns:
            if pat.search(stripped):
                return True
    return False


MIN_BODY_CHARS = 12


def _all_watermark_patterns(
    extra_patterns: list[re.Pattern[str]] | None,
) -> list[re.Pattern[str]]:
    return [*DEFAULT_WATERMARK_PATTERNS, *(extra_patterns or [])]


def strip_watermark_spans(text: str, extra_patterns: list[re.Pattern[str]] | None = None) -> str:
    """Remove known ad/watermark spans, returning whatever real text is left."""
    out = text
    for pat in _all_watermark_patterns(extra_patterns):
        out = pat.sub(" ", out)
    return re.sub(r"[ \t]+", " ", out).strip()


def is_mostly_watermark(
    text: str, extra_patterns: list[re.Pattern[str]] | None = None
) -> bool:
    """True when a matched block is essentially all ad and safe to drop.

    Scraped books often inject a site URL *inside* a narrative paragraph. Such a
    block is real content and must not be thrown away; only blocks that keep
    almost nothing after the ad spans are removed are treated as watermarks.
    """
    stripped = text.strip()
    if not stripped:
        return False
    remainder = strip_watermark_spans(stripped, extra_patterns)
    return len(remainder) < MIN_BODY_CHARS or len(remainder) * 4 < len(stripped)


def is_ornamental_divider(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    return bool(ORNAMENTAL_DIVIDER_RE.match(stripped))


def is_chapter_heading_text(text: str) -> bool:
    stripped = text.strip()
    if len(stripped) > 80:
        return False
    return bool(CHAPTER_HEADING_RE.match(stripped))


def detect_cjk_language(sample_text: str) -> str:
    """Detect 'ja' vs 'zh' based on presence of Hiragana/Katakana."""
    kana_count = len(re.findall(r"[\u3040-\u309f\u30a0-\u30ff]", sample_text))
    han_count = len(re.findall(r"[\u4e00-\u9fff]", sample_text))
    if kana_count >= 12 or (kana_count > 0 and kana_count / max(1, kana_count + han_count) > 0.08):
        return "ja"
    return "zh"


def normalize_whitespace(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\u00a0\u3000]+", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()
