"""Exercise HWPX (OWPML) parsing including tables, multi-section, notes and partial flags."""

import unittest
from io import BytesIO
from zipfile import ZipFile

from agent.analysis import Document as SourceDocument, DocumentReader, Snapshot
from agent.deadline_text import filing_dates
from agent.document_parser import DocumentParseError, parse_document


NS = (
    'xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section" '
    'xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"'
)


def build_hwpx(
    sections: list[str],
    *,
    content_hpf: str | None = None,
    manifest_xml: str | None = None,
    include_mimetype: bool = True,
) -> bytes:
    buf = BytesIO()
    with ZipFile(buf, "w") as archive:
        if include_mimetype:
            archive.writestr("mimetype", "application/hwp+zip")
        if manifest_xml is not None:
            archive.writestr("META-INF/manifest.xml", manifest_xml)
        if content_hpf is not None:
            archive.writestr("Contents/content.hpf", content_hpf)
        for index, body in enumerate(sections):
            archive.writestr(f"Contents/section{index}.xml", f"<hs:sec {NS}>{body}</hs:sec>")
    return buf.getvalue()


class HwpxExtractionTests(unittest.TestCase):
    def test_paragraphs_tables_nested_tables_and_deadline_row_format(self):
        xml = """
        <hp:p><hp:run><hp:t>입찰 공고문<hp:fwSpace/>안내</hp:t></hp:run></hp:p>
        <hp:p><hp:run><hp:tbl>
            <hp:tr>
                <hp:tc><hp:subList><hp:p><hp:run><hp:t>제안서 제출 마감</hp:t></hp:run></hp:p></hp:subList></hp:tc>
                <hp:tc><hp:subList><hp:p><hp:run><hp:t>2026-12-24</hp:t></hp:run></hp:p></hp:subList></hp:tc>
                <hp:tc><hp:subList><hp:p><hp:run><hp:t>17:00</hp:t></hp:run></hp:p></hp:subList></hp:tc>
            </hp:tr>
            <hp:tr>
                <hp:tc><hp:subList>
                    <hp:p><hp:run><hp:t>증빙<hp:lineBreak/>세부</hp:t></hp:run></hp:p>
                    <hp:p><hp:run><hp:tbl><hp:tr><hp:tc><hp:subList><hp:p><hp:run><hp:t>실적 2건</hp:t></hp:run></hp:p></hp:subList></hp:tc></hp:tr></hp:tbl></hp:run></hp:p>
                </hp:subList></hp:tc>
                <hp:tc><hp:subList><hp:p><hp:run><hp:t>필수<hp:tab/>제출</hp:t></hp:run></hp:p></hp:subList></hp:tc>
            </hp:tr>
        </hp:tbl></hp:run></hp:p>
        <hp:p><hp:run><hp:t>추가 안내</hp:t></hp:run></hp:p>
        """
        blocks = parse_document(build_hwpx([xml]), "공고문.hwpx")
        self.assertEqual([(b.locator, b.text) for b in blocks], [
            ("본문 문단 1", "입찰 공고문 안내"),
            ("표 1 1행", "제안서 제출 마감 | 2026-12-24 | 17:00"),
            ("표 1 2행", "증빙\n세부\n실적 2건 | 필수\t제출"),
            ("본문 문단 2", "추가 안내"),
        ])
        self.assertFalse(any(b.has_unreadable_content for b in blocks))

        dates = list(filing_dates([(b.locator, b.text) for b in blocks]))
        self.assertEqual(len(dates), 1)
        self.assertEqual(dates[0].subject, "proposal")
        self.assertEqual(dates[0].value.isoformat(), "2026-12-24T17:00:00+09:00")

    def test_multi_section_spine_order_skips_header_xml_and_prefixes_sections(self):
        hpf = """
        <opf:package xmlns:opf="http://www.idpf.org/2007/opf/">
            <opf:manifest>
                <opf:item id="hdr" href="Contents/header.xml"/>
                <opf:item id="s1" href="Contents/section1.xml"/>
                <opf:item id="s0" href="Contents/section0.xml"/>
            </opf:manifest>
            <opf:spine>
                <opf:itemref idref="hdr"/>
                <opf:itemref idref="s1"/>
                <opf:itemref idref="s0"/>
            </opf:spine>
        </opf:package>
        """
        data = build_hwpx(
            [
                "<hp:p><hp:run><hp:t>뒤쪽 섹션</hp:t></hp:run></hp:p>",
                "<hp:p><hp:run><hp:t>앞쪽 섹션</hp:t></hp:run></hp:p>",
            ],
            content_hpf=hpf,
        )
        # Inject Contents/header.xml referenced in spine to verify it is ignored.
        buf = BytesIO()
        with ZipFile(BytesIO(data), "r") as src, ZipFile(buf, "w") as dst:
            for item in src.infolist():
                dst.writestr(item, src.read(item.filename))
            dst.writestr("Contents/header.xml", "<hh:head xmlns:hh='http://www.hancom.co.kr/hwpml/2011/head'/>")

        blocks = parse_document(buf.getvalue(), "다중구역.hwpx")
        self.assertEqual([(b.locator, b.text) for b in blocks], [
            ("1구역 본문 문단 1", "앞쪽 섹션"),
            ("2구역 본문 문단 1", "뒤쪽 섹션"),
        ])

    def test_headers_footers_footnotes_and_shape_textboxes(self):
        xml = """
        <hp:p><hp:run>
            <hp:ctrl>
                <hp:header><hp:subList><hp:p><hp:run><hp:t>과업지시서 머리글</hp:t></hp:run></hp:p></hp:subList></hp:header>
                <hp:footer><hp:subList><hp:p><hp:run><hp:tbl><hp:tr><hp:tc><hp:subList><hp:p><hp:run><hp:t>서식 1호</hp:t></hp:run></hp:p></hp:subList></hp:tc></hp:tr></hp:tbl></hp:run></hp:p></hp:subList></hp:footer>
                <hp:footNote><hp:subList><hp:p><hp:run><hp:t>공동수급 시 협정서 필수</hp:t></hp:run></hp:p></hp:subList></hp:footNote>
            </hp:ctrl>
            <hp:t>본문 내용</hp:t>
            <hp:rect><hp:drawText><hp:subList><hp:p><hp:run><hp:t>글상자 요건</hp:t></hp:run></hp:p></hp:subList></hp:drawText></hp:rect>
        </hp:run></hp:p>
        """
        blocks = parse_document(build_hwpx([xml]), "부가영역.hwpx")
        self.assertEqual([(b.locator, b.text) for b in blocks], [
            ("본문 문단 1", "본문 내용\n글상자 요건"),
            ("1구역 머리글 문단 1", "과업지시서 머리글"),
            ("1구역 바닥글 표 1 1행", "서식 1호"),
            ("1구역 각주 문단 1", "공동수급 시 협정서 필수"),
        ])
        self.assertFalse(any(b.has_unreadable_content for b in blocks))

    def test_hidden_comment_and_track_change_deletion_cannot_join_numbers(self):
        xml = """
        <hp:p><hp:run>
            <hp:t>실적 1</hp:t>
            <hp:ctrl><hp:hiddenComment><hp:subList><hp:p><hp:run><hp:t>내부 메모 99건</hp:t></hp:run></hp:p></hp:subList></hp:hiddenComment></hp:ctrl>
            <hp:t>2건</hp:t>
        </hp:run></hp:p>
        <hp:p><hp:run>
            <hp:t>제출 <hp:deleteBegin/>3부<hp:deleteEnd/>2부</hp:t>
        </hp:run></hp:p>
        <hp:p><hp:run>
            <hp:ctrl><hp:hiddenComment><hp:subList><hp:p><hp:run><hp:t>숨김 전용</hp:t></hp:run></hp:p></hp:subList></hp:hiddenComment></hp:ctrl>
        </hp:run></hp:p>
        """
        blocks = parse_document(build_hwpx([xml]), "숨김삭제.hwpx")
        self.assertEqual([(b.locator, b.text) for b in blocks], [
            ("본문 문단 1 · 조각 1", "실적 1"),
            ("본문 문단 1 · 조각 2", "2건"),
            ("본문 문단 2 · 조각 1", "제출"),
            ("본문 문단 2 · 조각 2", "2부"),
        ])
        self.assertTrue(all(b.has_inline_gap for b in blocks))

    def test_images_and_complex_equations_split_gaps_and_mark_partial(self):
        xml = """
        <hp:p><hp:run><hp:t>정상 문단</hp:t></hp:run></hp:p>
        <hp:p><hp:run>
            <hp:t>배점 1</hp:t>
            <hp:equation><hp:script>a + b</hp:script></hp:equation>
            <hp:t>점</hp:t>
        </hp:run></hp:p>
        <hp:p><hp:run>
            <hp:t>실적 1</hp:t>
            <hp:pic><hp:img/></hp:pic>
            <hp:t>2건</hp:t>
        </hp:run></hp:p>
        <hp:p><hp:run>
            <hp:t>분수</hp:t>
            <hp:equation><hp:script>{1 over 2}</hp:script></hp:equation>
            <hp:t>이상</hp:t>
        </hp:run></hp:p>
        """
        blocks = parse_document(build_hwpx([xml]), "이미지수식.hwpx")
        self.assertEqual([b.text for b in blocks], ["정상 문단", "배점 1 a + b 점", "실적 1", "2건", "분수", "이상"])
        self.assertEqual([b.has_inline_gap for b in blocks], [False, False, True, True, True, True])
        source = SourceDocument(document_id="d", name="이미지수식.hwpx", blocks=blocks)
        reader = DocumentReader.for_current(Snapshot(notice_number="n", revision="000", documents=[source]))
        self.assertTrue(reader.list_documents()[0]["partial"])

    def test_encrypted_empty_and_extensionless_hwpx(self):
        encrypted = build_hwpx(
            ["<hp:p><hp:run><hp:t>비밀</hp:t></hp:run></hp:p>"],
            manifest_xml='<odf:manifest xmlns:odf="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0">'
            '<odf:file-entry><odf:encryption-data/></odf:file-entry></odf:manifest>',
        )
        with self.assertRaises(DocumentParseError) as err:
            parse_document(encrypted, "암호.hwpx")
        self.assertEqual(err.exception.code, "ENCRYPTED_DOCUMENT")

        empty = build_hwpx(["<hp:p><hp:run><hp:t>   </hp:t></hp:run></hp:p>"])
        with self.assertRaises(DocumentParseError) as err:
            parse_document(empty, "빈문서.hwpx")
        self.assertEqual(err.exception.code, "DOCUMENT_TEXT_UNAVAILABLE")

        valid = build_hwpx(["<hp:p><hp:run><hp:t>확장자 없는 공고문</hp:t></hp:run></hp:p>"])
        (block,) = parse_document(valid, "opaque-key-no-ext")
        self.assertEqual((block.locator, block.text), ("본문 문단 1", "확장자 없는 공고문"))
