"""Cover thumbnails, made on first request and cached in <data>/covers."""

from __future__ import annotations

import os
import posixpath
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from urllib.parse import unquote

WIDTH = 320


def _epub_cover_bytes(path: str) -> bytes | None:
    from ..extract.epub import _Folder, _local

    try:
        z = _Folder(path) if os.path.isdir(path) else zipfile.ZipFile(path)
        with z:
            container = ET.fromstring(z.read("META-INF/container.xml"))
            opf_path = unquote(next(e for e in container.iter() if _local(e.tag) == "rootfile").get("full-path"))
            opf = ET.fromstring(z.read(opf_path))
            base = posixpath.dirname(opf_path)
            items, cover_id = {}, None
            for el in opf.iter():
                tag = _local(el.tag)
                if tag == "item" and el.get("id") and el.get("href"):
                    items[el.get("id")] = (el.get("href"), el.get("media-type") or "", el.get("properties") or "")
                elif tag == "meta" and el.get("name") == "cover":
                    cover_id = el.get("content")
            images = {k: v for k, v in items.items() if v[1].startswith("image/")}
            pick = next((v for v in images.values() if "cover-image" in v[2].split()), None)
            pick = pick or images.get(cover_id)
            pick = pick or next((v for k, v in images.items() if "cover" in (k + v[0]).lower()), None)
            pick = pick or next(iter(images.values()), None)
            if not pick:
                return None
            return z.read(posixpath.normpath(posixpath.join(base, unquote(pick[0]))))
    except Exception:
        return None


def make_cover(path: str, fmt: str, out: Path) -> bool:
    """Write a JPEG thumbnail for the book. False if it has no usable cover."""
    import pymupdf

    pymupdf.TOOLS.mupdf_display_errors(False)
    try:
        if fmt == "pdf":
            with pymupdf.open(path) as doc:
                if doc.needs_pass or doc.page_count == 0:
                    return False
                page = doc[0]
                zoom = WIDTH / max(page.rect.width, 1)
                pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
        elif fmt == "epub":
            data = _epub_cover_bytes(path)
            if not data:
                return False
            pix = pymupdf.Pixmap(data)
            if pix.alpha or pix.colorspace is None or pix.colorspace.n not in (1, 3):
                pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
            if pix.alpha:
                pix = pymupdf.Pixmap(pix, 0)
            if pix.width > WIDTH * 1.5:
                # Shrink by an integer power of two (cheap, good enough for a thumbnail).
                pix.shrink(max(0, min(4, (pix.width // WIDTH).bit_length() - 1)))
        else:
            return False
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".tmp")
        tmp.write_bytes(pix.tobytes("jpeg", jpg_quality=80))
        tmp.replace(out)
        return True
    except Exception:
        return False


def placeholder_svg(title: str) -> str:
    """A flat cover with the title, for books without one."""
    hue = sum(map(ord, title)) % 360
    words, lines, line = title.split()[:14], [], ""
    for word in words:
        if len(line) + len(word) > 16 and line:
            lines.append(line)
            line = word
        else:
            line = f"{line} {word}".strip()
    lines = (lines + [line])[:6]
    escape = lambda s: s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = "".join(
        f'<text x="20" y="{70 + i * 30}" font-size="22" font-family="Georgia, serif" fill="hsl({hue} 30% 92%)">'
        f"{escape(l[:22])}</text>" for i, l in enumerate(lines)
    )
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 340">'
            f'<rect width="240" height="340" fill="hsl({hue} 28% 32%)"/>'
            f'<rect x="10" y="10" width="220" height="320" fill="none" stroke="hsl({hue} 30% 55%)"/>{text}</svg>')
