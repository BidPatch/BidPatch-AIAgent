import unittest

from agent.contracts import NoticeEvidence
from agent.notice_result_validation import validate_notice_evidence


class NoticeQuoteTests(unittest.TestCase):
    @staticmethod
    def check(source, quote):
        evidence = NoticeEvidence(noticeVersionId="v2", attachmentId=None, location="3쪽", excerpt=quote)
        validate_notice_evidence([evidence], {("v2", None, "3쪽"): source})

    def test_numeric_prefix_suffix_and_internal_fragments_are_not_quotes(self):
        for source, quote in (
            ("증빙 12부 제출", "2부 제출"),
            ("증빙 100부 제출", "증빙 10"),
            ("KWCAG 2.21 준수", "KWCAG 2.2"),
            ("KWCAG 2.2.1 준수", "KWCAG 2.2"),
            ("비용 1,200,000원", "200,000원"),
            ("비용 1,200,000원", "비용 1,200"),
            ("정량 평가 12.5점", "5점"),
            ("일정 17:00:59", "17:00"),
            ("일정 17:00:59", "00:59"),
        ):
            with self.subTest(source=source, quote=quote), self.assertRaisesRegex(ValueError, "원문과 일치하지 않는"):
                self.check(source, quote)

    def test_whole_numbers_and_legitimate_abbreviations_remain_valid(self):
        for source, quote in (
            ("증빙 12부 이상", "증빙 12부"),
            ("KWCAG 2.2. 부록 참조", "KWCAG 2.2"),
            ("단가 1,200,000원", "1,200,000원"),
            ("2026. 5. 27.(수) 17:00", "5. 27.(수) 17:00"),
            ("2026. 5. 27.(수) 17:00", "17:00"),
            ("제출 12부와\n2부 제출", "2부 제출"),
            ("요청 12부 제출 / 2부 제출", "2부 제출"),
            ("표 1 | 금액\n 15.50원", "금액 15.50원"),
        ):
            with self.subTest(source=source, quote=quote):
                self.check(source, quote)
