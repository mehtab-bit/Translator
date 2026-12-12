from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from html import escape
from lxml import etree, html as lxml_html


def _local_tag(elem: etree._Element) -> str:
    tag = elem.tag
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.split("}", 1)[1].lower()
    return tag.lower()


@dataclass
class InlineExtraction:
    clean_text: str
    ruby_pairs: list[tuple[str, str]] = field(default_factory=list)
    tag_map: dict[str, dict[str, str]] = field(default_factory=dict)


def extract_ruby_and_inline(elem: etree._Element) -> InlineExtraction:
    """
    Clone an XML/HTML block element, harvest <ruby>/<rt> pairs, strip <rt>/<rp>,
    and encode lightweight inline tags (<em>/<i>, <strong>/<b>, <a>) into [[...]] markers.
    """
    cloned = copy.deepcopy(elem)
    ruby_pairs: list[tuple[str, str]] = []
    tag_map: dict[str, dict[str, str]] = {}

    # 1. Process <ruby> tags first (innermost/top-down)
    for ruby in list(cloned.iter()):
        if _local_tag(ruby) != "ruby":
            continue
        base_parts: list[str] = []
        rt_parts: list[str] = []
        if ruby.text:
            base_parts.append(ruby.text)
        for child in list(ruby):
            ctag = _local_tag(child)
            if ctag == "rt":
                rt_txt = "".join(child.itertext()).strip()
                if rt_txt:
                    rt_parts.append(rt_txt)
            elif ctag == "rp":
                pass
            else:
                base_parts.append("".join(child.itertext()))
            if child.tail:
                base_parts.append(child.tail)

        surface = "".join(base_parts).strip()
        reading = "".join(rt_parts).strip()
        if surface and reading:
            ruby_pairs.append((surface, reading))

        # Replace <ruby> with plain surface text in cloned tree
        parent = ruby.getparent()
        if parent is not None:
            idx = list(parent).index(ruby)
            replacement = surface + (ruby.tail or "")
            if idx == 0:
                parent.text = (parent.text or "") + replacement
            else:
                prev = parent[idx - 1]
                prev.tail = (prev.tail or "") + replacement
            parent.remove(ruby)

    # 2. Walk tree and serialize inline markers
    counter = {"i": 0, "b": 0, "fn": 0}
    out: list[str] = []

    def _walk(node: etree._Element, is_root: bool = False) -> None:
        tag = _local_tag(node)
        marker_kind: str | None = None
        marker_id: int = 0

        if not is_root:
            if tag in ("em", "i"):
                counter["i"] += 1
                marker_kind = "i"
                marker_id = counter["i"]
            elif tag in ("strong", "b"):
                counter["b"] += 1
                marker_kind = "b"
                marker_id = counter["b"]
            elif tag == "a":
                href = node.get("href", "")
                counter["fn"] += 1
                marker_kind = "fn"
                marker_id = counter["fn"]
                tag_map[f"fn:{marker_id}"] = {"href": href}
            elif tag == "br":
                out.append("\n")
                if node.tail:
                    out.append(node.tail)
                return

        if marker_kind:
            out.append(f"[[{marker_kind}:{marker_id}]]")

        if node.text:
            out.append(node.text)

        for child in node:
            _walk(child, is_root=False)

        if marker_kind:
            out.append(f"[[/{marker_kind}:{marker_id}]]")

        if not is_root and node.tail:
            out.append(node.tail)

    _walk(cloned, is_root=True)
    clean_text = re.sub(r"[ \t\u3000]+", " ", "".join(out)).strip()
    return InlineExtraction(clean_text=clean_text, ruby_pairs=ruby_pairs, tag_map=tag_map)


_MARKER_RE = re.compile(r"\[\[(/?)(i|b|fn):(\d+)\]\]")


def strip_inline_markers(text: str) -> str:
    """Remove [[i:1]]...[[/i:1]] markers for plain text display or QA checks."""
    return _MARKER_RE.sub("", text)


def restore_inline_html(translated_text: str, tag_map: dict[str, dict[str, str]] | None = None) -> str:
    """
    Convert [[i:1]]...[[/i:1]], [[b:1]]...[[/b:1]], [[fn:1]]...[[/fn:1]] markers
    back into valid XHTML inline markup. Falls back safely to escaped plain text
    if markers are unbalanced.
    """
    tag_map = tag_map or {}
    # Validate marker balance first
    stack: list[tuple[str, str]] = []
    balanced = True
    for m in _MARKER_RE.finditer(translated_text):
        closing, kind, idx = m.group(1) == "/", m.group(2), m.group(3)
        if not closing:
            stack.append((kind, idx))
        else:
            if not stack or stack[-1] != (kind, idx):
                balanced = False
                break
            stack.pop()
    if stack:
        balanced = False

    if not balanced:
        return escape(strip_inline_markers(translated_text))

    parts: list[str] = []
    pos = 0
    for m in _MARKER_RE.finditer(translated_text):
        parts.append(escape(translated_text[pos : m.start()]))
        closing, kind, idx = m.group(1) == "/", m.group(2), m.group(3)
        if kind == "i":
            parts.append("</em>" if closing else "<em>")
        elif kind == "b":
            parts.append("</strong>" if closing else "<strong>")
        elif kind == "fn":
            if closing:
                parts.append("</a>")
            else:
                href = escape(tag_map.get(f"fn:{idx}", {}).get("href", "#"), quote=True)
                parts.append(f'<a href="{href}">')
        pos = m.end()
    parts.append(escape(translated_text[pos:]))
    return "".join(parts)
