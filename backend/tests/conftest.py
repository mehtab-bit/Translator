from __future__ import annotations

import zipfile
from pathlib import Path
import pytest


@pytest.fixture
def make_chinese_br_epub():
    def _create(dest: Path) -> Path:
        with zipfile.ZipFile(dest, "w") as zf:
            zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
            zf.writestr(
                "META-INF/container.xml",
                '<?xml version="1.0" encoding="utf-8"?>'
                '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="OPS/package.opf" media-type="application/oebps-package+xml"/></rootfiles>'
                "</container>",
            )
            zf.writestr(
                "OPS/package.opf",
                '<?xml version="1.0" encoding="utf-8"?>'
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:title>修真测试</dc:title><dc:creator>作者</dc:creator><dc:language>zh</dc:language>'
                "</metadata>"
                '<manifest>'
                '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
                '<item id="ch1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>'
                "</manifest>"
                '<spine toc="ncx"><itemref idref="ch1"/></spine>'
                "</package>",
            )
            zf.writestr(
                "OPS/toc.ncx",
                '<?xml version="1.0" encoding="utf-8"?>'
                '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
                "<navMap>"
                '<navPoint id="np1" playOrder="1"><navLabel><text>第一章 初入宗门</text></navLabel><content src="text/ch1.xhtml"/></navPoint>'
                "</navMap></ncx>",
            )
            zf.writestr(
                "OPS/text/ch1.xhtml",
                '<?xml version="1.0" encoding="utf-8"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Ch1</title></head><body>'
                "<h1>第一章 初入宗门</h1>"
                '<div class="content">'
                "林枫站在青云宗山门前，体内<em>炼气期</em>的灵气微微波动。<br/><br/>"
                "请记住本书首发域名www.example.com<br/><br/>"
                "***<br/><br/>"
                "“师兄，请留步。”他抱拳说道。"
                "</div>"
                "</body></html>",
            )
        return dest

    return _create
