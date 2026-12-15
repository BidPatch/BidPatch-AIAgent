"""Exercise DOCX constructs not exposed by the high-level paragraph and table iterators."""

import unittest
from io import BytesIO

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from docx.shared import Inches

from agent.analysis import Document as SourceDocument, DocumentReader, Snapshot
from agent.document_parser import DocumentParseError, parse_document


def extract(document):
    data = BytesIO()
    document.save(data)
    return parse_document(data.getvalue(), "실적증명서.docx")


def wrap(node, name="sdt", *, placeholder=None):
    wrapper = OxmlElement("w:" + name)
    node.addprevious(wrapper)
    if name == "sdt":
        props = OxmlElement("w:sdtPr")
        wrapper.append(props)
        if placeholder is not None:
            marker = OxmlElement("w:showingPlcHdr")
            marker.set(qn("w:val"), placeholder)
            props.append(marker)
        content = OxmlElement("w:sdtContent")
        wrapper.append(content)
        content.append(node)
    else:
        wrapper.append(node)


class DocxExtractionTests(unittest.TestCase):
    def test_flat_math_operator_does_not_join_two_numbers(self):
        doc = Document()
        paragraph = doc.add_paragraph("실적 1")
        formula = OxmlElement("m:oMath")
        run = OxmlElement("m:r")
        operator = OxmlElement("m:t")
        operator.text = "+"
        run.append(operator)
        formula.append(run)
        paragraph._p.append(formula)
        paragraph.add_run("2건")
        (block,) = extract(doc)
        self.assertEqual(block.text.split(), ["실적", "1", "+", "2건"])
        self.assertFalse(block.has_unreadable_content)

    def test_gaps_split_fragments_and_tool_warnings_are_not_source_text(self):
        for element in ("m:oMath", "w:object", "w:sym", "w:drawing", "w:unknownContainer"):
            with self.subTest(element=element):
                doc = Document()
                doc.add_paragraph("판독 가능한 근거")
                paragraph = doc.add_table(1, 1).cell(0, 0).paragraphs[0]
                paragraph.add_run("실적 1")
                missing = OxmlElement(element)
                if element == "m:oMath":
                    missing.append(OxmlElement("m:f"))  # Structured fraction, not linear text.
                elif element == "w:unknownContainer":
                    missing.append(OxmlElement("w:t"))
                paragraph._p.append(missing)
                paragraph.add_run("2건")
                blocks = extract(doc)
                self.assertEqual([b.text for b in blocks], ["판독 가능한 근거", "실적 1", "2건"])
                self.assertEqual([b.has_inline_gap for b in blocks], [False, True, True])
                source = SourceDocument(document_id="d", name="a.docx", blocks=blocks)
                reader = DocumentReader.for_current(Snapshot(notice_number="n", revision="000", documents=[source]))
                self.assertTrue(reader.list_documents()[0]["partial"])
                read = reader.read_document("current", "d")["blocks"]
                self.assertNotIn("partial", read[0])
                self.assertTrue(all(b["partial"] for b in read[1:]))
                self.assertNotIn("partial", blocks[1].model_dump())
                self.assertTrue(all(b["text"] == reader.read_text["current", "d", b["locator"]] for b in read))

    def test_direct_hidden_run_cannot_supply_evidence_or_join_numbers(self):
        doc = Document()
        for hidden in ("또는", "\t"):
            paragraph = doc.add_paragraph("실적 1")
            paragraph.add_run(hidden).font.hidden = True
            paragraph.add_run("2건")
        doc.add_paragraph().add_run("실적 99건").font.hidden = True
        blocks = extract(doc)
        self.assertEqual([b.text for b in blocks], ["실적 1", "2건"] * 2)
        self.assertTrue(all(b.has_inline_gap for b in blocks))

    def test_hidden_defaults_respect_visible_run_overrides(self):
        doc = Document()
        defaults = doc.styles.element.find(qn("w:docDefaults") + "/" + qn("w:rPrDefault") + "/" + qn("w:rPr"))
        defaults.append(OxmlElement("w:vanish"))
        doc.add_paragraph("숨김 내용")
        visible = doc.add_paragraph()
        visible.paragraph_format.tab_stops.add_tab_stop(Inches(1))
        visible.add_run("명시적 표시").font.hidden = False
        (block,) = extract(doc)
        self.assertEqual(block.text, "명시적 표시")
        self.assertFalse(block.has_inline_gap)

    def test_character_and_paragraph_style_inheritance_and_direct_override(self):
        doc = Document()
        for kind in (WD_STYLE_TYPE.CHARACTER, WD_STYLE_TYPE.PARAGRAPH):
            with self.subTest(kind=kind):
                base = doc.styles.add_style("HiddenBase" + str(kind), kind)
                base.font.hidden = True
                child = doc.styles.add_style("Derived" + str(kind), kind)
                child.base_style = base
                p = doc.add_paragraph()
                if kind == WD_STYLE_TYPE.PARAGRAPH:
                    p.style = child
                style = child if kind == WD_STYLE_TYPE.CHARACTER else None
                p.add_run("숨김 실적", style=style)
                p.add_run("공개 실적", style=style).font.hidden = False
        self.assertEqual([b.text for b in extract(doc)], ["공개 실적", "공개 실적"])

    def test_hidden_only_is_not_a_readable_document(self):
        doc = Document()
        doc.styles["Normal"].font.hidden = True
        doc.add_paragraph("실적 2건")
        with self.assertRaises(DocumentParseError) as error:
            extract(doc)
        self.assertEqual(error.exception.code, "DOCUMENT_TEXT_UNAVAILABLE")

    def test_covered_document_with_block_and_inline_controls_is_read_in_order(self):
        doc = Document()
        doc.add_paragraph("표지")
        proof = doc.add_paragraph("공공 사업 ")
        wrap(proof.add_run("실적 2건")._r, placeholder="false")
        wrap(proof._p)
        doc.add_paragraph("확인서")
        blocks = extract(doc)
        self.assertEqual([(b.locator, b.text) for b in blocks], [
            ("본문 문단 1", "표지"), ("본문 문단 2", "공공 사업 실적 2건"), ("본문 문단 3", "확인서"),
        ])
        self.assertFalse(any(b.has_unreadable_content for b in blocks))

    def test_current_revision_excludes_deletions_moves_and_placeholder_text(self):
        doc = Document()
        paragraph = doc.add_paragraph("공공 실적 ")
        wrap(paragraph.add_run("3건")._r, "del")
        wrap(paragraph.add_run("2건")._r, "ins")
        wrap(paragraph.add_run("예시 99건")._r, placeholder="1")
        wrap(doc.add_paragraph("이동한 본문")._p, "moveFrom")
        wrap(doc.add_paragraph("이동한 본문")._p, "moveTo")
        wrap(doc.add_paragraph("삭제할 문단")._p, "del")
        wrap(doc.add_paragraph("새 문단")._p, "ins")
        self.assertEqual([b.text for b in extract(doc)], ["공공 실적 2건", "이동한 본문", "새 문단"])

    def test_placeholder_alone_cannot_supply_evidence(self):
        doc = Document()
        wrap(doc.add_paragraph("실적 2건")._p, placeholder="true")
        with self.assertRaises(DocumentParseError) as error:
            extract(doc)
        self.assertEqual(error.exception.code, "DOCUMENT_TEXT_UNAVAILABLE")

    def test_wrapped_rows_and_cells_merged_cells_nested_tables_and_headers(self):
        doc = Document()
        table = doc.add_table(3, 3)
        table.cell(0, 0).merge(table.cell(0, 1)).text = "증빙"
        table.cell(0, 2).text = "수량"
        table.cell(1, 0).merge(table.cell(2, 0)).text = "실적"
        cell = table.cell(1, 1)
        cell.text = "계약"
        wrap(cell.paragraphs[0]._p)
        nested = cell.add_table(1, 1)
        nested.cell(0, 0).text = "제1호"
        wrap(nested._tbl)
        table.cell(1, 2).text = "1건"
        table.cell(2, 1).text = "제2호"
        table.cell(2, 2).text = "1건"
        wrap(cell._tc)
        wrap(table.rows[1]._tr)
        wrap(table._tbl)
        header = doc.sections[0].header.paragraphs[0]
        wrap(header.add_run("사업 내역")._r)
        wrap(header._p)
        blocks = extract(doc)
        self.assertEqual([(b.locator, b.text) for b in blocks], [
            ("표 1 1행", "증빙 | 수량"), ("표 1 2행", "실적 | 계약\n제1호 | 1건"),
            ("표 1 3행", "| 제2호 | 1건"), ("1구역 머리글 문단 1", "사업 내역"),
        ])
        self.assertFalse(any(b.has_unreadable_content for b in blocks))

    def test_compatibility_text_box_is_read_once_with_its_anchor(self):
        doc = Document()
        paragraph = doc.add_paragraph("수행 사실")
        paragraph.add_run()._r.append(parse_xml("""
            <mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"
                xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
                xmlns:v="urn:schemas-microsoft-com:vml">
                <mc:Choice Requires="wps"><w:drawing><wps:wsp><wps:txbx><w:txbxContent>
                    <w:p><w:ins><w:r><w:t>정보화 사업</w:t></w:r></w:ins></w:p>
                </w:txbxContent></wps:txbx></wps:wsp></w:drawing></mc:Choice>
                <mc:Fallback><w:pict><v:shape><v:textbox><w:txbxContent>
                    <w:p><w:r><w:t>정보화 사업</w:t></w:r></w:p>
                </w:txbxContent></v:textbox></v:shape></w:pict></mc:Fallback>
            </mc:AlternateContent>
        """))
        paragraph.add_run("기관 확인")
        (block,) = extract(doc)
        self.assertEqual(block.locator, "본문 문단 1")
        self.assertEqual(block.text, "수행 사실\n정보화 사업\n기관 확인")
        self.assertFalse(block.has_unreadable_content)

    def test_deleted_table_row_does_not_prove_a_requirement(self):
        doc = Document()
        table = doc.add_table(2, 1)
        table.cell(0, 0).text = "삭제된 실적"
        table.cell(1, 0).text = "현재 실적"
        table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:del"))
        (block,) = extract(doc)
        self.assertEqual(block.text, "현재 실적")

    def test_unhandled_content_is_flagged_instead_of_silently_losing_text(self):
        for name in ("altChunk", "sdt", "object", "unknownContainer", "formula"):
            with self.subTest(tag=name):
                doc = Document()
                cover = doc.add_paragraph("표지")
                if name == "unknownContainer":
                    wrap(doc.add_paragraph("읽을 수 없는 내용")._p, name)
                elif name == "formula":
                    formula = OxmlElement("m:oMath")
                    formula.append(OxmlElement("m:t"))
                    cover._p.append(formula)
                else:
                    cover._p.addnext(OxmlElement("w:" + name))
                (block,) = extract(doc)
                self.assertTrue(block.has_unreadable_content)
                self.assertEqual(block.text, "표지")
