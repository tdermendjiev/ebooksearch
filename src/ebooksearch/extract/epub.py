"""EPUB extraction: one chapter per spine item, metadata from the OPF package."""

from __future__ import annotations

import os
import posixpath
import xml.etree.ElementTree as ET
import zipfile
from urllib.parse import unquote

from .base import (
    Extracted,
    ExtractionError,
    Segment,
    clean,
    decode,
    html_paragraphs,
    parse_year,
    sane_title,
    split_authors,
)

# Font obfuscation is not DRM; any other encryption is.
_FONT_ALGORITHMS = ("http://www.idpf.org/2008/embedding", "http://ns.adobe.com/pdf/enc#RC")


class _Folder:
    """An unpacked EPUB folder, read through the same interface as a zip archive."""

    def __init__(self, root: str):
        self.root = os.path.realpath(root)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def namelist(self) -> list[str]:
        names = []
        for dirpath, _dirs, files in os.walk(self.root):
            for name in files:
                names.append(os.path.relpath(os.path.join(dirpath, name), self.root).replace(os.sep, "/"))
        return names

    def read(self, name: str) -> bytes:
        path = os.path.realpath(os.path.join(self.root, name))
        if not path.startswith(self.root + os.sep):  # a book must not read outside its own folder
            raise KeyError(name)
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except OSError as exc:
            raise KeyError(name) from exc


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _has_drm(z, names: set[str]) -> bool:
    if "META-INF/encryption.xml" not in names:
        return False
    try:
        root = ET.fromstring(z.read("META-INF/encryption.xml"))
    except ET.ParseError:
        return True
    for el in root.iter():
        if _local(el.tag) == "EncryptionMethod" and el.get("Algorithm") not in _FONT_ALGORITHMS:
            return True
    return False


def _resolve(base_dir: str, href: str) -> str:
    return posixpath.normpath(posixpath.join(base_dir, unquote(href.split("#", 1)[0])))


def _toc_titles(z, toc_path: str, is_nav: bool) -> dict[str, str]:
    """Map content-file path -> first table-of-contents title pointing at it."""
    titles: dict[str, str] = {}
    try:
        root = ET.fromstring(z.read(toc_path))
    except (KeyError, ET.ParseError):
        return titles
    base = posixpath.dirname(toc_path)
    if is_nav:
        for el in root.iter():
            if _local(el.tag) == "a" and el.get("href"):
                title = clean("".join(el.itertext()))
                if title:
                    titles.setdefault(_resolve(base, el.get("href")), title)
    else:  # NCX
        for point in root.iter():
            if _local(point.tag) != "navPoint":
                continue
            label = src = None
            for child in point:
                if _local(child.tag) == "navLabel":
                    label = clean("".join(child.itertext()))
                elif _local(child.tag) == "content":
                    src = child.get("src")
            if label and src:
                titles.setdefault(_resolve(base, src), label)
    return titles


def _open(path: str):
    if os.path.isdir(path):
        return _Folder(path)
    try:
        return zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ExtractionError(f"not a valid EPUB (zip) file: {exc}") from exc


def _package(z) -> tuple[ET.Element, str]:
    """The OPF package document and the folder (inside the book) it lives in."""
    try:
        container = ET.fromstring(z.read("META-INF/container.xml"))
        rootfile = next(el for el in container.iter() if _local(el.tag) == "rootfile")
        opf_path = unquote(rootfile.get("full-path"))
        opf = ET.fromstring(z.read(opf_path))
    except (KeyError, StopIteration, ET.ParseError, TypeError) as exc:
        raise ExtractionError(f"EPUB package document is missing or broken: {exc}") from exc
    return opf, posixpath.dirname(opf_path)


def _layout(z, opf: ET.Element, base: str):
    """(manifest id -> (path, media type, properties), spine idrefs, nav path, path -> TOC title)."""
    manifest: dict[str, tuple[str, str, str]] = {}
    spine: list[str] = []
    ncx_id = None
    for el in opf.iter():
        tag = _local(el.tag)
        if tag == "item" and el.get("id") and el.get("href"):
            manifest[el.get("id")] = (
                _resolve(base, el.get("href")),
                el.get("media-type") or "",
                el.get("properties") or "",
            )
        elif tag == "spine":
            ncx_id = el.get("toc")
        elif tag == "itemref" and el.get("idref"):
            spine.append(el.get("idref"))

    titles: dict[str, str] = {}
    nav = next((p for p, _, props in manifest.values() if "nav" in props.split()), None)
    if nav:
        titles = _toc_titles(z, nav, is_nav=True)
    if not titles:
        ncx = manifest.get(ncx_id, (None,))[0] if ncx_id else None
        ncx = ncx or next(
            (p for p, mt, _ in manifest.values() if mt == "application/x-dtbncx+xml"), None
        )
        if ncx:
            titles = _toc_titles(z, ncx, is_nav=False)
    return manifest, spine, nav, titles


def reading_order(path: str) -> list[tuple[str, str | None, str]]:
    """For the in-browser reader: [(file inside the book, TOC title, plain text), ...] in reading order."""
    out = []
    with _open(path) as z:
        opf, base = _package(z)
        if _has_drm(z, set(z.namelist())):
            raise ExtractionError("DRM-protected EPUB")
        manifest, spine, _nav, titles = _layout(z, opf, base)
        for idref in spine:
            item = manifest.get(idref)
            if not item or (item[1] and "html" not in item[1] and "xml" not in item[1]):
                continue
            try:
                paragraphs, _title = html_paragraphs(decode(z.read(item[0])))
            except KeyError:
                continue
            out.append((item[0], titles.get(item[0]), " ".join(" ".join(t for t, _ in paragraphs).split())))
    return out


def read_member(path: str, name: str) -> bytes:
    """One file from inside the book; KeyError if it is not there."""
    with _open(path) as z:
        return z.read(name)


def extract_epub(path: str) -> Extracted:
    z = _open(path)
    with z:
        names = set(z.namelist())
        opf, base = _package(z)

        # ---- metadata
        meta: dict = {"authors": [], "subjects": []}
        creators: list[str] = []
        for el in opf.iter():
            tag, text = _local(el.tag), clean(el.text or "")
            if tag == "meta" and el.get("name") == "calibre:series":
                meta["series"] = clean(el.get("content") or "") or None
            elif tag == "meta" and el.get("name") == "calibre:series_index":
                try:
                    meta["series_index"] = float(el.get("content"))
                except (TypeError, ValueError):
                    pass
            elif not text:
                continue
            elif tag == "title":
                meta.setdefault("title", sane_title(text))
            elif tag == "creator":
                creators.append(text)
            elif tag == "language":
                meta.setdefault("language", text.split("-")[0].lower()[:3])
            elif tag == "publisher":
                meta.setdefault("publisher", text)
            elif tag == "date":
                meta.setdefault("year", parse_year(text))
            elif tag == "description":
                meta.setdefault("description", text[:5000])
            elif tag == "subject":
                meta["subjects"].append(text)
            elif tag == "identifier":
                digits = "".join(c for c in text if c.isdigit() or c in "Xx")
                if ("isbn" in text.lower() or "isbn" in str(el.attrib).lower() or
                        (len(digits) == 13 and digits[:3] in ("978", "979"))) and len(digits) in (10, 13):
                    meta.setdefault("isbn", digits.upper())
        meta["authors"] = split_authors(creators)

        if _has_drm(z, names):
            return Extracted(status="drm", error="DRM-protected EPUB", meta=meta)

        manifest, spine, nav, titles = _layout(z, opf, base)

        # ---- text, chapter by chapter
        segments: list[Segment] = []
        chapter: str | None = None
        for idref in spine:
            item = manifest.get(idref)
            if not item or item[0] == nav:
                continue
            item_path, media_type, _ = item
            if media_type and "html" not in media_type and "xml" not in media_type:
                continue
            try:
                markup = decode(z.read(item_path))
            except KeyError:
                continue
            paragraphs, _title = html_paragraphs(markup)
            if not paragraphs:
                continue
            heading = next((t for t, is_h in paragraphs if is_h and len(t) <= 200), None)
            chapter = titles.get(item_path) or heading or chapter
            segments.extend(Segment(text, chapter=chapter) for text, _ in paragraphs)

    return Extracted(meta=meta, segments=segments)
