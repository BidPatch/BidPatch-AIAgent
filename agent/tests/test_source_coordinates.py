"""Coordinates, incomplete content and displayed values on generated originals."""

import unittest
from io import BytesIO
from zipfile import ZipFile

from docx import Document
from docx.oxml import parse_xml
from openpyxl import Workbook
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from agent.citations import remap_previous_location
from agent.document_parser import parse_document
from test_hwp_extraction import _ext_ctrl, _para, _para_text, _table_ctrl, build_hwp
from test_hwpx_extraction import build_hwpx
from test_notice_loader import pdf_bytes


def pdf_with_image(depth, *, paint=True):
    writer = PdfWriter()
    page = writer.add_page(PdfReader(BytesIO(pdf_bytes())).pages[1])
    name = NameObject
    obj = DecodedStreamObject()
    obj.update({name("/Subtype"): name("/Image"), name("/Width"): NumberObject(1),
                name("/Height"): NumberObject(1), name("/ColorSpace"): name("/DeviceGray"),
                name("/BitsPerComponent"): NumberObject(8)})
    obj.set_data(b"\xff")
    for _ in range(depth):
        form = DecodedStreamObject()
        form[name("/Subtype")] = name("/Form")
        form[name("/Resources")] = DictionaryObject({
            name("/XObject"): DictionaryObject({name("/Nested"): writer._add_object(obj)})})
        form.set_data(b"/Nested Do")
        obj = form
    page["/Resources"][name("/XObject")] = DictionaryObject({name("/RootObj"): writer._add_object(obj)})
    if paint:
        contents = DecodedStreamObject()
        contents.set_data(page.get_contents().get_data() + b"\n/RootObj Do")
        page.replace_contents(contents)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


class SourceCoordinateTests(unittest.TestCase):
    def test_hwp_blank_rows_preserve_physical_coordinates_with_explicit_previous_map(self):
        rows = [[_para(2, _para_text(text))] for text in ("첫 행", "", "셋째", "넷째")]
        table = _para(0, _para_text(_ext_ctrl(11, "tbl ")), [_table_ctrl(1, rows)])
        blocks = parse_document(build_hwp([table]), "표.hwp")
        self.assertEqual([(b.locator, b.text) for b in blocks],
                         [("표 1 1행", "첫 행"), ("표 1 3행", "셋째"), ("표 1 4행", "넷째")])
        self.assertEqual(remap_previous_location(blocks, "표 1 2행", "셋째"), "표 1 3행")
        self.assertEqual(remap_previous_location(blocks, "표 1 3행", "넷째"), "표 1 4행")
        self.assertIsNone(remap_previous_location(blocks, "표 1 3행", "셋째"))
        self.assertIsNone(remap_previous_location(blocks + blocks, "표 1 2행", "셋째"))
        self.assertNotIn("previous_locator", blocks[1].tool_payload())

    def test_missing_hwpx_section_does_not_renumber_the_next_one(self):
        hpf = """<package><manifest>
          <item id="a" href="section0.xml"/><item id="b" href="section1.xml"/>
          <item id="c" href="section2.xml"/></manifest>
          <spine><itemref idref="a"/><itemref idref="b"/><itemref idref="c"/></spine></package>"""
        for manifest in (hpf, None):
            data = build_hwpx([f"<hp:p><hp:run><hp:t>{i}번</hp:t></hp:run></hp:p>" for i in range(3)],
                              content_hpf=manifest)
            buf = BytesIO()
            with ZipFile(BytesIO(data)) as src, ZipFile(buf, "w") as dst:
                for entry in src.namelist():
                    if entry != "Contents/section1.xml":
                        dst.writestr(entry, src.read(entry))
            first, third = parse_document(buf.getvalue(), "목록.hwpx")
            self.assertEqual(third.locator, "3구역 본문 문단 1")
            self.assertTrue(first.has_unreadable_content)
            self.assertFalse(first.has_inline_gap)

    def test_pdf_direct_and_nested_image_usage(self):
        for depth in (0, 1, 2):
            for paint in (False, True):
                with self.subTest(depth=depth, paint=paint):
                    page, = parse_document(pdf_with_image(depth, paint=paint), "증빙.pdf",
                                           require_pdf_text_on_content_pages=True)
                    self.assertEqual(page.text, "Submission deadline")
                    self.assertEqual(page.has_unreadable_content, paint)
                    self.assertFalse(page.has_inline_gap)

    def test_mixed_docx_shape_marks_interrupted_content(self):
        document = Document()
        p = document.add_paragraph("수량 1")
        p.add_run()._r.append(parse_xml("""
            <w:drawing xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                       xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
              <a:blip/><w:txbxContent><w:p><w:r><w:t>표제</w:t></w:r></w:p></w:txbxContent>
            </w:drawing>
        """))
        p.add_run("2건")
        output = BytesIO()
        document.save(output)
        blocks = parse_document(output.getvalue(), "표지.docx")
        self.assertEqual([b.text for b in blocks], ["수량 1", "표제", "2건"])
        self.assertTrue(all(b.has_inline_gap for b in blocks))

    def test_xlsx_decimal_precision_and_common_display_formats(self):
        book = Workbook()
        sheet = book.active
        for i, (value, fmt) in enumerate([(0.000000001, "General"), (0.125, "0.00%"), (16, "0000"),
                                           (1123.345, '#,##0.00"원"'), (2.5, "0.0##")], 1):
            sheet.cell(1, i, value).number_format = fmt
        sheet.cell(2, 1, "표시 미확인")
        sheet.cell(2, 2, 5).number_format = ";;;"
        buf = BytesIO()
        book.save(buf)
        line, partial = parse_document(buf.getvalue(), "내역.xlsx")
        self.assertEqual(line.text, "0.000000001 | 12.50% | 0016 | 1,123.35원 | 2.5")
        self.assertFalse(line.has_inline_gap)
        self.assertTrue(partial.has_inline_gap)
        self.assertEqual(partial.text, "표시 미확인")
