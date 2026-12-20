"""Extract text and stable source locations from HWP 5.0 (OLE2) documents."""

from __future__ import annotations

import re
import struct
import zlib
from dataclasses import dataclass
from io import BytesIO

from .analysis import DocumentBlock


OLE2_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
HWP_FILE_HEADER_SIGNATURE = b"HWP Document File"

_GAP = "\0"
_TAG_DISTRIBUTE_DOC_DATA = 28
_TAG_PARA_HEADER = 66
_TAG_PARA_TEXT = 67
_TAG_CTRL_HEADER = 71
_TAG_LIST_HEADER = 72
_TAG_TABLE = 77
_TAG_SHAPE_PICTURE = 85
_TAG_SHAPE_OLE = 86
_TAG_EQEDIT = 87

_INLINE_CONTROLS = frozenset({4, 5, 6, 7, 8, 9, 19, 20})
_EXTENDED_CONTROLS = frozenset({1, 2, 3, 11, 12, 14, 15, 16, 17, 18, 21, 22, 23})
_SAFE_METADATA_CTRLS = frozenset({
    "secd", "cold", "pgnp", "pghd", "nwno", "atno", "bokm", "idxm", "pgct", "tcst",
})
_SECTION_STREAM = re.compile(r"^Section(\d+)$", re.IGNORECASE)
_COMPLEX_EQUATION_TOKENS = re.compile(
    r"[{}\n]|\b(?:over|atop|from|to|matrix|dmatrix|pmatrix|bmatrix|cases|pile|lpile|rpile|sqrt|int|sum|prod|lim)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _Record:
    tag: int
    level: int
    payload: bytes


def is_hwp5_container(data: bytes) -> bool:
    """Return True if data is an OLE2 container with an HWP 5.0 FileHeader stream."""
    if not data.startswith(OLE2_SIGNATURE):
        return False
    try:
        import olefile
    except ImportError:
        return False
    try:
        with olefile.OleFileIO(BytesIO(data)) as ole:
            if not ole.exists("FileHeader"):
                return False
            header = ole.openstream("FileHeader").read(32)
            return header.startswith(HWP_FILE_HEADER_SIGNATURE)
    except Exception:
        return False


def _msvc_mask(seed: int) -> bytes:
    state = seed & 0xFFFFFFFF

    def rand() -> int:
        nonlocal state
        state = (state * 214013 + 2531011) & 0xFFFFFFFF
        return (state >> 16) & 0x7FFF

    mask = bytearray(256)
    repeat = 0
    value = 0
    for index in range(256):
        if repeat == 0:
            value = rand() & 0xFF
            repeat = (rand() & 0x0F) + 1
        mask[index] = value
        repeat -= 1
    return bytes(mask)


def _decrypt_view_text(raw: bytes) -> bytes:
    from .document_parser import DocumentParseError

    if len(raw) < 260:
        raise DocumentParseError("DOCUMENT_PARSE_FAILED", "배포용 HWP 스트림 헤더가 올바르지 않습니다.")
    hdr = struct.unpack_from("<I", raw, 0)[0]
    tag = hdr & 0x3FF
    size = (hdr >> 20) & 0xFFF
    if tag != _TAG_DISTRIBUTE_DOC_DATA or size != 256:
        raise DocumentParseError("DOCUMENT_PARSE_FAILED", "배포용 HWP 암호화 헤더를 확인할 수 없습니다.")

    payload = bytearray(raw[4:260])
    seed = struct.unpack_from("<I", payload, 0)[0]
    mask = _msvc_mask(seed)
    for index in range(4, 256):
        payload[index] ^= mask[index]
    offset = 4 + (seed & 0x0F)
    key = bytes(payload[offset : offset + 16])

    ciphertext = raw[260:]
    if not ciphertext or len(ciphertext) % 16 != 0:
        raise DocumentParseError("DOCUMENT_PARSE_FAILED", "배포용 HWP 본문 크기가 올바르지 않습니다.")

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return decryptor.update(ciphertext) + decryptor.finalize()


def _parse_records(raw: bytes) -> list[_Record]:
    records: list[_Record] = []
    pos = 0
    length = len(raw)
    while pos + 4 <= length:
        hdr = struct.unpack_from("<I", raw, pos)[0]
        pos += 4
        tag = hdr & 0x3FF
        level = (hdr >> 10) & 0x3FF
        size = (hdr >> 20) & 0xFFF
        if tag == 0 and size == 0:
            break
        if size == 0xFFF:
            if pos + 4 > length:
                break
            size = struct.unpack_from("<I", raw, pos)[0]
            pos += 4
        if pos + size > length:
            break
        records.append(_Record(tag=tag, level=level, payload=raw[pos : pos + size]))
        pos += size
    return records


def _ctrl_id(payload: bytes) -> str:
    if len(payload) < 4:
        return ""
    return payload[:4][::-1].decode("latin1")


def _decode_para_text(payload: bytes) -> list[tuple[str, str]]:
    """Return a stream of ('text', str) and ('ctrl', ctrl_id_or_code) tokens."""
    tokens: list[tuple[str, str]] = []
    text_buf: list[str] = []
    pos = 0
    length = len(payload) - (len(payload) % 2)

    def flush() -> None:
        if text_buf:
            tokens.append(("text", "".join(text_buf)))
            text_buf.clear()

    while pos < length:
        code = struct.unpack_from("<H", payload, pos)[0]
        if code in _INLINE_CONTROLS:
            if code == 9:
                text_buf.append("\t")
            pos += 16
            continue
        if code in _EXTENDED_CONTROLS:
            cid = ""
            if pos + 6 <= length:
                cid = payload[pos + 2 : pos + 6][::-1].decode("latin1")
            flush()
            tokens.append(("ctrl", cid if cid.strip("\x00") else f"#{code}"))
            pos += 16
            continue
        if code == 0:
            pos += 2
            continue
        if code == 10:
            text_buf.append("\n")
            pos += 2
            continue
        if code == 13:
            pos += 2
            continue
        if code == 24:
            text_buf.append("-")
            pos += 2
            continue
        if code in (30, 31):
            text_buf.append(" ")
            pos += 2
            continue
        if code < 32:
            pos += 2
            continue
        if 0xD800 <= code <= 0xDFFF:
            # A supplementary bullet spans two UTF-16 units. Never consume a
            # following control or join evidence across an unpaired surrogate.
            if code <= 0xDBFF and pos + 4 <= length:
                low = struct.unpack_from("<H", payload, pos + 2)[0]
                if 0xDC00 <= low <= 0xDFFF:
                    text_buf.append(payload[pos : pos + 4].decode("utf-16-le"))
                    pos += 4
                    continue
            text_buf.append(_GAP)
        else:
            text_buf.append(chr(code))
        pos += 2

    flush()
    return tokens


def _extract_eqedit(records: list[_Record]) -> str | None:
    for rec in records:
        if rec.tag == _TAG_EQEDIT and len(rec.payload) >= 6:
            char_count = struct.unpack_from("<H", rec.payload, 4)[0]
            end = 6 + char_count * 2
            if end <= len(rec.payload):
                script = rec.payload[6:end].decode("utf-16-le", errors="replace").strip()
                if script and not _COMPLEX_EQUATION_TOKENS.search(script):
                    return script
    return None


def _split_paragraphs(records: list[_Record], base_level: int) -> list[list[_Record]]:
    groups: list[list[_Record]] = []
    current: list[_Record] = []
    for rec in records:
        if rec.tag == _TAG_PARA_HEADER and rec.level == base_level:
            if current:
                groups.append(current)
            current = [rec]
        elif current:
            current.append(rec)
    if current:
        groups.append(current)
    return groups


def _split_direct_controls(para_records: list[_Record], ctrl_level: int) -> list[tuple[str, int, list[_Record]]]:
    controls: list[tuple[str, int, list[_Record]]] = []
    index = 0
    total = len(para_records)
    while index < total:
        rec = para_records[index]
        if rec.tag == _TAG_CTRL_HEADER and rec.level == ctrl_level:
            cid = _ctrl_id(rec.payload)
            end = index + 1
            while end < total and para_records[end].level > ctrl_level:
                end += 1
            controls.append((cid, ctrl_level, para_records[index + 1 : end]))
            index = end
        else:
            index += 1
    return controls


def _table_rows(ctrl_level: int, subtree: list[_Record]) -> list[tuple[int, list[list[_Record]]]]:
    """Group cell record slices by physical row index."""
    cell_level = ctrl_level + 1
    row_counts: list[int] = []
    for rec in subtree:
        if rec.tag == _TAG_TABLE and rec.level == cell_level and len(rec.payload) >= 8:
            row_count = struct.unpack_from("<H", rec.payload, 4)[0]
            if len(rec.payload) >= 18 + row_count * 2:
                row_counts = list(struct.unpack_from(f"<{row_count}H", rec.payload, 18))
            break

    cells: list[tuple[int | None, int | None, list[_Record]]] = []
    index = 0
    total = len(subtree)
    while index < total:
        rec = subtree[index]
        if rec.tag == _TAG_LIST_HEADER and rec.level == cell_level:
            col_addr: int | None = None
            row_addr: int | None = None
            if len(rec.payload) >= 12:
                col_addr, row_addr = struct.unpack_from("<HH", rec.payload, 8)
            end = index + 1
            while end < total and not (subtree[end].tag == _TAG_LIST_HEADER and subtree[end].level == cell_level):
                end += 1
            cells.append((row_addr, col_addr, subtree[index + 1 : end]))
            index = end
        else:
            index += 1

    if not cells:
        return []

    if row_counts and sum(row_counts) == len(cells):
        grouped = []
        cursor = 0
        for row_number, count in enumerate(row_counts, 1):
            row_slice = cells[cursor : cursor + count]
            grouped.append((row_number, [cell_recs for _, _, cell_recs in row_slice]))
            cursor += count
        return grouped

    by_row: dict[int, list[tuple[int, int, list[_Record]]]] = {}
    for order, (row_addr, col_addr, cell_recs) in enumerate(cells):
        row_key = row_addr if row_addr is not None else order
        col_key = col_addr if col_addr is not None else order
        by_row.setdefault(row_key, []).append((col_key, order, cell_recs))
    return [
        (row + 1, [records for _, _, records in sorted(row_cells, key=lambda item: (item[0], item[1]))])
        for row, row_cells in sorted(by_row.items())
    ]


def parse_hwp(data: bytes) -> list[DocumentBlock]:
    """Extract paragraphs, tables, headers, footers, notes and text boxes from an HWP 5.0 file."""
    from .document_parser import DocumentParseError

    import olefile

    with olefile.OleFileIO(BytesIO(data)) as ole:
        if not ole.exists("FileHeader"):
            raise DocumentParseError("DOCUMENT_PARSE_FAILED", "HWP 파일 헤더를 찾을 수 없습니다.")
        header = ole.openstream("FileHeader").read()
        if len(header) < 40 or not header.startswith(HWP_FILE_HEADER_SIGNATURE):
            raise DocumentParseError("DOCUMENT_PARSE_FAILED", "올바른 HWP 5.0 형식이 아닙니다.")

        flags = struct.unpack_from("<I", header, 36)[0]
        compressed = bool(flags & 0x01)
        encrypted = bool(flags & 0x02)
        distributed = bool(flags & 0x04)
        drm = bool(flags & 0x10)
        if encrypted or drm:
            raise DocumentParseError("ENCRYPTED_DOCUMENT", "암호화 또는 DRM 보호된 HWP를 열 수 없습니다.")

        storage_name = "ViewText" if distributed else "BodyText"
        section_entries: list[tuple[int, list[str]]] = []
        for entry in ole.listdir(streams=True, storages=False):
            if len(entry) == 2 and entry[0] == storage_name:
                match = _SECTION_STREAM.match(entry[1])
                if match:
                    section_entries.append((int(match.group(1)), entry))
        section_entries.sort()
        if not section_entries:
            raise DocumentParseError("DOCUMENT_PARSE_FAILED", "HWP 본문 구역을 찾을 수 없습니다.")

        section_records: list[list[_Record]] = []
        for _, entry in section_entries:
            raw = ole.openstream(entry).read()
            if distributed:
                raw = _decrypt_view_text(raw)
            if compressed:
                raw = zlib.decompress(raw, -15)
            section_records.append(_parse_records(raw))

    blocks: list[DocumentBlock] = []
    incomplete = False
    multi_section = len(section_records) > 1

    def paragraph_tokens(payload: bytes) -> list[tuple[str, str]]:
        nonlocal incomplete
        tokens = _decode_para_text(payload)
        # An entirely damaged paragraph leaves no block to carry an inline gap.
        if any(kind == "text" and _GAP in value for kind, value in tokens):
            incomplete = True
        return tokens

    def add_text(locator: str, text: str, previous_locator: str | None = None) -> None:
        fragments = [part.strip() for part in text.split(_GAP) if part.strip()]
        for index, part in enumerate(fragments, start=1):
            location = f"{locator} · 조각 {index}" if len(fragments) > 1 else locator
            block = DocumentBlock(locator=location, text=part)
            if previous_locator and previous_locator != locator:
                block.record_previous_locator(previous_locator + location[len(locator):])
            if _GAP in text:
                block.mark_inline_gap()
            blocks.append(block)

    def extract_gso_text(ctrl_level: int, subtree: list[_Record]) -> str:
        nonlocal incomplete
        has_media = any(rec.tag in (_TAG_SHAPE_PICTURE, _TAG_SHAPE_OLE) for rec in subtree)
        texts: list[str] = []
        index = 0
        total = len(subtree)
        while index < total:
            rec = subtree[index]
            if rec.tag == _TAG_LIST_HEADER:
                list_level = rec.level
                end = index + 1
                while end < total and not (subtree[end].tag == _TAG_LIST_HEADER and subtree[end].level <= list_level):
                    if subtree[end].level < list_level:
                        break
                    end += 1
                slice_recs = subtree[index + 1 : end]
                para_level = min((r.level for r in slice_recs if r.tag == _TAG_PARA_HEADER), default=list_level)
                text = records_to_text(slice_recs, para_level)
                if text:
                    texts.append(text)
                index = end
            else:
                index += 1
        if has_media or not texts:
            incomplete = True
            return ("\n".join(texts) + _GAP) if texts else _GAP
        return "\n".join(texts)

    def extract_control_inline(
        cid: str,
        ctrl_level: int,
        subtree: list[_Record],
        *,
        extras: list[tuple[str, int, list[_Record]]] | None = None,
    ) -> str:
        nonlocal incomplete
        if cid in _SAFE_METADATA_CTRLS or cid.startswith("%"):
            return ""
        if cid == "tcmt":
            return _GAP
        if cid in {"head", "foot", "fn  ", "en  "}:
            list_level = ctrl_level + 1
            body = [rec for rec in subtree if not (rec.tag == _TAG_LIST_HEADER and rec.level == list_level)]
            para_level = min((r.level for r in body if r.tag == _TAG_PARA_HEADER), default=list_level)
            if extras is not None:
                extras.append((cid, para_level, body))
                return ""
            text = records_to_text(body, para_level)
            return f"\n{text}\n" if text else ""
        if cid == "tbl ":
            rows = table_to_rows(ctrl_level, subtree)
            text = "\n".join(row for _, row in rows if row)
            return f"\n{text}\n" if text else ""
        if cid == "gso ":
            text = extract_gso_text(ctrl_level, subtree)
            return f"\n{text}\n" if text and text != _GAP else text
        if cid == "eqed":
            expr = _extract_eqedit(subtree)
            if expr is None:
                incomplete = True
                return _GAP
            return f" {expr} "
        if any(rec.tag in (_TAG_PARA_TEXT, _TAG_LIST_HEADER, _TAG_SHAPE_PICTURE, _TAG_SHAPE_OLE) for rec in subtree):
            incomplete = True
            return _GAP
        return ""

    def table_to_rows(ctrl_level: int, subtree: list[_Record]) -> list[tuple[int, str]]:
        cell_level = ctrl_level + 1
        rows = []
        for row_number, row_cells in _table_rows(ctrl_level, subtree):
            cell_texts = [records_to_text(cell_recs, cell_level) for cell_recs in row_cells]
            if any(text.replace(_GAP, "").strip() for text in cell_texts):
                rows.append((row_number, " | ".join(cell_texts)))
        return rows

    def match_control(
        token_cid: str,
        remaining: list[tuple[str, int, list[_Record]]],
    ) -> tuple[str, int, list[_Record]] | None:
        if not remaining:
            return None
        for index, (cid, _, _) in enumerate(remaining):
            if cid == token_cid:
                return remaining.pop(index)
        if token_cid.startswith("#"):
            return remaining.pop(0)
        return None

    def paragraph_to_text(para_records: list[_Record], base_level: int) -> str:
        ctrl_level = base_level + 1
        controls = _split_direct_controls(para_records, ctrl_level)
        para_text_rec = next(
            (rec for rec in para_records if rec.tag == _TAG_PARA_TEXT and rec.level == ctrl_level),
            None,
        )
        parts: list[str] = []
        if para_text_rec is not None:
            for kind, value in paragraph_tokens(para_text_rec.payload):
                if kind == "text":
                    parts.append(value)
                else:
                    matched = match_control(value, controls)
                    if matched is not None:
                        parts.append(extract_control_inline(matched[0], matched[1], matched[2]))
                    elif value in {"tcmt", "#15"}:
                        parts.append(_GAP)
        for cid, level, subtree in controls:
            parts.append(extract_control_inline(cid, level, subtree))
        return "".join(parts).strip()

    def records_to_text(records: list[_Record], base_level: int) -> str:
        parts = [paragraph_to_text(para, base_level) for para in _split_paragraphs(records, base_level)]
        return "\n".join(part for part in parts if part)

    def extract_blocks(
        records: list[_Record],
        base_level: int,
        para_prefix: str,
        table_prefix: str,
        *,
        extras: list[tuple[str, int, list[_Record]]] | None = None,
    ) -> None:
        paragraph_number = 0
        table_number = 0

        def emit_paragraph(chunks: list[str]) -> None:
            nonlocal paragraph_number
            raw = "".join(chunks)
            if raw.replace(_GAP, "").strip():
                paragraph_number += 1
                add_text(f"{para_prefix} 문단 {paragraph_number}", raw.strip())

        def emit_table(ctrl_level: int, subtree: list[_Record]) -> None:
            nonlocal table_number
            table_number += 1
            prefix = f"{table_prefix}표 {table_number} "
            for old_index, (row_idx, row) in enumerate(table_to_rows(ctrl_level, subtree), start=1):
                add_text(f"{prefix}{row_idx}행", row, f"{prefix}{old_index}행")

        ctrl_level = base_level + 1
        for para_records in _split_paragraphs(records, base_level):
            controls = _split_direct_controls(para_records, ctrl_level)
            para_text_rec = next(
                (rec for rec in para_records if rec.tag == _TAG_PARA_TEXT and rec.level == ctrl_level),
                None,
            )
            chunks: list[str] = []
            if para_text_rec is not None:
                for kind, value in paragraph_tokens(para_text_rec.payload):
                    if kind == "text":
                        chunks.append(value)
                        continue
                    matched = match_control(value, controls)
                    if matched is None:
                        if value in {"tcmt", "#15"}:
                            chunks.append(_GAP)
                        continue
                    cid, level, subtree = matched
                    if cid == "tbl ":
                        emit_paragraph(chunks)
                        chunks = []
                        emit_table(level, subtree)
                    else:
                        chunks.append(extract_control_inline(cid, level, subtree, extras=extras))
            for cid, level, subtree in controls:
                if cid == "tbl ":
                    emit_paragraph(chunks)
                    chunks = []
                    emit_table(level, subtree)
                else:
                    chunks.append(extract_control_inline(cid, level, subtree, extras=extras))
            emit_paragraph(chunks)

    extra_labels = {
        "head": "머리글",
        "foot": "바닥글",
        "fn  ": "각주",
        "en  ": "미주",
    }
    for sec_idx, recs in enumerate(section_records, start=1):
        extras: list[tuple[str, int, list[_Record]]] = []
        section_prefix = f"{sec_idx}구역 " if multi_section else ""
        extract_blocks(recs, 0, f"{section_prefix}본문", section_prefix, extras=extras)

        counts: dict[str, int] = {}
        for cid, list_level, body_recs in extras:
            counts[cid] = counts.get(cid, 0) + 1
            base = f"{sec_idx}구역 {extra_labels[cid]}"
            label = f"{base} {counts[cid]}" if counts[cid] > 1 else base
            extract_blocks(body_recs, list_level, label, f"{label} ")

    if blocks and incomplete and not any(block.has_unreadable_content for block in blocks):
        blocks[0].has_unreadable_content = True
    return blocks
