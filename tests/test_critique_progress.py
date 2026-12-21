"""Fresh evidence on revisions without a global retry cap or a review bypass."""
import shlex
import subprocess
import unittest

import test_checks

w = test_checks.workflow


class CritiqueProgress(unittest.TestCase):
    def setUp(self):
        f = self.f = test_checks.WorkflowTests()
        f.setUp()
        self.addCleanup(f.doCleanups)

    def revise(self, text):
        self.f.file.write_text(text)
        self.f.post()

    def confirm(self):
        f = self.f
        command = w.suite.command("unittest")
        call = dict(tool_name="Bash", tool_input={"command": command}, tool_use_id=str(next(f.calls)))
        self.assertEqual(f.event("PreToolUse", **call), {})
        result = subprocess.run(shlex.split(command), cwd=f.root, text=True, capture_output=True,
                                timeout=15, check=True)
        f.event("PostToolUse", tool_response=result.stdout, **call)

    def test_same_finding_after_unrelated_edits_stops_without_approval(self):
        f = self.f
        f.start()
        f.review("critic", "defect", "empty input loses zero")
        self.revise("an edit")
        f.review("critic", "defect", " empty input\n loses    zero ")
        self.assertEqual(f.state()["critique_stop"], "repeated-finding")
        self.assertEqual(f.state()["phase"], "blocked")
        f.spawn("verifier", allowed=False)
        self.revise("another edit")
        f.spawn("critic", allowed=False)
        f.denied(f.push())
        self.assertIn("Critic repeated", str(f.event("Stop")))
        self.assertNotIn("loses", str(f.state()))

    def test_rejected_artifact_cannot_cycle_back(self):
        f = self.f
        old = f.file.read_text()
        f.start()
        f.review("critic", "defect", "broken first case")
        self.revise("next state")
        self.revise(old)
        f.spawn("critic", allowed=False)
        self.assertEqual(f.state()["critique_stop"], "rejected-version")
        self.assertIsNone(f.state()["critic"])
        self.assertIsNone(f.state()["verifier"])

    def test_distinct_issues_require_fresh_tests_and_still_both_reviews(self):
        f = self.f
        (f.root / "test_repair.py").write_text(
            "import unittest\nclass Test(unittest.TestCase):\n def test_valid(self): pass\n")
        f.start()
        self.confirm()
        for i in range(3):
            f.review("critic", "defect", f"requirement {i} has a concrete failure")
            self.revise(f"corrected revision {i}")
            f.spawn("critic", allowed=False)
            f.spawn("verifier", allowed=False)
            self.assertIn("fresh passing test", w.guidance(f.state()))
            self.confirm()
        f.review("critic")
        self.assertIsNone(f.state()["verifier"])
        f.review("verifier")
        self.assertEqual(f.state()["phase"], "approved")
        self.assertEqual(len(f.state()["findings"]), 3)

    def test_independent_tasks_do_not_inherit_a_rejection(self):
        f = self.f
        f.start()
        f.review("critic", "defect", "unresolved requirement")
        f.turn = "unrelated"
        f.start()
        f.approve()

    def test_approach_can_replan_and_verifier_can_request_more_evidence(self):
        f = self.f
        f.start()
        f.review("critic", "approach", "no plan for invalid inputs")
        f.review("architect")
        f.review("worker")
        self.revise("validation added")
        f.review("critic")
        critic = f.state()["critic"]
        f.review("verifier", "missing", "need the updated file")
        f.post({"exit_code": 0, "stdout": "verified input example"})
        f.review("verifier")
        self.assertEqual(f.state()["critic"], critic)
        self.assertEqual(f.state()["phase"], "approved")


if __name__ == "__main__":
    unittest.main()
