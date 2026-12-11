import json
import unittest
from pathlib import Path

from fastapi import HTTPException

from app.table_workflow import PUBLICATION, resolve_groups, resolve_publication, session_inputs
from app.workflow_publication import WorkflowBundle


class PublicationTests(unittest.TestCase):
    def setUp(self):
        example = Path(__file__).resolve().parents[2] / "shared/composition/examples/relay-practice.json"
        self.bundle = json.loads(example.read_text())
        self.parent = self.bundle["definitions"][self.bundle["entry"]]
        self.step = self.parent["steps"]["practice"]

    def resolve(self):
        return resolve_publication(WorkflowBundle.model_validate(self.bundle))

    def assert_rejected(self):
        with self.assertRaises(HTTPException) as error:
            self.resolve()
        self.assertEqual(error.exception.status_code, 422)

    def test_old_and_uploaded_bundles_round_trip(self):
        self.assertEqual(resolve_publication(WorkflowBundle.model_validate(PUBLICATION)), PUBLICATION)
        result = self.resolve()
        self.assertEqual(session_inputs(result), ["starter","finisher"])
        self.assertEqual(resolve_publication(WorkflowBundle.model_validate(result)), result)

    def test_nested_multiplayer_handlers_belong_to_specific_inputs(self):
        graphs, contracts = self.bundle["definitions"], self.bundle["contracts"]
        child = graphs["MixedRound@1"] = graphs.pop("PlayRound@1")
        child["implements"] = self.step["call"] = "MixedRound@1"
        contracts["MixedRound@1"] = contracts.pop("PlayRound@1")
        child["steps"]["blue_turn"]["call"] = "ReviewMove@1"
        contracts["ReviewMove@1"] = contracts["TakeTurn@1"]
        groups = resolve_groups([], self.resolve())
        self.assertEqual({g["workflow_input"]:g["handlers"] for g in groups},
                         {"starter":["TakeTurn@1"], "finisher":["ReviewMove@1"]})
        self.bundle["interchangeable_sessions"] = ["starter","finisher"]
        self.assert_rejected()

    def test_shared_session_with_explicit_split(self):
        self.parent["distinct"] = []
        self.bundle["session_defaults"] = {"finisher":"starter"}
        # An independent host primitive permits either session assignment.
        signature = self.bundle["contracts"].pop("PlayRound@1")
        self.bundle["contracts"]["PracticePair@1"] = signature
        self.step["call"] = "PracticePair@1"
        del self.bundle["definitions"]["PlayRound@1"], self.bundle["contracts"]["TakeTurn@1"]
        publication = self.resolve()
        groups = resolve_groups([], publication)
        self.assertEqual([(g["workflow_input"], g.get("default_input")) for g in groups],
                         [("starter", None), ("finisher", "starter")])
        self.assertEqual(resolve_publication(WorkflowBundle.model_validate(publication)), publication)

    def test_shared_inputs_cannot_weaken_nested_distinct_requirement(self):
        self.parent["distinct"] = []
        self.bundle["session_defaults"] = {"finisher":"starter"}
        self.assert_rejected()

    def test_reject_changed_digest(self):
        self.bundle["digest"] = "0" * 64
        self.assert_rejected()

    def test_reject_unresolved_provider_contract(self):
        del self.bundle["contracts"]["TakeTurn@1"]
        self.assert_rejected()

    def test_reject_recursive_definition(self):
        self.step["call"] = self.bundle["entry"]
        self.assert_rejected()

    def test_reject_changed_builtin_child(self):
        self.bundle["definitions"]["PlayRound@1"]["entry"] = "blue_turn"
        self.assert_rejected()

    def test_reject_wrong_result_session(self):
        self.step["on"]["finished"]["values"]["finish"] = "opening"
        self.assert_rejected()

    def test_reject_unsupported_shared_seat_layout(self):
        self.parent["distinct"] = []
        self.assert_rejected()
