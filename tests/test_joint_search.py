import copy
import hashlib
import json
import unittest
from pathlib import Path

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.loop import _workspace_sha256
from libreevolve.population.program import Program
from libreevolve.problems.abstractions import (
    ArtifactIdentity,
    ConstructorRole,
    problem_seed_workspace,
    workspace_sha256,
)
from libreevolve.problems.intermediate_result import (
    ElementDeclaration,
    IntermediateResult,
    JointSearch,
    SearchStep,
    StageBudget,
)
from libreevolve.problems.loader import load_problem

EXAMPLE = Path(__file__).resolve().parents[1] / "libreevolve" / "problems" / "examples" / "bin_packing"


def ident(name, digest, role=ConstructorRole.SEARCH):
    return ArtifactIdentity(name, digest * 64, role)


class ArtifactIdentityContentTests(unittest.TestCase):
    def test_bytes_identity_verifies_and_rejects_tampering(self):
        identity = ArtifactIdentity.from_bytes("blob", b"abc", ConstructorRole.RAW)
        self.assertEqual(identity.sha256, hashlib.sha256(b"abc").hexdigest())
        identity.verify_bytes(b"abc")
        with self.assertRaises(ValueError):
            identity.verify_bytes(b"abd")
        with self.assertRaises(ValueError):
            identity.verify_bytes("abc")

    def test_workspace_digest_matches_loop_digest(self):
        workspace = CandidateWorkspace({"main.py": "x = 1\n", "lib/util.py": "y = 2\n"}, "main.py")
        self.assertEqual(workspace_sha256(workspace), _workspace_sha256(workspace))
        identity = ArtifactIdentity.from_workspace("ws", workspace, ConstructorRole.CONSTRUCTOR)
        identity.verify_workspace(workspace)
        changed = CandidateWorkspace({"main.py": "x = 2\n", "lib/util.py": "y = 2\n"}, "main.py")
        with self.assertRaises(ValueError):
            identity.verify_workspace(changed)

    def test_program_identity(self):
        program = Program(id="abc123", code="x = 1\n")
        identity = ArtifactIdentity.from_program(program, ConstructorRole.SEARCH)
        self.assertEqual(identity.name, "p-abc123")
        self.assertEqual(identity.sha256, workspace_sha256(program.workspace()))
        identity.verify_program(program)
        with self.assertRaises(ValueError):
            identity.verify_program(Program(id="abc123", code="x = 2\n"))
        with self.assertRaises(ValueError):
            ArtifactIdentity.from_program(program, ConstructorRole.SEARCH, name="Bad Name")
        with self.assertRaises(ValueError):
            ArtifactIdentity.from_program("x = 1", ConstructorRole.SEARCH)

    def test_problem_seed_identity(self):
        problem = load_problem(EXAMPLE)
        identity = ArtifactIdentity.from_problem_seed(problem, 0, ConstructorRole.CONSTRUCTOR, "seed-0")
        identity.verify_workspace(problem_seed_workspace(problem, 0))
        with self.assertRaises(ValueError):
            problem_seed_workspace(problem, 99)
        with self.assertRaises(ValueError):
            problem_seed_workspace(problem, -1)

    def test_identity_record_round_trip_and_rejection(self):
        identity = ident("first", "a")
        self.assertEqual(ArtifactIdentity.from_record(identity.to_record()), identity)
        for bad in [
            None,
            {"name": "first", "sha256": "a" * 64},
            {"name": "first", "sha256": "a" * 64, "role": "unknown"},
            {"name": "first", "sha256": "a" * 64, "role": []},
            {"name": "first", "sha256": "a" * 64, "role": "search", "extra": 1},
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ArtifactIdentity.from_record(bad)


class StageBudgetTests(unittest.TestCase):
    def test_stage_invariants(self):
        self.assertEqual(StageBudget("explore", 3, 1).remaining, 2)
        for args in [("Explore", 1, 0), ("explore", -1, 0), ("explore", 1, 2), ("explore", True, 0)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                StageBudget(*args)

    def test_element_stage_invariants(self):
        root = ident("root", "a")
        stages = (StageBudget("explore", 2), StageBudget("refine", 3))
        ElementDeclaration(root, 5, None, stages)
        with self.assertRaises(ValueError):
            ElementDeclaration(root, 4, None, stages)  # limits exceed budget
        with self.assertRaises(ValueError):
            ElementDeclaration(root, 5, None, (StageBudget("explore", 1),) * 2)
        with self.assertRaises(ValueError):
            ElementDeclaration(root, 5, None, stages, spent=1)  # spent != used
        with self.assertRaises(ValueError):
            ElementDeclaration(root, 1, None, (), spent=2)
        with self.assertRaises(ValueError):
            ElementDeclaration(root, 1, None, [StageBudget("explore", 1)])
        with self.assertRaises(ValueError):
            ElementDeclaration(root, 1, root)

    def test_charge(self):
        element = ElementDeclaration(ident("root", "a"), 5, None, (StageBudget("explore", 2),))
        charged = element.charge(2, "explore")
        self.assertEqual((charged.spent, charged.stage("explore").used), (2, 2))
        self.assertEqual(element.spent, 0)
        for cost, stage in [(3, "explore"), (1, None), (1, "refine"), (0, "explore"), (True, "explore")]:
            with self.subTest(cost=cost, stage=stage), self.assertRaises(ValueError):
                element.charge(cost, stage)
        plain = ElementDeclaration(ident("plain", "b"), 1, None)
        self.assertEqual(plain.charge(1).remaining, 0)
        with self.assertRaises(ValueError):
            plain.charge(1, "explore")
        with self.assertRaises(ValueError):
            plain.charge(2)


class JointSearchTests(unittest.TestCase):
    def setUp(self):
        self.first_root = ident("ctor-root", "a", ConstructorRole.CONSTRUCTOR)
        self.second_root = ident("search-root", "b", ConstructorRole.SEARCH)
        self.search = JointSearch(
            ElementDeclaration(
                self.first_root, 4, None, (StageBudget("explore", 2), StageBudget("refine", 2))
            ),
            ElementDeclaration(self.second_root, 2, None),
        )

    def test_advance_tracks_lineage_and_budgets(self):
        c1 = ident("ctor-1", "c", ConstructorRole.CONSTRUCTOR)
        c2 = ident("ctor-2", "d", ConstructorRole.CONSTRUCTOR)
        s1 = ident("search-1", "e")
        d1 = self.search.advance("first", c1, stage="explore")
        self.assertEqual((d1.parent, d1.spent), (self.first_root, 1))
        self.search.advance("second", s1)
        d2 = self.search.advance("first", c2, stage="refine", cost=2)
        self.assertEqual(d2.parent, c1)
        self.assertEqual(self.search.lineage("first"), (self.first_root, c1, c2))
        self.assertEqual(self.search.lineage("second"), (self.second_root, s1))
        self.assertEqual(self.search.remaining("first"), 1)
        self.assertEqual(self.search.remaining("first", "explore"), 1)
        self.assertEqual(self.search.remaining("first", "refine"), 0)
        self.assertEqual(self.search.remaining("second"), 1)
        self.assertFalse(self.search.exhausted("first"))
        snapshot = self.search.snapshot()
        self.assertEqual((snapshot.first, snapshot.second), (d2, self.search.head("second")))
        self.assertEqual([step.slot for step in self.search.steps], ["first", "second", "first"])

    def test_rejects_invalid_steps(self):
        c1 = ident("ctor-1", "c", ConstructorRole.CONSTRUCTOR)
        cases = [
            ("first", ident("wrong-role", "f", ConstructorRole.SEARCH), "explore", 1),
            ("first", self.second_root, "explore", 1),  # identity reused across slots
            ("first", ident("ctor-root", "f", ConstructorRole.CONSTRUCTOR), "explore", 1),  # name reuse
            ("first", c1, None, 1),  # stage required
            ("first", c1, "explore", 3),  # stage exhausted
            ("second", ident("s", "f"), "explore", 1),  # no stages on second
            ("second", ident("s", "f"), None, 3),  # element exhausted
            ("third", c1, None, 1),
            ("first", "ctor-1", "explore", 1),
        ]
        for slot, child, stage, cost in cases:
            with self.subTest(slot=slot, child=child), self.assertRaises(ValueError):
                self.search.advance(slot, child, stage=stage, cost=cost)
        self.assertEqual(self.search.steps, ())
        self.assertEqual(self.search.lineage("first"), (self.first_root,))
        self.search.advance("first", c1, stage="explore")
        with self.assertRaises(ValueError):  # no cycles back into lineage
            self.search.advance("first", self.first_root, stage="explore")

    def test_exhaustion(self):
        self.search.advance("second", ident("s1", "c"))
        self.search.advance("second", ident("s2", "d"))
        self.assertTrue(self.search.exhausted("second"))
        self.search.advance("first", ident("c1", "e", ConstructorRole.CONSTRUCTOR), stage="explore", cost=2)
        self.search.advance("first", ident("c2", "f", ConstructorRole.CONSTRUCTOR), stage="refine", cost=2)
        self.assertTrue(self.search.exhausted("first"))

    def test_roots_must_not_have_parents(self):
        with self.assertRaises(ValueError):
            JointSearch(
                ElementDeclaration(self.first_root, 1, ident("older", "c", ConstructorRole.CONSTRUCTOR)),
                ElementDeclaration(self.second_root, 1, None),
            )
        with self.assertRaises(ValueError):
            JointSearch(
                ElementDeclaration(self.first_root, 1, None),
                ElementDeclaration(self.first_root, 2, None),
            )

    def test_record_round_trip_replays_steps(self):
        self.search.advance("first", ident("c1", "c", ConstructorRole.CONSTRUCTOR), stage="explore")
        self.search.advance("second", ident("s1", "d"))
        record = json.loads(json.dumps(self.search.to_record()))
        rebuilt = JointSearch.from_record(record)
        self.assertEqual(rebuilt.snapshot(), self.search.snapshot())
        self.assertEqual(rebuilt.steps, self.search.steps)
        self.assertEqual(rebuilt.to_record(), record)
        self.assertEqual(
            IntermediateResult.from_record(self.search.snapshot().to_record()), self.search.snapshot()
        )

    def test_record_rejects_tampering(self):
        self.search.advance("first", ident("c1", "c", ConstructorRole.CONSTRUCTOR), stage="explore")
        self.search.advance("first", ident("c2", "d", ConstructorRole.CONSTRUCTOR), stage="explore")
        record = self.search.to_record()

        def tampered(mutate):
            value = copy.deepcopy(record)
            mutate(value)
            return value

        cases = {
            "schema": lambda r: r.update(schema="other"),
            "version": lambda r: r.update(version=2),
            "extra": lambda r: r.update(extra=1),
            "reordered": lambda r: r["steps"].reverse(),
            "over_budget": lambda r: r["steps"][1].update(cost=5),
            "wrong_parent": lambda r: r["steps"][1].update(parent=r["steps"][0]["parent"]),
            "digest": lambda r: r["steps"][0]["child"].update(sha256="z" * 64),
            "stage": lambda r: r["steps"][0].update(stage="refine-x"),
            "root_budget": lambda r: r["roots"]["first"].update(budget=1),
            "root_programs": lambda r: r.update(root_programs={"first": None}),
            "steps_type": lambda r: r.update(steps={}),
        }
        for label, mutate in cases.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                JointSearch.from_record(tampered(mutate))


class JointSearchProgramTests(unittest.TestCase):
    def test_program_lineage_and_seed_roots(self):
        problem = load_problem(EXAMPLE)
        seed_workspace = problem_seed_workspace(problem, 0)
        seed_program = Program(
            id="seed0", files=dict(seed_workspace.files), primary_file=seed_workspace.primary_file
        )
        heuristic = Program(id="heur0", code="def score(x):\n    return x\n")
        search = JointSearch(
            ElementDeclaration(
                ArtifactIdentity.from_problem_seed(problem, 0, ConstructorRole.CONSTRUCTOR, "seed-0"),
                3,
                None,
            ),
            ElementDeclaration(ArtifactIdentity.from_program(heuristic, ConstructorRole.SEARCH), 3, None),
        )
        search.bind_root_program("first", seed_program)
        search.bind_root_program("second", heuristic)
        with self.assertRaises(ValueError):  # digest mismatch
            search.bind_root_program("second", Program(id="other", code="x = 1\n"))

        child = Program(
            id="child1",
            parent_id="seed0",
            lineage=["seed0"],
            files={**seed_workspace.files, seed_workspace.primary_file: seed_workspace.code + "\n# v2\n"},
            primary_file=seed_workspace.primary_file,
        )
        declaration = search.advance_program("first", child)
        self.assertEqual(declaration.identity, ArtifactIdentity.from_program(child, ConstructorRole.CONSTRUCTOR))
        self.assertEqual(search.program_id(declaration.identity), "child1")
        declaration.identity.verify_program(child)
        with self.assertRaises(ValueError):  # roots cannot be rebound after steps
            search.bind_root_program("second", heuristic)

        orphan = Program(id="orphan", parent_id="seed0", lineage=["seed0"], code="x = 3\n")
        with self.assertRaises(ValueError):  # parent_id is not the current head
            search.advance_program("first", orphan)
        with self.assertRaises(ValueError):
            search.advance_program("first", "not a program")

        grandchild = Program(id="child2", parent_id="child1", lineage=["seed0", "child1"], code="x = 4\n")
        search.advance_program("first", grandchild)
        rebuilt = JointSearch.from_record(json.loads(json.dumps(search.to_record())))
        self.assertEqual(rebuilt.program_id(rebuilt.head("first").identity), "child2")
        self.assertEqual(rebuilt.program_id(rebuilt.roots.first.identity), "seed0")
        rebuilt.snapshot().verify_workspaces(grandchild.workspace(), heuristic.workspace())
        with self.assertRaises(ValueError):
            rebuilt.snapshot().verify_workspaces(child.workspace(), heuristic.workspace())


class SearchStepTests(unittest.TestCase):
    def test_step_validation(self):
        a, b = ident("a", "a"), ident("b", "b")
        step = SearchStep("first", a, b, None, 1)
        self.assertEqual(SearchStep.from_record(step.to_record()), step)
        for args in [
            ("third", a, b, None, 1),
            ("first", a, "b", None, 1),
            ("first", a, b, "Bad", 1),
            ("first", a, b, None, 0),
            ("first", a, b, None, 1, 7),
        ]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                SearchStep(*args)


if __name__ == "__main__":
    unittest.main()
