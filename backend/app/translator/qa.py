from __future__ import annotations

import re
from app.epub.inline_tags import strip_inline_markers

# Detect leftover Hanzi, Hiragana, or Katakana
CJK_LEAK_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\u4e00-\u9fff]")

# Detect LLM degeneration loops like "the sword the sword the sword the sword"
WORD_REPEAT_RE = re.compile(r"\b(\w+(?:\s+\w+){0,3})\b(?:\s+\1\b){4,}", re.IGNORECASE)
CHAR_REPEAT_RE = re.compile(r"(.)\1{14,}")

CHAT_PREAMBLE_RE = re.compile(
    r"^(?:here is the translation|translation:|sure,|certainly,|note:)",
    re.IGNORECASE,
)


def check_batch_qa(
    batch_items: list[dict[str, str | int]],
    translations: list[dict[str, str | int]],
    matched_glossary: list[dict[str, str]] | None = None,
) -> tuple[bool, dict[int, list[str]]]:
    """
    Validate LLM translation batch deterministically.
    Returns (all_ok, {para_id: [flag_strings]}).
    """
    flags_by_id: dict[int, list[str]] = {}

    expected_ids = [int(item["id"]) for item in batch_items]
    trans_map: dict[int, str] = {}
    for t in translations:
        try:
            trans_map[int(t["id"])] = str(t["en"]).strip()
        except (KeyError, TypeError, ValueError):
            continue

    if set(trans_map.keys()) != set(expected_ids):
        for pid in expected_ids:
            if pid not in trans_map:
                flags_by_id.setdefault(pid, []).append("missing_id")
        return False, flags_by_id

    glossary = matched_glossary or []
    hard_fail = False

    for item in batch_items:
        pid = int(item["id"])
        src_clean = strip_inline_markers(str(item["text"]))
        en_text = trans_map[pid]
        en_plain = strip_inline_markers(en_text)
        p_flags: list[str] = []

        if not en_plain.strip():
            p_flags.append("empty_output")
            hard_fail = True

        leaks = CJK_LEAK_RE.findall(en_plain)
        if leaks:
            p_flags.append(f"cjk_leak({''.join(leaks[:6])})")
            hard_fail = True

        if WORD_REPEAT_RE.search(en_plain) or CHAR_REPEAT_RE.search(en_plain):
            p_flags.append("repetition_loop")
            hard_fail = True

        if CHAT_PREAMBLE_RE.match(en_plain):
            p_flags.append("meta_preamble")
            hard_fail = True

        src_cjk_len = len(CJK_LEAK_RE.findall(src_clean))
        en_word_count = len(en_plain.split())
        if src_cjk_len >= 30 and en_word_count < max(3, int(src_cjk_len * 0.12)):
            p_flags.append("too_short")
            hard_fail = True
        elif src_cjk_len >= 5 and en_word_count > max(60, src_cjk_len * 5):
            p_flags.append("too_long_hallucination")
            hard_fail = True

        # Check locked glossary term compliance
        en_low = en_plain.lower()
        for g in glossary:
            if g.get("locked") and g["src_term"] in src_clean:
                target_en = g["en_term"].lower().strip()
                # Check full term or primary root token (for pluralization/inflection)
                if target_en and target_en not in en_low:
                    tokens = [tok for tok in target_en.split() if len(tok) > 2]
                    if not tokens or not all(tok in en_low for tok in tokens):
                        p_flags.append(f"glossary_miss:{g['src_term']}->{g['en_term']}")

        if p_flags:
            flags_by_id[pid] = p_flags

    return (not hard_fail and not flags_by_id), flags_by_id
