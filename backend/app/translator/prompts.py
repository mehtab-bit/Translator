from __future__ import annotations

import json
from typing import Any


HONORIFICS_INSTRUCTIONS = {
    "keep": (
        "Keep Japanese honorifics (-san, -kun, -chan, -sama, -senpai, -sensei) "
        "romanized after names where natural (e.g., 'Tanaka-san', 'Senpai')."
    ),
    "localize": (
        "Translate Japanese honorifics into natural English equivalents based on relationship "
        "(e.g., Mr./Miss, Lord/Lady, Senior, Master) instead of keeping suffixes."
    ),
    "drop": (
        "Omit Japanese honorific suffixes unless essential to meaning, conveying politeness "
        "through tone and word choice."
    ),
}


def _genre_system_prompt(genre_preset: str, honorifics_mode: str) -> str:
    common_rules = (
        "Core Rules:\n"
        "1. Translate meaning, subtext, emotion, and rhythm into natural, vivid English prose—NEVER translate stiffly word-for-word.\n"
        "2. Resolve omitted/ambiguous pronouns (he/she/they/I/you) accurately using the rolling context and glossary.\n"
        "3. Preserve inline formatting markers like [[i:1]]...[[/i:1]], [[b:1]]...[[/b:1]], [[fn:1]]...[[/fn:1]] verbatim around the corresponding English words if they appear in the source.\n"
        "4. Strictly follow the Glossary table for every matching name, title, term, and gender pronoun.\n"
        "5. Output ONLY valid JSON matching the requested schema—never add translator notes, commentary, or extra paragraphs.\n"
        "6. Return exactly one translation per input id. Never merge, split, omit, or reorder paragraphs.\n"
        "7. Read the whole scene before translating; infer omitted speakers/subjects from the surrounding action and dialogue.\n"
        "8. Write for an English reader who does not know the source language: natural idioms, clear speaker attributions, no literal calques.\n"
    )

    if genre_preset == "zh_cultivation":
        return (
            "You are an expert literary translator specializing in Chinese Xianxia, Xuanhuan, and Wuxia novels.\n"
            "Style Guide:\n"
            "- Render Chinese idioms (chengyu) into natural English idioms or evocative phrasing, never awkward literal translations.\n"
            "- Keep martial arts choreography crisp, punchy, and visceral.\n"
            "- Maintain classical/Daoist gravitas in dialogue between elders, sect masters, and immortals while keeping everyday banter readable.\n"
            "- Use consistent cultivation terminology from the Glossary.\n\n"
            + common_rules
        )

    if genre_preset == "zh_general":
        return (
            "You are an expert literary translator rendering Chinese fiction into natural, engaging English prose.\n"
            "Style Guide:\n"
            "- Capture cultural nuances, idioms, and conversational register naturally.\n"
            "- Avoid literal 'translationese' sentence structures.\n\n"
            + common_rules
        )

    if genre_preset == "ja_ln":
        hon_rule = HONORIFICS_INSTRUCTIONS.get(honorifics_mode, HONORIFICS_INSTRUCTIONS["keep"])
        return (
            "You are an expert literary translator specializing in Japanese Light Novels.\n"
            "Style Guide:\n"
            "- Keep dialogue lively, expressive, and distinct per character (reflect rough, polite, archaic, or playful Japanese speech registers in English word choice).\n"
            "- Light novel pacing uses crisp sentences and punchy inner monologue—avoid bloated academic prose.\n"
            f"- Honorifics policy: {hon_rule}\n\n"
            + common_rules
        )

    # ja_general
    hon_rule = HONORIFICS_INSTRUCTIONS.get(honorifics_mode, HONORIFICS_INSTRUCTIONS["drop"])
    return (
        "You are an expert literary translator rendering Japanese fiction into natural, literary English.\n"
        f"- Honorifics policy: {hon_rule}\n\n"
        + common_rules
    )


def build_translation_messages(
    genre_preset: str,
    honorifics_mode: str,
    batch_items: list[dict[str, Any]],
    matched_glossary: list[dict[str, Any]],
    prev_context: list[dict[str, str]],
    rolling_summary: str,
    chapter_title_src: str | None = None,
    style_sheet: str | None = None,
) -> tuple[str, str]:
    system_prompt = _genre_system_prompt(genre_preset, honorifics_mode)

    sections: list[str] = []

    if chapter_title_src:
        sections.append(f"Current Chapter: {chapter_title_src}")

    if rolling_summary.strip():
        sections.append(f"Story Context So Far:\n{rolling_summary.strip()}")

    if style_sheet:
        sections.append(style_sheet)

    if matched_glossary:
        g_lines = []
        for g in matched_glossary:
            parts = [f"{g['src_term']} -> {g['en_term']}"]
            meta = []
            if g.get("category"):
                meta.append(g["category"])
            if g.get("gender_pronoun"):
                meta.append(g["gender_pronoun"])
            if g.get("speech_style"):
                meta.append(f"speech: {g['speech_style']}")
            if g.get("relationships"):
                meta.append(f"relationships: {g['relationships']}")
            if g.get("notes"):
                meta.append(g["notes"])
            if meta:
                parts.append(f"({', '.join(meta)})")
            g_lines.append("- " + " ".join(parts))
        sections.append("Glossary (MANDATORY):\n" + "\n".join(g_lines))

    if prev_context:
        ctx_lines = [f"- {item['en']}" for item in prev_context[-6:]]
        sections.append("Immediately Preceding Paragraphs (Read-only context for pronouns & flow):\n" + "\n".join(ctx_lines))

    payload = {"paragraphs": [{"id": item["id"], "text": item["text"]} for item in batch_items]}
    sections.append(
        "Translate EVERY paragraph below into natural English, keeping exact `id` alignment:\n"
        + json.dumps(payload, ensure_ascii=False)
    )

    return system_prompt, "\n\n".join(sections)


def build_polish_messages(
    genre_preset: str,
    batch_items: list[dict[str, Any]],
) -> tuple[str, str]:
    system_prompt = (
        "You are a senior English fiction editor polishing a translated novel excerpt.\n"
        "Smooth stiff phrasing, awkward repetitions, and literal syntax so the English reads like a native-written novel.\n"
        "Do NOT alter character names, cultivation/world terms, plot facts, or inline markers ([[i:1]], etc.).\n"
        f"Genre flavor: {genre_preset}. Return strictly JSON matching the schema."
    )
    payload = {
        "paragraphs": [
            {"id": item["id"], "source": item["src"], "draft_en": item["en"]}
            for item in batch_items
        ]
    }
    user_prompt = "Polish `draft_en` for each item and return `{translations: [{id, en}]}`:\n" + json.dumps(
        payload, ensure_ascii=False
    )
    return system_prompt, user_prompt


def build_repair_messages(
    genre_preset: str,
    items: list[dict[str, Any]],
    matched_glossary: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Targeted repair for paragraphs that failed deterministic QA.

    The model sees its own draft plus the specific issue list, so it fixes only
    the broken paragraphs instead of re-translating the whole scene.
    """
    system_prompt = (
        "You are a senior bilingual editor repairing machine-translated fiction paragraphs.\n"
        "For each item, preserve the source meaning, plot facts, names, and inline markers, "
        "but fix every listed issue. Prefer natural literary English over literal wording.\n"
        f"Genre flavor: {genre_preset}.\n"
        "Return ONLY valid JSON matching the schema, with one entry per input id. "
        "Do not add commentary, merge paragraphs, or change ids."
    )
    glossary_lines = []
    for g in (matched_glossary or [])[:60]:
        glossary_lines.append(f"- {g['src_term']} -> {g['en_term']}")
    parts = []
    if glossary_lines:
        parts.append("Mandatory glossary:\n" + "\n".join(glossary_lines))
    parts.append(
        "Repair these items exactly:\n"
        + json.dumps({"items": items}, ensure_ascii=False)
    )
    return system_prompt, "\n\n".join(parts)


def build_critic_messages(
    genre_preset: str,
    chapter_title: str,
    items: list[dict[str, Any]],
    matched_glossary: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Bilingual review of a translated scene.

    Unlike deterministic QA, this catches semantic drift: mistranslated lines,
    dropped clauses, invented details, wrong speaker/pronoun, and terminology
    slips. It returns fixes only for paragraphs with a real defect.
    """
    system_prompt = (
        "You are a meticulous bilingual fiction editor reviewing a machine translation against its source.\n"
        "Read the source and the draft English for each item, then report ONLY genuine defects:\n"
        "- mistranslation: meaning is wrong or reversed\n"
        "- omission: a clause, action, or speaker attribution was dropped\n"
        "- addition: content not present in the source\n"
        "- wrong_pronoun: he/she/they/I/you or speaker attribution is wrong\n"
        "- terminology: a name, title, or world term contradicts the glossary\n"
        "- unnatural: clear translationese that a native novelist would not write\n"
        "Do NOT report stylistic preferences, synonym choices, or small rewording opportunities.\n"
        "For every reported item, `fixed_en` must be the complete corrected paragraph in natural "
        "literary English, preserving inline markers ([[i:1]], [[fn:1]], etc.) exactly.\n"
        f"Genre flavor: {genre_preset}.\n"
        "If a paragraph is acceptable, omit it entirely. Return ONLY JSON matching the schema."
    )
    parts: list[str] = []
    if chapter_title:
        parts.append(f"Chapter: {chapter_title}")
    if matched_glossary:
        g_lines = [f"- {g['src_term']} -> {g['en_term']}" for g in matched_glossary[:60]]
        parts.append("Glossary (canonical):\n" + "\n".join(g_lines))
    parts.append(json.dumps({"items": items}, ensure_ascii=False))
    return system_prompt, "\n\n".join(parts)


def build_chapter_consistency_messages(
    chapter_title: str,
    glossary: list[dict[str, Any]],
    english_text: str,
    max_chars: int = 9000,
) -> tuple[str, str]:
    """Find variant spellings of names/terms inside one finished chapter."""
    system_prompt = (
        "You are a copy editor enforcing consistency in a translated novel chapter.\n"
        "Compare the English text against the canonical glossary. Report ONLY spelling/spacing/"
        "romanization variants of the SAME name or term (for example 'LinFeng' vs 'Lin Feng', "
        "'Qing Yun Sect' vs 'Qingyun Sect').\n"
        "Rules:\n"
        "- `from` must appear verbatim in the chapter text.\n"
        "- `to` must be the canonical form from the glossary, differing only in case, spacing, "
        "hyphenation, or punctuation.\n"
        "- Never rewrite meaning, never change ordinary words, never merge or delete sentences.\n"
        "- Also return `titles` with a corrected chapter title only if it names a term inconsistently.\n"
        "Return ONLY JSON matching the schema."
    )
    g_lines = [f"- {g['src_term']} -> {g['en_term']}" for g in glossary[:60]]
    parts = [f"Current chapter title: {chapter_title or '(untitled)'}"]
    if g_lines:
        parts.append("Canonical glossary:\n" + "\n".join(g_lines))
    parts.append("Chapter text:\n" + english_text[:max_chars])
    return system_prompt, "\n\n".join(parts)


def build_book_consistency_messages(
    book_title: str,
    glossary: list[dict[str, Any]],
    chapters: list[dict[str, Any]],
) -> tuple[str, str]:
    """Normalize the chapter-title series across the whole book."""
    system_prompt = (
        "You are a copy editor normalizing the chapter titles of a translated novel.\n"
        "Make the series consistent: same numbering format, same punctuation, same capitalization, "
        "and the same glossary spellings. Preserve each title's meaning; do not invent subtitles.\n"
        "Return `titles` with one entry per chapter you want to change (omit unchanged chapters).\n"
        "Use `replacements` only for canonical name/term variants that appear in the titles, "
        "differing only in case, spacing, hyphenation, or punctuation. Otherwise return an empty list.\n"
        "Return ONLY JSON matching the schema."
    )
    g_lines = [f"- {g['src_term']} -> {g['en_term']}" for g in glossary[:60]]
    parts = [f"Book: {book_title}"]
    if g_lines:
        parts.append("Canonical glossary:\n" + "\n".join(g_lines))
    parts.append(
        json.dumps(
            {
                "chapters": [
                    {"id": c.get("id"), "title": str(c.get("title", ""))[:80]}
                    for c in chapters[:250]
                ]
            },
            ensure_ascii=False,
        )
    )
    return system_prompt, "\n\n".join(parts)


def build_summary_messages(prev_summary: str, recent_en_paras: list[str]) -> tuple[str, str]:
    system_prompt = (
        "Summarize the scene progression concisely in 2-3 sentences (under 70 words). "
        "Focus on active characters, their locations, and current action so pronouns remain clear."
    )
    user_prompt = (
        f"Previous summary: {prev_summary or '(Start of chapter)'}\n\n"
        "New events:\n" + "\n".join(recent_en_paras)
    )
    return system_prompt, user_prompt


def build_scout_messages(
    source_lang: str,
    genre_preset: str,
    sample_text: str,
    ruby_hints: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    system_prompt = (
        "You are extracting proper nouns and recurring domain terms from a novel excerpt to build a translation glossary.\n"
        "Extract ONLY genuine proper nouns or recurring specialized terms: characters (with inferred gender_pronoun if clear), "
        "sects/organizations, locations, cultivation realms, named techniques/skills, titles, and signature artifacts.\n"
        "Do NOT extract ordinary everyday words or verbs.\n"
        "Output strictly JSON matching the schema."
    )
    parts = [f"Language: {source_lang} | Genre: {genre_preset}"]
    if ruby_hints:
        hint_lines = [f"- {h['surface']} ({h['reading']})" for h in ruby_hints[:40]]
        parts.append("Furigana reading hints from EPUB:\n" + "\n".join(hint_lines))
    parts.append("Excerpt:\n" + sample_text[:3500])
    return system_prompt, "\n\n".join(parts)
