import unittest
from pydantic import ValidationError
from agent.evidence import DraftUnit, DraftChange
from agent.revision import REVISION_PROMPT
from agent.notice_result_validation import SUBMISSION_UNIT_CODES, REVISION_CATEGORIES, REVISION_KINDS

class RevisionCodeTests(unittest.TestCase):
    def test_generated_schema_matches_server_codes(self):
        for model,key,options in [(DraftUnit,"unitCode",SUBMISSION_UNIT_CODES),
                                  (DraftChange,"category",REVISION_CATEGORIES),
                                  (DraftChange,"kind",REVISION_KINDS)]:
            self.assertEqual(set(model.model_json_schema()["properties"][key]["enum"]), options)
        for code in SUBMISSION_UNIT_CODES:
            self.assertIn(code,REVISION_PROMPT)

    def test_technical_proposal_unit(self):
        unit = dict(label="기술제안서", applicability=None, evidence=[dict(blockId="B2.1", excerpt="기술제안서")])
        self.assertEqual(DraftUnit(**unit,unitCode="PROPOSAL").unitCode,"PROPOSAL")
        with self.assertRaises(ValidationError):
            DraftUnit(**unit,unitCode="TECHNICAL_PROPOSAL")
