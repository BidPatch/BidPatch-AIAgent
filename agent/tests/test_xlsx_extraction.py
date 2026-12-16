"""Exercise XLSX parsing including hidden sheets/rows/cols, dates, uncached formulas and charts."""

import unittest
from datetime import datetime
from io import BytesIO

from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference

from agent.analysis import Document as SourceDocument, DocumentReader, Snapshot
from agent.deadline_text import filing_dates
from agent.document_parser import DocumentParseError, parse_document
from test_hwp_extraction import _build_ole2


def _save_wb(wb: Workbook) -> bytes:
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


class XlsxExtractionTests(unittest.TestCase):
    def test_visible_sheets_rows_dates_and_deadline_parsing(self):
        wb = Workbook()
        ws = wb.active
        ws.title = "총괄표"
        ws["A1"] = "제안서 제출 마감"
        ws["B1"] = datetime(2026, 12, 24, 17, 0)
        ws["B1"].number_format = "yyyy-mm-dd hh:mm"
        ws["A2"] = "유지보수율"
        ws["C2"] = 12.5
        ws["D2"] = 2.0

        ws2 = wb.create_sheet("손해배상")
        ws2["A1"] = "지체상금률"
        ws2["B1"] = "0.125%"

        blocks = parse_document(_save_wb(wb), "산출내역서.xlsx")
        self.assertEqual([(b.locator, b.text) for b in blocks], [
            ("총괄표 1행", "제안서 제출 마감 | 2026-12-24 17:00"),
            ("총괄표 2행", "유지보수율 | 12.5 | 2"),
            ("손해배상 1행", "지체상금률 | 0.125%"),
        ])
        self.assertFalse(any(b.has_unreadable_content for b in blocks))

        dates = list(filing_dates([(b.locator, b.text) for b in blocks]))
        self.assertEqual(len(dates), 1)
        self.assertEqual(dates[0].subject, "proposal")
        self.assertEqual(dates[0].value.isoformat(), "2026-12-24T17:00:00+09:00")

    def test_hidden_sheets_rows_and_columns_are_excluded(self):
        wb = Workbook()
        hidden_sheet = wb.active
        hidden_sheet.title = "구버전(숨김)"
        hidden_sheet["A1"] = "과거 연도 데이터 99건"
        hidden_sheet.sheet_state = "hidden"

        very_hidden = wb.create_sheet("내부메모")
        very_hidden["A1"] = "비공개"
        very_hidden.sheet_state = "veryHidden"

        visible = wb.create_sheet("제출표")
        visible["A1"] = "숨긴 행 데이터"
        visible.row_dimensions[1].hidden = True
        visible["A2"] = "항목"
        visible["B2"] = "숨긴 열 데이터"
        visible["C2"] = "유효값"
        visible.column_dimensions["B"].hidden = True

        blocks = parse_document(_save_wb(wb), "숨김테스트.xlsx")
        self.assertEqual([(b.locator, b.text) for b in blocks], [
            ("제출표 2행", "항목 | 유효값"),
        ])
        self.assertFalse(any(b.has_unreadable_content for b in blocks))

    def test_uncached_formula_splits_gap_and_chart_marks_partial(self):
        wb = Workbook()
        ws = wb.active
        ws.title = "집계"
        ws["A1"] = "항목"
        ws["B1"] = "=SUM(A2:A3)"
        ws["C1"] = "원"
        ws["A2"] = 10
        ws["A3"] = 20

        blocks = parse_document(_save_wb(wb), "수식.xlsx")
        self.assertEqual([(b.locator, b.text) for b in blocks], [
            ("집계 1행 · 조각 1", "항목"),
            ("집계 1행 · 조각 2", "원"),
            ("집계 2행", "10"),
            ("집계 3행", "20"),
        ])
        self.assertEqual([b.has_inline_gap for b in blocks], [True, True, False, False])

        wb_chart = Workbook()
        ws_c = wb_chart.active
        ws_c.title = "도표"
        ws_c["A1"] = "점수"
        ws_c["A2"] = 50
        chart = BarChart()
        chart.add_data(Reference(ws_c, min_col=1, min_row=1, max_row=2))
        ws_c.add_chart(chart, "C1")

        chart_blocks = parse_document(_save_wb(wb_chart), "차트.xlsx")
        source = SourceDocument(document_id="d", name="차트.xlsx", blocks=chart_blocks)
        reader = DocumentReader.for_current(Snapshot(notice_number="n", revision="000", documents=[source]))
        self.assertTrue(reader.list_documents()[0]["partial"])

    def test_encrypted_empty_and_extensionless_xlsx(self):
        encrypted = _build_ole2({"EncryptionInfo": b"info", "EncryptedPackage": b"enc"}, "Data", {})
        with self.assertRaises(DocumentParseError) as err:
            parse_document(encrypted, "암호.xlsx")
        self.assertEqual(err.exception.code, "ENCRYPTED_DOCUMENT")

        empty_wb = Workbook()
        empty_wb.active.title = "빈시트"
        with self.assertRaises(DocumentParseError) as err:
            parse_document(_save_wb(empty_wb), "빈파일.xlsx")
        self.assertEqual(err.exception.code, "DOCUMENT_TEXT_UNAVAILABLE")

        valid_wb = Workbook()
        valid_wb.active.title = "내역"
        valid_wb.active["A1"] = "확장자 없는 엑셀"
        (block,) = parse_document(_save_wb(valid_wb), "opaque-xlsx-key")
        self.assertEqual((block.locator, block.text), ("내역 1행", "확장자 없는 엑셀"))
