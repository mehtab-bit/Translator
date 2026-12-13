"""Phase A: normalization, block classification, and suppression rules.

Everything here is deterministic and language-agnostic where possible: ingest
runs it synchronously so the review queue exists before translation starts.
The rules only *flag* blocks; nothing is destroyed. A suppressed block keeps
its text, its class, and the rule that fired, and can be restored with one call.

Suppression policy (kept deliberately narrow):
- A block may be auto-suppressed only when it is a promo/watermark/navigation
  line **and** at least two independent signals agree, **and** one of those
  signals is a URL/contact pattern or a cross-chapter repeat at the same
  position. Dialogue that merely mentions a website is therefore never
  suppressed on the strength of the pattern alone.
- Everything else is left pending (translated as body) and surfaced through the
  review queue with its class and confidence.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from app.epub.normalizer import (
    CHAPTER_HEADING_RE,
    is_ornamental_divider,
    is_watermark_line,
)

BLOCK_CLASSES = (
    "body",
    "heading",
    "scene_break",
    "author_note",
    "promo",
    "watermark",
    "navigation",
    "front_back_matter",
    "unknown",
)
CONFIDENCES = ("high", "medium", "low")
# Only these classes are ever auto-suppressed, and only at high confidence.
SUPPRESSIBLE = ("promo", "watermark", "navigation")

_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SPACES = re.compile(r"[ \t\u00a0\u3000]+")
_NEWLINES = re.compile(r"\n{3,}")

# URLs, e-mail, group numbers, donation links: language-independent.
CONTACT_RE = re.compile(
    r"(?:https?://|www\.|(?:^|\s)[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}"
    r"|(?:qq|telegram|wechat|微信|公众号|群号|书友群)\s*[:：]?\s*\d{4,}"
    r"|t\.me/|discord\.gg/|patreon\.com|ko-?fi\.com)",
    re.IGNORECASE,
)

PROMO_PATTERNS = (
    re.compile(r"请记住本书首发域名"),
    re.compile(r"天才一秒记住"),
    re.compile(r"手机版阅读网址"),
    re.compile(r"本章未完.{0,6}点击下一页"),
    re.compile(r"喜欢.{0,20}请大家收藏"),
    re.compile(r"(?:最新|热门)章节.{0,10}(?:下载|网址|阅读)"),
    re.compile(r"(?:全文|免费)阅读|无弹窗|更新最快|转码|txt下载", re.IGNORECASE),
    re.compile(r"本站.{0,12}(?:网址|域名|首发|收藏)"),
)

VOTE_PATTERNS = (
    re.compile(r"求(?:月票|推荐票|收藏|订阅|打赏|评价票)"),
    re.compile(r"(?:月票|推荐票|打赏).{0,8}(?:投|砸|支持)"),
    re.compile(r"(?:please\s+vote|power\s+stones?|leave\s+a\s+review)", re.IGNORECASE),
    re.compile(r"作者(?:的话|感言)|感谢.{0,12}(?:打赏|月票|推荐票)"),
    re.compile(r"(?:patreon|ko-?fi|buy\s+me\s+a\s+coffee)", re.IGNORECASE),
)

NAV_PATTERNS = (
    re.compile(r"^(?:上一章|下一章|上一页|下一页|返回目录|目录|章节目录|回目录)$"),
    re.compile(r"^(?:next|previous)\s+chapter$", re.IGNORECASE),
    re.compile(r"^table\s+of\s+contents$", re.IGNORECASE),
    re.compile(r"^(?:加入书签|投推荐票|返回书架)$"),
)

FRONT_BACK_PATTERNS = (
    re.compile(r"(?:版权所有|版权声明|未经许可|侵权必究)"),
    re.compile(r"all\s+rights\s+reserved", re.IGNORECASE),
    re.compile(r"^\s*isbn\b", re.IGNORECASE),
    re.compile(r"(?:出版|出版社|印次|字数)[:：]"),
)

LATIN_OR_DIGIT = re.compile(r"[A-Za-z0-9\s.,!?'\"()\[\]:;%$#@&*+\-/]")


@dataclass(frozen=True)
class Repetition:
    """How often a normalized line recurs across chapters."""

    count: int
    fraction: float
    same_position: bool


@dataclass(frozen=True)
class BlockDecision:
    block_class: str
    confidence: str
    suppressed: bool
    reason: str
    rule: str

    def as_update(self) -> dict[str, object]:
        return {
            "block_class": self.block_class,
            "suppress_confidence": self.confidence,
            "suppress_state": "auto" if self.suppressed else None,
            "suppress_reason": self.reason,
            "suppress_rule": self.rule,
        }


# Full-width Latin letters and digits only (NOT full-width punctuation: Chinese
# and Japanese commas/brackets are content, not formatting).
_FULLWIDTH_ALNUM = {
    **{cp: cp - 0xFEE0 for cp in range(0xFF10, 0xFF1A)},  # ０-９
    **{cp: cp - 0xFEE0 for cp in range(0xFF21, 0xFF3B)},  # Ａ-Ｚ
    **{cp: cp - 0xFEE0 for cp in range(0xFF41, 0xFF5B)},  # ａ-ｚ
}


def normalize_source(text: str) -> str:
    """Normalize ingest text without changing visible CJK content.

    Full-width Latin/digits become ASCII, zero-width and control characters
    disappear, and runs of spaces/newlines collapse. Full-width punctuation is
    preserved.
    """
    text = _ZERO_WIDTH.sub("", text)
    text = _CONTROL.sub("", text)
    text = text.replace("\u3000", " ")
    text = text.translate(_FULLWIDTH_ALNUM)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _SPACES.sub(" ", text)
    text = _NEWLINES.sub("\n\n", text)
    return text.strip()


def text_hash(text: str) -> str:
    return hashlib.sha256(normalize_source(text).encode("utf-8")).hexdigest()


def position_bucket(index: int, total: int) -> str:
    if index <= 1:
        return "start"
    if index >= total - 1:
        return "end"
    return "middle"


def detect_repetition(chapter_blocks: list[list[str]]) -> dict[str, Repetition]:
    """Find lines repeated across chapters, keyed by normalized text."""
    seen: dict[str, list[tuple[int, str]]] = {}
    for chapter_index, blocks in enumerate(chapter_blocks):
        total = len(blocks)
        for index, text in enumerate(blocks, start=1):
            key = normalize_source(text)
            if len(key) < 4:
                continue
            seen.setdefault(key, []).append((chapter_index, position_bucket(index, total)))

    chapter_count = max(1, len(chapter_blocks))
    out: dict[str, Repetition] = {}
    for key, hits in seen.items():
        if len(hits) < 2:
            continue
        chapters = {c for c, _ in hits}
        positions = {p for _, p in hits}
        out[key] = Repetition(
            count=len(hits),
            fraction=len(chapters) / chapter_count,
            same_position=len(positions) == 1,
        )
    return out


def _latin_ratio(text: str) -> float:
    if not text:
        return 0.0
    return len(LATIN_OR_DIGIT.findall(text)) / len(text)


def classify_block(
    text: str,
    *,
    position: str = "middle",
    repetition: Repetition | None = None,
    is_heading_candidate: bool = False,
) -> BlockDecision:
    stripped = normalize_source(text)
    if not stripped:
        return BlockDecision("body", "low", False, "", "empty")

    is_divider = is_ornamental_divider(stripped)
    is_watermark_text = is_watermark_line(stripped)
    has_contact = bool(CONTACT_RE.search(stripped))
    is_promo = is_watermark_text or any(p.search(stripped) for p in PROMO_PATTERNS)
    is_vote = any(p.search(stripped) for p in VOTE_PATTERNS)
    is_nav = any(p.search(stripped) for p in NAV_PATTERNS)
    is_front_back = any(p.search(stripped) for p in FRONT_BACK_PATTERNS)
    looks_like_heading = is_heading_candidate or bool(
        CHAPTER_HEADING_RE.match(stripped) and len(stripped) <= 60
    )
    short = len(stripped) <= 40
    latin_heavy = _latin_ratio(stripped) > 0.6 and short
    repeats = repetition is not None and repetition.fraction >= 0.05
    repeated_same_position = repeats and repetition.same_position
    junk_position = position in ("start", "end")

    # --- watermark: cross-chapter repetition at the same position ----------
    # Author notes are never suppressed (they follow the book setting), even
    # when the same line recurs at the end of every chapter.
    if repeated_same_position and not is_vote and (short or is_promo or latin_heavy):
        strong = sum([repeats, short, is_promo or has_contact, latin_heavy])
        confidence = "high" if strong >= 2 else "medium"
        return BlockDecision(
            "watermark",
            confidence,
            suppressed=confidence == "high",
            reason=f"repeats at the same position in {repetition.count if repetition else 0} chapters",
            rule="repeat_same_position",
        )

    # --- author note: vote requests, schedule notices, thanks ---------------
    if is_vote:
        return BlockDecision(
            "author_note", "medium", False, "author note or vote request", "vote_request"
        )

    # --- promo: ad/site/download text, or a bare contact link --------------
    if is_promo or has_contact:
        # "high" needs a link-like block: a short line whose content *is* the
        # link. A sentence that merely mentions a URL stays medium, because
        # it is far more likely to be dialogue (5.4).
        link_like = has_contact and (latin_heavy or len(stripped) <= 25)
        signals = sum([is_promo, link_like, junk_position, short, latin_heavy])
        confidence = "high" if signals >= 2 and link_like else "medium"
        suppressed = confidence == "high" and (link_like or repeated_same_position)
        return BlockDecision(
            "promo",
            confidence,
            suppressed=suppressed,
            reason="site/advertising text" + (" with a contact link" if has_contact else ""),
            rule="contact_link" if has_contact else "promo_pattern",
        )

    if is_nav:
        confidence = "high" if short or junk_position else "medium"
        # Position alone is not enough to remove a block (5.4).
        return BlockDecision(
            "navigation",
            confidence,
            suppressed=False,
            reason="navigation link",
            rule="navigation",
        )

    if is_front_back:
        return BlockDecision(
            "front_back_matter", "medium", False, "copyright/publisher text", "front_back"
        )

    if looks_like_heading:
        return BlockDecision("heading", "high", False, "", "chapter_heading")

    if is_divider:
        return BlockDecision("scene_break", "high", False, "", "ornamental_divider")

    if repeated_same_position and short:
        return BlockDecision(
            "watermark",
            "medium",
            False,
            f"repeats at the same position in {repetition.count} chapters",
            "repeat_same_position",
        )

    return BlockDecision("body", "low", False, "", "default")


def needs_review(decision: BlockDecision) -> bool:
    """Rows the review UI should surface: suppressed, or uncertain junk classes."""
    if decision.suppressed:
        return True
    return decision.block_class in ("promo", "watermark", "navigation", "author_note") and (
        decision.confidence in ("high", "medium")
    )
