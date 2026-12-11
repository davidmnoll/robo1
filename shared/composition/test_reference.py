"""Run with python3 -m unittest discover -s shared/composition -v."""
import copy
import json
import unittest

from reference import Run, check, load


def value(kind, identity, *indices):
    return {"type":kind, "id":identity, "indices":list(indices)}


class Compositions(unittest.TestCase):
    def setUp(self):
        self.contracts = load("../../api/app/workflows/contracts.json")
        self.inspection = load("inspection.json")
        self.game = load("../../api/app/workflows/table.json")
        self.target = value("Target", "meter-7")
        self.providers = {"rover":"r1", "camera":"c1", "reviewer":"human"}
        self.calls = []

    def inspect(self):
        return Run.start(self.inspection, self.contracts, "inspection-trial",
                         {"target":self.target}, self.providers)

    def dispatch(self, run):
        call = run.dispatch(lambda *_: True)
        if call:
            self.calls.append(call["capability"])
        return call

    def advance(self, run, tag, **fields):
        call = self.dispatch(run)
        self.assertTrue(run.accept(call["provider"], call["id"], tag, fields))
        return call

    def restart(self, run):
        snapshot = json.loads(json.dumps(run.state))
        return Run.restore(run.program, self.contracts, snapshot)

    def test_arrival_capture_and_review_depend_on_exact_resources(self):
        run = self.inspect()
        nav = self.dispatch(run)
        self.assertFalse(run.accept("r1",nav["id"],"accepted",{}))
        with self.assertRaises(ValueError):
            run.accept("r1",nav["id"],"arrived",{"arrival":value("Arrival","a","wrong-meter")})
        self.assertTrue(run.accept("r1",nav["id"],"arrived",{"arrival":value("Arrival","a","meter-7")}))
        capture = self.dispatch(run)
        run = self.restart(run)
        self.assertIsNone(self.dispatch(run))
        photo = value("Photo","p1","meter-7")
        self.assertTrue(run.accept("c1",capture["id"],"captured",{"photo":photo}))
        self.assertFalse(run.accept("c1",capture["id"],"captured",{"photo":photo}))
        review = self.dispatch(run)
        with self.assertRaises(ValueError):
            run.accept("human",review["id"],"accepted",{"approval":value("Approval","ok","different-photo")})
        approval = value("Approval","ok","p1")
        self.assertTrue(run.accept("human",review["id"],"accepted",{"approval":approval}))
        self.assertEqual(run.state["result"], {"tag":"inspected","values":{"photo":photo,"approval":approval}})
        self.assertEqual(self.calls, ["Navigate@1","Capture@1","Review@1"])

    def test_blocked_never_captures(self):
        run = self.inspect()
        self.advance(run, "blocked", obstacle=value("Obstacle","wall","meter-7"))
        self.assertEqual(run.state["result"]["tag"],"blocked")
        self.assertIsNone(self.dispatch(run))
        self.assertEqual(self.calls, ["Navigate@1"])

    def test_retake_only_repeats_capture_and_review(self):
        run = self.inspect()
        self.advance(run, "arrived", arrival=value("Arrival","a","meter-7"))
        self.advance(run, "captured", photo=value("Photo","p1","meter-7"))
        old = self.advance(run, "retake")
        self.advance(run, "captured", photo=value("Photo","p2","meter-7"))
        current = self.dispatch(run)
        self.assertFalse(run.accept("human",old["id"],"accepted",{"approval":value("Approval","late","p1")}))
        self.assertTrue(run.accept("human",current["id"],"accepted",{"approval":value("Approval","ok","p2")}))
        self.assertEqual(self.calls.count("Navigate@1"),1)
        self.assertEqual(self.calls.count("Capture@1"),2)

    def test_takeover_waits_for_matching_stop_proof(self):
        run = self.inspect()
        nav = self.dispatch(run)
        self.assertEqual(run.cancel(),nav)
        run = self.restart(run)
        self.assertFalse(run.accept("r1",nav["id"],"arrived",{}))
        self.assertIsNone(self.dispatch(run))
        self.assertFalse(run.stopped("another rover",nav["id"]))
        self.assertEqual(run.state["phase"],"stopping")
        self.assertTrue(run.stopped("r1",nav["id"]))
        self.assertEqual(run.state["phase"],"cancelled")

    def test_publisher_rejects_missing_branch_and_unbound_evidence(self):
        for mistake in ("branch","binding"):
            program = copy.deepcopy(self.inspection)
            if mistake == "branch":
                del program["steps"]["navigate"]["on"]["blocked"]
            else:
                program["steps"]["navigate"]["on"]["blocked"] = {"bind":{"obstacle":"obstacle"}, "next":"capture"}
            with self.subTest(mistake=mistake), self.assertRaises(ValueError):
                check(program,self.contracts)

    def test_game_two_sessions_on_one_account_and_turn_ownership(self):
        red, blue = value("Session","tab-A"), value("Session","tab-B")
        inputs = {"table":value("Table","table-1"), "red":red, "blue":blue}
        with self.assertRaises(ValueError):
            Run.start(self.game,self.contracts,"round",{**inputs,"blue":red},{})
        run = Run.start(self.game,self.contracts,"round",inputs,{})
        # Both authenticated sessions belong to the same account in the gateway fixture.
        accounts = {"tab-A":"alice","tab-B":"alice"}
        first = run.dispatch(lambda session, *args: accounts.get(session) == "alice")
        red_move = {"move":value("Move","m1","table-1","tab-A")}
        self.assertFalse(run.accept("tab-B",first["id"],"played",red_move))
        self.assertTrue(run.accept("tab-A",first["id"],"played",red_move))
        with self.assertRaises(ValueError):
            run.dispatch(lambda *_: False)
        second = self.dispatch(run)
        run = self.restart(run)
        self.assertIsNone(self.dispatch(run))
        self.assertTrue(run.accept("tab-B",second["id"],"played",{"move":value("Move","m2","table-1","tab-B")}))
        self.assertEqual(run.state["result"]["tag"],"finished")

    def test_composition_can_supply_a_call_with_the_same_signature(self):
        wrapper = {"implements":"Inspect@1", "entry":"delegate", "steps":{"delegate":{
            "call":"Inspect@1", "provider":"host", "args":{"target":"target"},
            "on":{tag:{"bind":{f[0]:f[0] for f in fields}, "return":tag,
                       "values":{f[0]:f[0] for f in fields}}
                  for tag,fields in self.contracts["Inspect@1"]["outcomes"].items()}}}}
        outer = Run.start(wrapper,self.contracts,"parent",{"target":self.target},{"host":"desktop"})
        goal = self.dispatch(outer)
        child = Run.start(self.inspection,self.contracts,goal["id"],goal["args"],self.providers)
        self.advance(child,"blocked",obstacle=value("Obstacle","wall","meter-7"))
        result = child.state["result"]
        self.assertTrue(outer.accept("desktop",goal["id"],result["tag"],result["values"]))
        self.assertEqual(outer.state["result"],result)

    def test_published_table_definitions_agree_with_the_catalog(self):
        check(load("../../api/app/workflows/table_parent.json"), self.contracts)
        check(self.game, self.contracts)

    def test_changed_definition_cannot_resume_a_pinned_run(self):
        run = self.inspect()
        changed = copy.deepcopy(self.inspection)
        changed["steps"]["capture"]["provider"] = "other-camera"
        with self.assertRaises(ValueError):
            Run.restore(changed,self.contracts,run.state)
