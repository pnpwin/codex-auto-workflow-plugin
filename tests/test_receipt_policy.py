"""Project selection, status interpretation and review barriers, end to end."""
import json
import shlex
import subprocess
import unittest

import test_checks

w = test_checks.workflow
suite = w.suite
PASS = "import unittest\nclass Case(unittest.TestCase):\n def test_ok(self): pass\n"


class Selection(unittest.TestCase):
    def setUp(self):
        f = self.f = test_checks.WorkflowTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.directory = f.root / "tests"
        self.directory.mkdir()
        (self.directory / "test_ok.py").write_text(PASS)
        (self.directory / "test_negative.py").write_text(PASS.replace("pass", "self.fail('intentional')"))

    def configure(self, modules):
        f = self.f
        (f.data / "local_checks.json").write_text(json.dumps({
            "projects": {str(f.root): {"unittest_modules": modules}}
        }))

    def pair(self, modules=(), modify=None, name="unittest"):
        f = self.f
        command = suite.command(name, modules)
        call = dict(tool_name="Bash", tool_input={"command": command}, tool_use_id=str(next(f.calls)))
        self.assertEqual(f.event("PreToolUse", **call), {})
        run = subprocess.run(shlex.split(command), cwd=f.root, text=True, capture_output=True, timeout=15)
        row = json.loads(run.stdout)
        if modify:
            modify(row)
        output = json.dumps(row, separators=(",", ":"), sort_keys=True)
        return str(f.event("PostToolUse", **call, tool_response=output))

    def test_passing_tests_directory_cannot_clear_root_failure(self):
        f = self.f
        top = f.root / "test_top.py"
        top.write_text(PASS.replace("pass", "self.fail('intentional')"))
        (self.directory / "test_negative.py").write_text(PASS)
        f.start()
        call = dict(tool_name="Bash", tool_input={"command": "python3 -m unittest"}, tool_use_id="root")
        self.assertEqual(f.event("PreToolUse", **call), {})
        run = subprocess.run(["python3", "-B", "-m", "unittest"], cwd=f.root, text=True,
                             capture_output=True, timeout=15)
        self.assertEqual(run.returncode, 1)
        f.event("PostToolUse", **call, tool_response={"exit_code": 1, "stderr": run.stderr})
        self.pair()
        self.assertEqual(f.state()["suites"]["unittest"]["outcome"], "passed")
        self.assertEqual(f.state()["failed_suites"], ["unittest-root"])
        f.spawn("critic", allowed=False)
        top.write_text(PASS)
        self.pair()
        f.spawn("critic", allowed=False)
        self.pair(name="unittest-root")
        self.assertEqual(f.state()["suites"]["unittest-root"]["outcome"], "passed")
        f.approve()

    def test_passing_root_cannot_clear_tests_directory_failure(self):
        f = self.f
        (f.root / "test_top.py").write_text(PASS)
        f.start()
        self.pair()
        self.pair(name="unittest-root")
        self.assertEqual(f.state()["suites"]["unittest-root"]["outcome"], "passed")
        self.assertEqual(f.state()["failed_suites"], ["unittest"])
        f.spawn("critic", allowed=False)

    def test_scoped_run_is_mandatory_and_cannot_clear_a_different_failure(self):
        f = self.f
        modules = ["test_ok"]
        self.configure(modules)
        self.assertIn(suite.command("unittest", modules), str(f.start()))
        f.spawn("critic", allowed=False)
        f.denied(f.shell(suite.command("unittest", ["test_negative"])))
        self.pair(modules)
        proof = f.state()["suites"]["unittest-selected"]
        self.assertEqual((proof["outcome"], proof["summary"]["ran"]), ("passed", 1))
        self.assertNotIn("test_ok", str(f.state()))
        self.assertIn("Test failure", self.pair())
        self.pair(modules)
        f.spawn("critic", allowed=False)
        self.assertEqual(f.state()["failed_suites"], ["unittest"])
        (self.directory / "test_negative.py").write_text(PASS)
        self.pair(modules)
        f.spawn("critic", allowed=False)
        self.assertEqual(f.state()["failed_suites"], ["unittest"])
        self.pair()
        f.approve()

    def test_selection_digest_must_match_and_two_agents_are_required(self):
        f = self.f
        self.configure(["test_ok"])
        f.start()
        self.pair(["test_ok"], lambda row: row.update(selection="0"*64))
        f.spawn("critic", allowed=False)
        self.pair(["test_ok"])
        f.approve()
        self.assertNotEqual(f.state()["critic"], f.state()["verifier"])
        f.file.write_text("changed")
        f.post()
        f.spawn("critic", allowed=False)
        self.pair(["test_ok"])
        f.approve()
        self.configure(["test_negative"])
        self.assertFalse(f.event("Stop")["continue"])
        self.assertEqual(f.state()["phase"], "blocked")

    def test_empty_zero_and_unproven_native_success_cannot_approve(self):
        f = self.f
        (self.directory / "test_ok.py").write_text("import unittest\n")
        (self.directory / "test_negative.py").write_text("import unittest\n")
        f.start()
        self.assertIn("No tests collected", self.pair(modify=lambda row: row.update(exit=0)))
        self.assertEqual(f.state()["suites"]["unittest"]["outcome"], "empty")
        f.spawn("critic", allowed=False)
        call = dict(tool_name="Bash", tool_input={"command": "python3 -m unittest"}, tool_use_id="native")
        self.assertEqual(f.event("PreToolUse", **call), {})
        f.event("PostToolUse", **call, tool_response={"exit_code": 0, "output": "done"})
        f.spawn("critic", allowed=False)
        self.assertIn("unittest", f.state()["failed_suites"])
        (self.directory / "test_ok.py").write_text(PASS)
        self.pair()
        f.approve()

    def test_environment_can_be_retested_without_changing_production(self):
        f = self.f
        self.configure(["test_ok"])
        f.start()
        version = f.state()["version"]
        msg = self.pair(["test_ok"], lambda row: row.update(
            exit=127, summary={}, diagnostic="runtime-unavailable"))
        self.assertIn("environment unavailable", msg)
        self.assertNotIn("Fix it", msg)
        f.spawn("critic", allowed=False)
        self.pair(["test_ok"])
        f.approve()
        self.assertEqual(f.state()["version"], version)

    def test_selected_file_must_belong_to_reviewed_tree(self):
        f = self.f
        self.configure(["test_ok"])
        (f.root / ".gitignore").write_text("tests/test_ok.py\n")
        f.start()
        f.denied(f.shell(suite.command("unittest", ["test_ok"])))
        self.assertFalse(f.state().get("suites"))
        (f.root / ".gitignore").write_text("tests/__init__.py\n")
        self.pair(["test_ok"])
        f.approve()
        (self.directory / "__init__.py").write_text("# ignored initializer\n")
        self.assertFalse(f.event("Stop")["continue"])
        self.assertIsNone(f.state()["verifier"])
        self.assertIsNone(f.state()["critic"])

    def test_typed_project_settings_do_not_authorize_shell_fragments(self):
        for value in ([], ["test_ok", "test_ok"], ["../outside"], ["test_x; echo"], "test_ok", [3]):
            self.configure(value)
            with self.assertRaises(w.local_checks.CheckError):
                w.local_checks.project_settings(self.f.root, self.f.data)
        self.assertIsNone(suite.classify({"command": suite.command("unittest") + " test_x; echo"}))

    def test_no_discovery_from_production_python_alone(self):
        f = self.f
        for file in self.directory.iterdir():
            file.unlink()
        (f.root / "__init__.py").write_text("")
        self.assertNotIn("suite.py", str(f.start()))
        f.approve()


if __name__ == "__main__":
    unittest.main()
