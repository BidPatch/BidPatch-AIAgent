"""Extract text and stable source locations from HWPX (OWPML) documents."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from io import BytesIO
from pathlib import PurePosixPath
from zipfile import ZipFile

from .analysis import DocumentBlock


_SECTION_FILE = re.compile(r"^Contents/section(\d+)\.xml$", re.IGNORECASE)
_GAP = "\0"
_SAFE_RUN_METADATA = frozenset({"secPr", "linesegarray", "ctrl"})
_SAFE_CTRL_TAGS = frozenset({
    "colPr", "pageNum", "newNum", "pageHiding", "autoNum",
    "bookmark", "indexmark", "pageNumCtrl", "fieldBegin", "fieldEnd",
})
_SHAPE_TAGS = frozenset({
    "rect", "ellipse", "polygon", "arc", "curve", "line", "connectLine", "container",
})
_UNREADABLE_TAGS = frozenset({
    "pic", "img", "ole", "chart", "video", "textart",
    "btn", "radioBtn", "checkBtn", "comboBox", "edit", "listBox", "scrollBar",
})
_TEXT_SEPARATORS = {
    "tab": "\t",
    "lineBreak": "\n",
    "nbSpace": " ",
    "fwSpace": " ",
    "hyphen": "-",
}
_SAFE_INLINE_MARKERS = frozenset({
    "titleMark", "markpenBegin", "markpenEnd", "insertBegin", "insertEnd",
    "trackChangeTag",
})
_COMPLEX_EQUATION_TOKENS = re.compile(
    r"[{}\n]|\b(?:over|atop|from|to|matrix|dmatrix|pmatrix|bmatrix|cases|pile|lpile|rpile|sqrt|int|sum|prod|lim)\b",
    re.IGNORECASE,
)


def _local(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _is_encrypted_hwpx(archive: ZipFile) -> bool:
    names = set(archive.namelist())
    if "META-INF/manifest.xml" in names:
        try:
            manifest = ET.fromstring(archive.read("META-INF/manifest.xml"))
        except ET.ParseError:
            manifest = None
        if manifest is not None and any(_local(el.tag) == "encryption-data" for el in manifest.iter()):
            return True
    if "Contents/content.hpf" in names:
        try:
            hpf = ET.fromstring(archive.read("Contents/content.hpf"))
        except ET.ParseError:
            hpf = None
        if hpf is not None:
            for el in hpf.iter():
                if _local(el.tag) == "item" and el.attrib.get("encrypted", "").lower() in {"1", "true", "yes"}:
                    return True
    return False


def _normalize_entry(href: str) -> str:
    parts: list[str] = []
    for part in PurePosixPath(href).parts:
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
        else:
            parts.append(part)
    return "/".join(parts)


def _section_roots(archive: ZipFile) -> tuple[list[tuple[int, ET.Element]], bool]:
    names = set(archive.namelist())
    ordered_paths: list[str | None] = []
    seen: set[str] = set()
    incomplete = False

    if "Contents/content.hpf" in names:
        hpf = ET.fromstring(archive.read("Contents/content.hpf"))
        manifest: dict[str, str] = {}
        for el in hpf.iter():
            if _local(el.tag) == "item":
                item_id = el.attrib.get("id")
                href = el.attrib.get("href")
                if item_id and href:
                    path = _normalize_entry(href)
                    if path not in names and not path.startswith("Contents/"):
                        path = _normalize_entry(f"Contents/{href}")
                    manifest[item_id] = path
                    if _SECTION_FILE.match(path) and path not in names:
                        incomplete = True
        for el in hpf.iter():
            if _local(el.tag) == "itemref":
                candidate = manifest.get(el.attrib.get("idref", ""))
                if candidate not in names:
                    incomplete = True
                    if not candidate or _SECTION_FILE.match(candidate):
                        ordered_paths.append(None)
                elif candidate not in seen:
                    seen.add(candidate)
                    ordered_paths.append(candidate)

    roots = []
    index = 0
    for path in ordered_paths:
        if path is None:
            incomplete = True
            index += 1
            continue
        if not path.lower().endswith(".xml"):
            continue
        root = ET.fromstring(archive.read(path))
        if _local(root.tag) == "sec":
            index += 1
            roots.append((index, root))
        elif _SECTION_FILE.match(path):
            incomplete = True
            index += 1

    fallback: list[tuple[int, str]] = []
    for name in archive.namelist():
        match = _SECTION_FILE.match(name)
        if match:
            fallback.append((int(match.group(1)), name))
    fallback.sort()
    if any(number != index for index, (number, _) in enumerate(fallback)):
        incomplete = True
    if roots:
        return roots, incomplete or any(path not in seen for _, path in fallback)
    for number, path in fallback:
        root = ET.fromstring(archive.read(path))
        if _local(root.tag) == "sec":
            roots.append((number + 1, root))
        else:
            incomplete = True
    return roots, incomplete


def _linear_equation(equation_el: ET.Element) -> str | None:
    script_el = next((el for el in equation_el.iter() if _local(el.tag) == "script"), None)
    if script_el is None:
        return None
    text = "".join(script_el.itertext()).strip()
    if not text or _COMPLEX_EQUATION_TOKENS.search(text):
        return None
    return text


def parse_hwpx(data: bytes) -> list[DocumentBlock]:
    """Extract paragraphs, tables, headers, footers, notes and text boxes from an HWPX archive."""
    from .document_parser import DocumentParseError

    with ZipFile(BytesIO(data)) as archive:
        if _is_encrypted_hwpx(archive):
            raise DocumentParseError("ENCRYPTED_DOCUMENT", "암호화된 HWPX를 열 수 없습니다.")
        sections, incomplete = _section_roots(archive)

    if not sections:
        raise DocumentParseError("DOCUMENT_PARSE_FAILED", "HWPX 본문 구역을 찾을 수 없습니다.")

    blocks: list[DocumentBlock] = []
    multi_section = incomplete or len(sections) > 1

    def add_text(locator: str, text: str) -> None:
        fragments = [part.strip() for part in text.split(_GAP) if part.strip()]
        for index, part in enumerate(fragments, start=1):
            location = f"{locator} · 조각 {index}" if len(fragments) > 1 else locator
            block = DocumentBlock(locator=location, text=part)
            if _GAP in text:
                block.mark_inline_gap()
            blocks.append(block)

    def extract_text_node(t_el: ET.Element, state: dict[str, int]) -> str:
        nonlocal incomplete
        parts: list[str] = []
        if t_el.text and state["deleting"] == 0:
            parts.append(t_el.text)
        for child in t_el:
            tag = _local(child.tag)
            if tag == "deleteBegin":
                if state["deleting"] == 0:
                    parts.append(_GAP)
                state["deleting"] += 1
            elif tag == "deleteEnd":
                if state["deleting"] > 0:
                    state["deleting"] -= 1
            elif state["deleting"] > 0:
                pass
            elif tag in _TEXT_SEPARATORS:
                parts.append(_TEXT_SEPARATORS[tag])
            elif tag in _SAFE_INLINE_MARKERS:
                pass
            else:
                incomplete = True
                parts.append(_GAP)
            if child.tail and state["deleting"] == 0:
                parts.append(child.tail)
        return "".join(parts)

    def extract_shape_text(shape_el: ET.Element, state: dict[str, int]) -> str:
        nonlocal incomplete
        tag = _local(shape_el.tag)
        if tag == "container":
            parts: list[str] = []
            for child in shape_el:
                child_tag = _local(child.tag)
                if child_tag in _SHAPE_TAGS:
                    parts.append(extract_shape_text(child, state))
                elif child_tag in _UNREADABLE_TAGS:
                    incomplete = True
                    parts.append(_GAP)
            return "\n".join(part for part in parts if part)

        sublists = [el for el in shape_el if _local(el.tag) == "drawText"]
        texts: list[str] = []
        for draw_text in sublists:
            for sub in draw_text:
                if _local(sub.tag) == "subList":
                    texts.append(container_text(sub, state))
        has_image = any(_local(el.tag) in {"pic", "img"} for el in shape_el.iter())
        if not texts or has_image:
            incomplete = True
            if texts:
                return "\n".join(texts) + _GAP
            return _GAP
        return "\n".join(part for part in texts if part)

    def extract_ctrl_inline(
        ctrl_el: ET.Element,
        state: dict[str, int],
        *,
        extras: list[tuple[str, ET.Element]] | None = None,
    ) -> str:
        nonlocal incomplete
        parts: list[str] = []
        for child in ctrl_el:
            tag = _local(child.tag)
            if tag in _SAFE_CTRL_TAGS:
                continue
            if tag == "hiddenComment":
                parts.append(_GAP)
                continue
            if tag in {"header", "footer", "footNote", "endNote"}:
                sub = next((c for c in child if _local(c.tag) == "subList"), None)
                if sub is not None:
                    if extras is not None:
                        extras.append((tag, sub))
                    else:
                        text = container_text(sub, state)
                        if text:
                            parts.append("\n" + text + "\n")
                continue
            if any(_local(desc.tag) in {"t", "tbl", "pic", "img", "subList"} for desc in child.iter()):
                incomplete = True
                parts.append(_GAP)
        return "".join(parts)

    def row_text(tr_el: ET.Element, state: dict[str, int]) -> str:
        cells: list[str] = []
        for cell in tr_el:
            if _local(cell.tag) != "tc":
                continue
            sub_texts = [container_text(sub, state) for sub in cell if _local(sub.tag) == "subList"]
            cells.append("\n".join(part for part in sub_texts if part))
        return " | ".join(cells) if any(cell.replace(_GAP, "").strip() for cell in cells) else ""

    def table_text(tbl_el: ET.Element, state: dict[str, int]) -> str:
        rows = [row_text(tr, state) for tr in tbl_el if _local(tr.tag) == "tr"]
        return "\n".join(row for row in rows if row)

    def paragraph_text_inline(p_el: ET.Element, state: dict[str, int]) -> str:
        nonlocal incomplete
        parts: list[str] = []
        for child in p_el:
            tag = _local(child.tag)
            if tag == "linesegarray":
                continue
            if tag != "run":
                if any(_local(desc.tag) in {"t", "tbl", "pic", "img"} for desc in child.iter()):
                    incomplete = True
                    parts.append(_GAP)
                continue
            for item in child:
                item_tag = _local(item.tag)
                if item_tag == "t":
                    parts.append(extract_text_node(item, state))
                elif item_tag == "ctrl":
                    parts.append(extract_ctrl_inline(item, state))
                elif item_tag == "tbl":
                    text = table_text(item, state)
                    if text:
                        parts.append("\n" + text + "\n")
                elif item_tag in _SHAPE_TAGS:
                    text = extract_shape_text(item, state)
                    if text:
                        parts.append("\n" + text + "\n")
                elif item_tag == "equation":
                    expr = _linear_equation(item)
                    if expr is None:
                        incomplete = True
                        parts.append(_GAP)
                    else:
                        parts.append(" " + expr + " ")
                elif item_tag in _UNREADABLE_TAGS:
                    incomplete = True
                    parts.append(_GAP)
                elif item_tag not in _SAFE_RUN_METADATA:
                    if any(_local(desc.tag) in {"t", "tbl", "pic", "img", "subList"} for desc in item.iter()):
                        incomplete = True
                        parts.append(_GAP)
        return "".join(parts).strip()

    def container_text(container: ET.Element, state: dict[str, int]) -> str:
        parts: list[str] = []
        for node in container:
            tag = _local(node.tag)
            if tag == "p":
                text = paragraph_text_inline(node, state)
                if text:
                    parts.append(text)
            elif tag == "tbl":
                text = table_text(node, state)
                if text:
                    parts.append(text)
        return "\n".join(part for part in parts if part)

    def extract_blocks(
        container: ET.Element,
        para_prefix: str,
        table_prefix: str,
        *,
        extras: list[tuple[str, ET.Element]] | None = None,
    ) -> None:
        nonlocal incomplete
        paragraph_number = 0
        table_number = 0

        def emit_paragraph(chunks: list[str]) -> None:
            nonlocal paragraph_number
            raw = "".join(chunks)
            if raw.replace(_GAP, "").strip():
                paragraph_number += 1
                add_text(f"{para_prefix} 문단 {paragraph_number}", raw.strip())

        for node in container:
            tag = _local(node.tag)
            if tag == "tbl":
                table_number += 1
                for row_idx, tr in enumerate((c for c in node if _local(c.tag) == "tr"), start=1):
                    text = row_text(tr, {"deleting": 0})
                    if text:
                        add_text(f"{table_prefix}표 {table_number} {row_idx}행", text)
                continue
            if tag != "p":
                continue

            state = {"deleting": 0}
            chunks: list[str] = []
            for child in node:
                child_tag = _local(child.tag)
                if child_tag == "linesegarray":
                    continue
                if child_tag != "run":
                    if any(_local(desc.tag) in {"t", "tbl", "pic", "img"} for desc in child.iter()):
                        incomplete = True
                        chunks.append(_GAP)
                    continue
                for item in child:
                    item_tag = _local(item.tag)
                    if item_tag == "t":
                        chunks.append(extract_text_node(item, state))
                    elif item_tag == "ctrl":
                        chunks.append(extract_ctrl_inline(item, state, extras=extras))
                    elif item_tag == "tbl":
                        emit_paragraph(chunks)
                        chunks = []
                        table_number += 1
                        for row_idx, tr in enumerate((c for c in item if _local(c.tag) == "tr"), start=1):
                            text = row_text(tr, {"deleting": 0})
                            if text:
                                add_text(f"{table_prefix}표 {table_number} {row_idx}행", text)
                    elif item_tag in _SHAPE_TAGS:
                        text = extract_shape_text(item, state)
                        if text:
                            chunks.append("\n" + text + "\n")
                    elif item_tag == "equation":
                        expr = _linear_equation(item)
                        if expr is None:
                            incomplete = True
                            chunks.append(_GAP)
                        else:
                            chunks.append(" " + expr + " ")
                    elif item_tag in _UNREADABLE_TAGS:
                        incomplete = True
                        chunks.append(_GAP)
                    elif item_tag not in _SAFE_RUN_METADATA:
                        if any(_local(desc.tag) in {"t", "tbl", "pic", "img", "subList"} for desc in item.iter()):
                            incomplete = True
                            chunks.append(_GAP)
            emit_paragraph(chunks)

    extra_labels = {
        "header": "머리글",
        "footer": "바닥글",
        "footNote": "각주",
        "endNote": "미주",
    }
    for sec_idx, sec_root in sections:
        extras: list[tuple[str, ET.Element]] = []
        section_prefix = f"{sec_idx}구역 " if multi_section else ""
        extract_blocks(sec_root, f"{section_prefix}본문", section_prefix, extras=extras)

        counts: dict[str, int] = {}
        for kind, sub in extras:
            counts[kind] = counts.get(kind, 0) + 1
            base = f"{sec_idx}구역 {extra_labels[kind]}"
            label = f"{base} {counts[kind]}" if counts[kind] > 1 else base
            extract_blocks(sub, label, f"{label} ")

    if blocks and incomplete and not any(block.has_unreadable_content for block in blocks):
        blocks[0].has_unreadable_content = True
    return blocks
