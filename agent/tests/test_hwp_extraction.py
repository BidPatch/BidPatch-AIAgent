"""Exercise HWP 5.0 (OLE2) parsing, ViewText decryption, and HWP/HWPX mismatch handling."""

import json
import struct
import unittest
import zlib

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from agent.analysis import Document as SourceDocument, DocumentReader, Snapshot
from agent.deadline_text import filing_dates
from agent.document_parser import DocumentParseError, parse_document
from agent.hwp_parser import HWP_FILE_HEADER_SIGNATURE, _msvc_mask
from test_hwpx_extraction import build_hwpx


def _record(tag: int, level: int, payload: bytes = b"") -> bytes:
    size = len(payload)
    if size < 0xFFF:
        header = struct.pack("<I", (tag & 0x3FF) | ((level & 0x3FF) << 10) | (size << 20))
    else:
        header = struct.pack("<II", (tag & 0x3FF) | ((level & 0x3FF) << 10) | (0xFFF << 20), size)
    return header + payload


def _ext_ctrl(code: int, ctrl_id: str) -> bytes:
    raw_id = ctrl_id.encode("latin1")[::-1]
    return struct.pack("<H", code) + raw_id + b"\x00" * 8 + struct.pack("<H", code)


def _inline_ctrl(code: int) -> bytes:
    return struct.pack("<H", code) + b"\x00" * 12 + struct.pack("<H", code)


def _para_text(*parts: str | bytes) -> bytes:
    out = bytearray()
    for part in parts:
        if isinstance(part, str):
            out.extend(part.encode("utf-16-le"))
        else:
            out.extend(part)
    out.extend(struct.pack("<H", 13))
    return bytes(out)


def _para(level: int, text_payload: bytes | None, controls: list[bytes] | None = None) -> bytes:
    out = bytearray(_record(66, level, b"\x00" * 22))
    if text_payload is not None:
        out.extend(_record(67, level + 1, text_payload))
    for ctrl in controls or []:
        out.extend(ctrl)
    return bytes(out)


def _table_ctrl(ctrl_level: int, rows: list[list[bytes]]) -> bytes:
    row_counts = [len(row) for row in rows]
    max_cols = max(row_counts, default=0)
    table_payload = struct.pack("<IHH5H", 0, len(rows), max_cols, 0, 0, 0, 0, 0) + struct.pack(
        f"<{len(rows)}H", *row_counts
    )
    out = bytearray(_record(71, ctrl_level, b"tbl "[::-1] + b"\x00" * 4))
    out.extend(_record(77, ctrl_level + 1, table_payload))
    for r_idx, row in enumerate(rows):
        for c_idx, cell_body in enumerate(row):
            list_hdr = struct.pack("<HI6H", 1, 0, 0, c_idx, r_idx, 1, 1, 0)
            out.extend(_record(72, ctrl_level + 1, list_hdr))
            out.extend(cell_body)
    return bytes(out)


def _pad_sector(data: bytes, sector_size: int = 512) -> bytes:
    rem = len(data) % sector_size
    return data if rem == 0 else data + b"\x00" * (sector_size - rem)


def _dir_entry(
    name: str,
    entry_type: int,
    *,
    left: int = 0xFFFFFFFF,
    right: int = 0xFFFFFFFF,
    child: int = 0xFFFFFFFF,
    start_sec: int = 0,
    size: int = 0,
) -> bytes:
    encoded = (name + "\x00").encode("utf-16-le")
    entry = bytearray(128)
    entry[: len(encoded)] = encoded
    struct.pack_into("<H", entry, 64, len(encoded))
    entry[66] = entry_type  # 5=Root, 1=Storage, 2=Stream
    entry[67] = 1  # Black
    struct.pack_into("<III", entry, 68, left, right, child)
    struct.pack_into("<II", entry, 116, start_sec, size)
    return bytes(entry)


def _build_ole2(root_streams: dict[str, bytes], storage_name: str, sub_streams: dict[str, bytes]) -> bytes:
    """Build a valid OLE2 CFBF container with MiniStream for streams < 4096 bytes."""
    sector_size = 512
    mini_size = 64
    mini_cutoff = 4096
    data_sectors: list[bytes] = [b""]  # sector 0 = FAT
    fat: list[int] = [0xFFFFFFFD]  # FATSECT
    mini_sectors: list[bytes] = []
    minifat: list[int] = []

    def allocate_regular(blob: bytes) -> tuple[int, int]:
        if not blob:
            return 0xFFFFFFFE, 0
        padded = _pad_sector(blob, sector_size)
        count = len(padded) // sector_size
        first = len(data_sectors)
        for i in range(count):
            data_sectors.append(padded[i * sector_size : (i + 1) * sector_size])
            fat.append(first + i + 1 if i + 1 < count else 0xFFFFFFFE)
        return first, len(blob)

    def allocate_stream(blob: bytes) -> tuple[int, int]:
        if not blob:
            return 0xFFFFFFFE, 0
        if len(blob) >= mini_cutoff:
            return allocate_regular(blob)
        padded = _pad_sector(blob, mini_size)
        count = len(padded) // mini_size
        first = len(mini_sectors)
        for i in range(count):
            mini_sectors.append(padded[i * mini_size : (i + 1) * mini_size])
            minifat.append(first + i + 1 if i + 1 < count else 0xFFFFFFFE)
        return first, len(blob)

    stream_meta = [(name, *allocate_stream(blob)) for name, blob in root_streams.items()]
    sub_meta = [(name, *allocate_stream(blob)) for name, blob in sub_streams.items()]

    ministream_blob = b"".join(mini_sectors)
    root_start, root_size = allocate_regular(ministream_blob) if ministream_blob else (0xFFFFFFFE, 0)
    if minifat:
        mf_padded = minifat + [0xFFFFFFFF] * (((sector_size // 4) - (len(minifat) % (sector_size // 4))) % (sector_size // 4))
        first_minifat, _ = allocate_regular(struct.pack(f"<{len(mf_padded)}I", *mf_padded))
        num_minifat = len(mf_padded) // (sector_size // 4)
    else:
        first_minifat, num_minifat = 0xFFFFFFFE, 0

    entries: list[bytes] = []
    storage_idx = 1 + len(stream_meta)
    first_sub_idx = storage_idx + 1 if sub_meta else 0xFFFFFFFF

    entries.append(_dir_entry("Root Entry", 5, child=1, start_sec=root_start, size=root_size))
    for i, (name, start, sz) in enumerate(stream_meta, start=1):
        entries.append(_dir_entry(name, 2, right=i + 1, start_sec=start, size=sz))
    entries.append(_dir_entry(storage_name, 1, child=first_sub_idx, start_sec=0, size=0))
    for offset, (name, start, sz) in enumerate(sub_meta):
        idx = first_sub_idx + offset
        right = idx + 1 if offset + 1 < len(sub_meta) else 0xFFFFFFFF
        entries.append(_dir_entry(name, 2, right=right, start_sec=start, size=sz))

    first_dir_sec, _ = allocate_regular(b"".join(entries))

    fat_entries = fat + [0xFFFFFFFF] * ((sector_size // 4) - len(fat))
    data_sectors[0] = struct.pack(f"<{sector_size // 4}I", *fat_entries)

    header = bytearray(512)
    header[0:8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    struct.pack_into("<HH", header, 24, 0x003E, 0x0003)
    struct.pack_into("<HHH", header, 28, 0xFFFE, 9, 6)
    struct.pack_into("<III", header, 44, 1, first_dir_sec, 0)
    struct.pack_into("<IIII", header, 56, mini_cutoff, first_minifat, num_minifat, 0xFFFFFFFE)
    struct.pack_into("<I", header, 72, 0)
    difat = [0] + [0xFFFFFFFF] * 108
    struct.pack_into("<109I", header, 76, *difat)

    return bytes(header) + b"".join(data_sectors)


def _encrypt_view_text(plain_section: bytes, *, seed: int = 0x12345678, key: bytes = b"0123456789ABCDEF") -> bytes:
    payload = bytearray(256)
    struct.pack_into("<I", payload, 0, seed)
    offset = 4 + (seed & 0x0F)
    payload[offset : offset + 16] = key
    mask = _msvc_mask(seed)
    for i in range(4, 256):
        payload[i] ^= mask[i]
    dist_record = _record(28, 0, bytes(payload))

    padded = plain_section
    rem = len(padded) % 16
    if rem != 0:
        padded += b"\x00" * (16 - rem)
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return dist_record + encryptor.update(padded) + encryptor.finalize()


def build_hwp(
    sections: list[bytes],
    *,
    compressed: bool = True,
    encrypted: bool = False,
    distributed: bool = False,
    drm: bool = False,
) -> bytes:
    flags = (1 if compressed else 0) | (2 if encrypted else 0) | (4 if distributed else 0) | (16 if drm else 0)
    fh = bytearray(256)
    fh[: len(HWP_FILE_HEADER_SIGNATURE)] = HWP_FILE_HEADER_SIGNATURE
    struct.pack_into("<4BI", fh, 32, 0, 1, 1, 5, flags)

    storage = "ViewText" if distributed else "BodyText"
    sub_streams: dict[str, bytes] = {}
    for index, raw in enumerate(sections):
        body = zlib.compress(raw)[2:-4] if compressed else raw
        if distributed:
            body = _encrypt_view_text(body)
        sub_streams[f"Section{index}"] = body
    return _build_ole2({"FileHeader": bytes(fh)}, storage, sub_streams)


class HwpExtractionTests(unittest.TestCase):
    def test_supplementary_bullets_survive_extraction_and_json(self):
        # These private-use characters occur in the R26BK01767164 HWP.
        title = "\U000f03da 제안요청서 • \uf06d"
        cell = "\U000f012b 제출 요건"
        table = _table_ctrl(1, [[_para(2, _para_text(cell, _inline_ctrl(9), "필수"))]])
        section = _para(0, _para_text(title, _ext_ctrl(11, "tbl "), "별첨\U000f0099"), [table])
        blocks = parse_document(build_hwp([section]), "제안요청서.hwp")
        self.assertEqual([json.loads(block.model_dump_json()) for block in blocks], [
            {"locator": "본문 문단 1", "text": title},
            {"locator": "표 1 1행", "text": cell + "\t필수"},
            {"locator": "본문 문단 2", "text": "별첨\U000f0099"},
        ])
        self.assertFalse(any(block.has_unreadable_content for block in blocks))

    def test_unpaired_surrogates_preserve_controls_and_separate_evidence(self):
        high, low = struct.pack("<H", 0xDB80), struct.pack("<H", 0xDFDA)
        table = _table_ctrl(1, [[_para(2, _para_text("자격 요건"))]])
        section = _para(0, _para_text("실적 1", high, _ext_ctrl(11, "tbl "), low, "2건"), [table])
        section += _para(0, _para_text("배점 1", high, "0점", low, "\U0001f539 필수"))
        blocks = parse_document(build_hwp([section]), "제안요청서.hwp")
        self.assertEqual([block.text for block in blocks], [
            "실적 1", "자격 요건", "2건", "배점 1", "0점", "\U0001f539 필수",
        ])
        self.assertEqual([block.has_inline_gap for block in blocks], [True, False, True, True, True, True])

    def test_surrogate_only_paragraph_cannot_count_as_readable_text(self):
        damaged = _para(0, struct.pack("<H", 0xD800))
        with self.assertRaises(DocumentParseError) as err:
            parse_document(build_hwp([damaged]), "손상.hwp")
        self.assertEqual(err.exception.code, "DOCUMENT_TEXT_UNAVAILABLE")

        section = damaged + _para(0, _para_text("제출 서류"))
        (block,) = parse_document(build_hwp([section]), "부분손상.hwp")
        self.assertEqual(block.text, "제출 서류")
        self.assertTrue(block.has_unreadable_content)
        self.assertFalse(block.has_inline_gap)

    def test_paragraphs_tables_nested_tables_and_deadlines(self):
        nested_table = _table_ctrl(3, [[_para(4, _para_text("실적 2건"))]])
        table = _table_ctrl(
            1,
            [
                [
                    _para(2, _para_text("제안서 제출 마감")),
                    _para(2, _para_text("2026-12-24")),
                    _para(2, _para_text("17:00")),
                ],
                [
                    _para(2, _para_text("증빙", _ext_ctrl(11, "tbl ")), [nested_table]),
                    _para(2, _para_text("필수", _inline_ctrl(9), "제출")),
                ],
            ],
        )
        section = (
            _para(0, _para_text("입찰 공고문"))
            + _para(0, _para_text(_ext_ctrl(11, "tbl ")), [table])
            + _para(0, _para_text("마무리 안내"))
        )
        blocks = parse_document(build_hwp([section]), "공고문.hwp")
        self.assertEqual([(b.locator, b.text) for b in blocks], [
            ("본문 문단 1", "입찰 공고문"),
            ("표 1 1행", "제안서 제출 마감 | 2026-12-24 | 17:00"),
            ("표 1 2행", "증빙\n실적 2건 | 필수\t제출"),
            ("본문 문단 2", "마무리 안내"),
        ])
        self.assertFalse(any(b.has_unreadable_content for b in blocks))

        dates = list(filing_dates([(b.locator, b.text) for b in blocks]))
        self.assertEqual(len(dates), 1)
        self.assertEqual(dates[0].subject, "proposal")
        self.assertEqual(dates[0].value.isoformat(), "2026-12-24T17:00:00+09:00")

    def test_multi_section_and_headers_footers_footnotes_textbox_equations(self):
        header_ctrl = _record(71, 1, b"head"[::-1]) + _record(72, 2, b"\x00" * 8) + _para(2, _para_text("공고 머리글"))
        footnote_ctrl = _record(71, 1, b"fn  "[::-1]) + _record(72, 2, b"\x00" * 8) + _para(2, _para_text("각주 조건"))
        textbox_ctrl = _record(71, 1, b"gso "[::-1]) + _record(72, 2, b"\x00" * 8) + _para(2, _para_text("글상자 요건"))
        eq_script = "a + b".encode("utf-16-le")
        eq_ctrl = _record(71, 1, b"eqed"[::-1]) + _record(87, 2, struct.pack("<IH", 0, 5) + eq_script)

        sec0 = _para(
            0,
            _para_text(
                _ext_ctrl(16, "head"),
                _ext_ctrl(17, "fn  "),
                "본문 ",
                _ext_ctrl(11, "gso "),
                " 점수 ",
                _ext_ctrl(11, "eqed"),
            ),
            [header_ctrl, footnote_ctrl, textbox_ctrl, eq_ctrl],
        )
        sec1 = _para(0, _para_text("두 번째 구역"))
        blocks = parse_document(build_hwp([sec0, sec1]), "다중구역.hwp")
        self.assertEqual([(b.locator, b.text) for b in blocks], [
            ("1구역 본문 문단 1", "본문 \n글상자 요건\n 점수  a + b"),
            ("1구역 머리글 문단 1", "공고 머리글"),
            ("1구역 각주 문단 1", "각주 조건"),
            ("2구역 본문 문단 1", "두 번째 구역"),
        ])
        self.assertFalse(any(b.has_unreadable_content for b in blocks))

    def test_hidden_comment_and_picture_split_gaps_and_flag_partial(self):
        hidden_ctrl = _record(71, 1, b"tcmt"[::-1]) + _record(72, 2, b"\x00" * 8) + _para(2, _para_text("숨은 메모 99"))
        pic_ctrl = _record(71, 1, b"gso "[::-1]) + _record(85, 2, b"\x00" * 8)
        section = (
            _para(0, _para_text("정상 문단"))
            + _para(0, _para_text("실적 1", _ext_ctrl(15, "tcmt"), "2건"), [hidden_ctrl])
            + _para(0, _para_text("배점 1", _ext_ctrl(11, "gso "), "0점"), [pic_ctrl])
        )
        blocks = parse_document(build_hwp([section]), "숨김그림.hwp")
        self.assertEqual([b.text for b in blocks], ["정상 문단", "실적 1", "2건", "배점 1", "0점"])
        self.assertEqual([b.has_inline_gap for b in blocks], [False, True, True, True, True])
        source = SourceDocument(document_id="d", name="숨김그림.hwp", blocks=blocks)
        reader = DocumentReader.for_current(Snapshot(notice_number="n", revision="000", documents=[source]))
        self.assertTrue(reader.list_documents()[0]["partial"])

    def test_distribution_viewtext_hwp_decrypts_and_parses(self):
        section = _para(0, _para_text("배포용 공고문 제출 요건 2건"))
        for compressed in (True, False):
            with self.subTest(compressed=compressed):
                data = build_hwp([section], compressed=compressed, distributed=True)
                (block,) = parse_document(data, "배포용공고.hwp")
                self.assertEqual((block.locator, block.text), ("본문 문단 1", "배포용 공고문 제출 요건 2건"))

    def test_encrypted_and_drm_hwp_raise_encrypted_document(self):
        section = _para(0, _para_text("비밀"))
        for kwargs in ({"encrypted": True}, {"drm": True}):
            with self.subTest(**kwargs), self.assertRaises(DocumentParseError) as err:
                parse_document(build_hwp([section], **kwargs), "보호.hwp")
            self.assertEqual(err.exception.code, "ENCRYPTED_DOCUMENT")

    def test_hangul_extension_mismatch_and_extensionless_detection(self):
        hwp_bytes = build_hwp([_para(0, _para_text("실제 HWP5 본문"))])
        hwpx_bytes = build_hwpx(["<hp:p><hp:run><hp:t>실제 HWPX 본문</hp:t></hp:run></hp:p>"])

        # Real G2B pattern: DB file_name ends with .hwpx while bytes are OLE2 HWP 5.0
        (b1,) = parse_document(hwp_bytes, "과업이행요청서.hwpx")
        self.assertEqual(b1.text, "실제 HWP5 본문")

        # Reverse mismatch: .hwp file_name with OWPML ZIP bytes
        (b2,) = parse_document(hwpx_bytes, "제안요청서.hwp")
        self.assertEqual(b2.text, "실제 HWPX 본문")

        # Extensionless body key
        (b3,) = parse_document(hwp_bytes, "opaque-hwp-key")
        self.assertEqual(b3.text, "실제 HWP5 본문")
