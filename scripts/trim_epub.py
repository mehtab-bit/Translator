r"""Create a small test EPUB from the first N content chapters of a larger book.

Usage (from the repo root):
    .\.venv\Scripts\python.exe scripts\trim_epub.py "book.epub" --chapters 3 --out data\bench\book_3ch.epub

Front matter (cover, copyright, intro) is kept; later chapters and their manifest
entries are removed. Everything else (CSS, images, NCX) is copied unchanged.
"""

from __future__ import annotations

import argparse
import re
import sys
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

CONTENT_MIN_CHARS = 800


def _text_of(raw: bytes) -> str:
    text = raw.decode("utf-8", "replace")
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def trim_epub(src: Path, out: Path, chapters: int) -> dict[str, int]:
    with zipfile.ZipFile(src) as zf:
        names = zf.namelist()
        container = zf.read("META-INF/container.xml").decode("utf-8", "replace")
        opf_path = re.search(r'full-path="([^"]+)"', container).group(1)
        opf = zf.read(opf_path).decode("utf-8", "replace")
        base = str(PurePosixPath(opf_path).parent)
        if base == ".":
            base = ""

        manifest: dict[str, dict[str, str]] = {}
        for m in re.finditer(r"<item\b[^>]*>", opf):
            tag = m.group(0)
            id_m = re.search(r'id="([^"]+)"', tag)
            href_m = re.search(r'href="([^"]+)"', tag)
            mt_m = re.search(r'media-type="([^"]+)"', tag)
            if id_m and href_m:
                manifest[id_m.group(1)] = {
                    "href": href_m.group(1),
                    "media_type": mt_m.group(1) if mt_m else "",
                }

        spine = re.findall(r'<itemref\b[^>]*idref="([^"]+)"[^>]*>', opf)

        kept_ids: set[str] = set()
        content_seen = 0
        cut_index = len(spine)
        for idx, idref in enumerate(spine):
            info = manifest.get(idref)
            if not info:
                continue
            href = info["href"]
            full = f"{base}/{href}" if base else href
            is_doc = info["media_type"] in ("application/xhtml+xml", "text/html")
            if not is_doc:
                kept_ids.add(idref)
                continue
            try:
                length = len(_text_of(zf.read(full)))
            except KeyError:
                length = 0
            if content_seen < chapters or length < CONTENT_MIN_CHARS:
                kept_ids.add(idref)
                if length >= CONTENT_MIN_CHARS:
                    content_seen += 1
                continue
            # First document past the chapter limit: keep it and every earlier
            # front-matter/spine item, drop this one and everything after it.
            cut_index = idx
            break

        removed_ids = set(spine[cut_index:])
        removed_hrefs = {
            manifest[i]["href"] for i in removed_ids if i in manifest
        }

        new_opf = opf
        for item_id in removed_ids:
            new_opf = re.sub(
                rf'<item\b[^>]*\bid="{re.escape(item_id)}"[^>]*/>\s*', "", new_opf
            )
            new_opf = re.sub(
                rf'<itemref\b[^>]*\bidref="{re.escape(item_id)}"[^>]*/>\s*', "", new_opf
            )

    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(src) as zsrc, zipfile.ZipFile(out, "w") as dst:
        dst.writestr(
            "mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED
        )
        for name in names:
            if name == "mimetype":
                continue
            rel = name[len(base) + 1 :] if base and name.startswith(base + "/") else name
            if name == opf_path:
                dst.writestr(name, new_opf, compress_type=zipfile.ZIP_DEFLATED)
                continue
            if rel in removed_hrefs:
                continue
            dst.writestr(name, zsrc.read(name), compress_type=zipfile.ZIP_DEFLATED)

    return {
        "spine_before": len(spine),
        "spine_after": len(spine) - len(removed_ids),
        "files_copied": len(names) - len(removed_hrefs),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("epub", type=Path)
    ap.add_argument("--chapters", type=int, default=3)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    stats = trim_epub(args.epub, args.out, args.chapters)
    print(f"Wrote {args.out} ({args.out.stat().st_size / 1024 / 1024:.2f} MB)")
    print(stats)


if __name__ == "__main__":
    main()
