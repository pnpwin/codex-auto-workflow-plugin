"""Verify suite selection and runner receipts with temporary projects."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv

RUNNER = Path(__file__).resolve().parents[1] / "src/checks/suite.py"
SPEC = importlib.util.spec_from_file_location("project_suite", RUNNER)
suite = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(suite)


class ProjectSuitesTest(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        (self.root / "tests").mkdir()

    def write(self, name, content=""):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def execute(self, name, python=sys.executable, env=None):
        proc = subprocess.run([python, "-I", "-B", str(RUNNER), name], cwd=self.root,
                              env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.stderr, "")
        response = {"exit_code": proc.returncode, "stdout": proc.stdout}
        receipt = suite.receipt((name, "runner"), response, self.root)
        self.assertIsNotNone(receipt, proc.stdout)
        self.assertNotIn(str(self.root), proc.stdout)
        return receipt, response

    def test_selects_supported_project_signals(self):
        self.write("tests/subdir/test_ignored.py")
        self.assertIsNone(suite.recommend_suite(self.root))
        self.write("tests/test_one.py")
        self.assertEqual(suite.recommend_suite(self.root), "unittest")
        self.write("tests/one.test.js")
        self.assertIsNone(suite.recommend_suite(self.root))
        self.assertEqual(suite.recommend_suite(self.root, {"tests/test_one.py"}), "unittest")
        self.assertEqual(suite.recommend_suite(self.root, {"tests/one.test.js"}), "node")
        self.write("pyproject.toml", "[build-system]\nrequires = []\n")
        self.assertEqual(suite.recommend_suite(self.root, {"tests/test_one.py", "pyproject.toml"}), "unittest")
        self.write("pyproject.toml", "[tool.pytest.ini_options]\ntestpaths = ['tests']\n")
        self.assertEqual(suite.recommend_suite(self.root, {"tests/test_one.py", "pyproject.toml"}), "pytest")
        self.write("pytest.ini", "[pytest]\n")
        self.assertEqual(suite.recommend_suite(self.root, {"pytest.ini"}), "pytest")
        self.assertIsNone(suite.recommend_suite(self.root, {"pytest.ini", "tests/one.test.js"}))

    def test_ignores_symlinks_and_nested_node_fixtures(self):
        target = self.write("outside.test.js")
        (self.root / "tests/linked.test.js").symlink_to(target)
        self.write("tests/opencode/shadow.test.js")
        self.assertIsNone(suite.recommend_suite(self.root))
        self.assertIsNone(suite.recommend_suite(self.root, {"tests/linked.test.js"}))

    def test_unittest_discovery_records_positive_counts_without_logs(self):
        self.write("helper.py", "VALUE = 1\n")
        self.write("tests/test_basic.py", "import unittest, helper\n"
                   "class Basic(unittest.TestCase):\n"
                   " def test_passes(self):\n"
                   "  print('private output')\n"
                   "  self.assertEqual(helper.VALUE, 1)\n")
        result, response = self.execute("unittest")
        self.assertEqual(result["outcome"], "passed")
        self.assertEqual(result["summary"], suite.counts(1))
        self.assertNotIn("private output", response["stdout"])

    def test_unittest_empty_skipped_and_interrupted_cases(self):
        result, _ = self.execute("unittest")
        self.assertEqual((result["outcome"], result["summary"]["ran"]), ("empty", 0))
        self.write("tests/test_basic.py", "import unittest\n"
                   "class Basic(unittest.TestCase):\n"
                   " def test_skip(self): self.skipTest('reason')\n"
                   " def test_ok(self): pass\n")
        result, _ = self.execute("unittest")
        self.assertEqual((result["outcome"], result["summary"]["skipped"]), ("inconclusive", 1))
        self.write("tests/test_basic.py", "import os\nos._exit(0)\n")
        result, _ = self.execute("unittest")
        self.assertEqual((result["outcome"], result["summary"]), ("inconclusive", {}))

    def test_dependency_requires_proof_and_a_prepared_rerun_passes(self):
        interpreter_dir = self.root / ".fixture-venv"
        venv.EnvBuilder(with_pip=False).create(interpreter_dir)
        interpreter = interpreter_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        self.write("tests/test_import.py", "import unittest, yaml\n"
                   "class Basic(unittest.TestCase):\n"
                   " def test_loaded(self): self.assertEqual(yaml.FIXTURE, 42)\n")
        result, _ = self.execute("unittest", interpreter)
        self.assertEqual(result["outcome"], "inconclusive")
        declaration = self.write("plugins/example/requirements.txt", "PyYAML==6.0.3\n")
        result, _ = self.execute("unittest", interpreter)
        self.assertEqual(result["outcome"], "environment")
        self.write("tests/test_other.py", "import unittest\n"
                   "class Basic(unittest.TestCase):\n"
                   " def test_broken(self): self.fail('real test failure')\n")
        result, _ = self.execute("unittest", interpreter)
        self.assertEqual(result["outcome"], "defect")
        (self.root / "tests/test_other.py").unlink()
        purelib = subprocess.check_output([interpreter, "-I", "-B", "-c",
                                          "import sysconfig; print(sysconfig.get_path('purelib'))"],
                                         text=True, timeout=30).strip()
        Path(purelib, "yaml.py").write_text("FIXTURE = 42\n", encoding="utf-8")
        result, _ = self.execute("unittest", interpreter)
        self.assertEqual((result["outcome"], result["summary"]), ("passed", suite.counts(1)))
        self.assertTrue(declaration.is_file())

    def test_local_imports_are_not_environment_failures(self):
        self.write("local_fixture/__init__.py", "")
        self.write("requirements.txt", "PyYAML==6.0.3\n")
        self.write("tests/test_import.py", "import local_fixture.bogus\n")
        result, _ = self.execute("unittest")
        self.assertEqual(result["outcome"], "defect")
        self.write("tests/test_import.py", "from local_fixture import bogus\n")
        result, _ = self.execute("unittest")
        self.assertEqual(result["outcome"], "defect")

    @unittest.skipUnless(shutil.which("node"), "Node runtime is unavailable")
    def test_node_requires_a_real_test_and_preserves_a_failure(self):
        self.write("tests/f fixture.test.js")
        result, _ = self.execute("node")
        self.assertEqual((result["outcome"], result["summary"]["ran"]), ("empty", 0))
        self.write("tests/check.test.js", "require('node:test')('actual check', () => {})\n")
        result, _ = self.execute("node")
        self.assertEqual((result["outcome"], result["summary"]), ("passed", suite.counts(1)))
        self.write("tests/check.test.js", "require('node:test')('broken', () => { throw Error('failed') })\n")
        result, _ = self.execute("node")
        self.assertEqual(result["outcome"], "defect")

    def test_missing_node_is_measured_before_tests_run(self):
        self.write("tests/example.test.js")
        result, _ = self.execute("node", env={**os.environ, "PATH": ""})
        self.assertEqual(result["outcome"], "environment")

    def test_pytest_terminal_outcomes(self):
        samples = {
            ("1 passed in 0.02s", 0): "passed",
            ("no tests ran in 0.02s", 5): "empty",
            ("1 passed, 1 skipped in 0.02s", 0): "inconclusive",
            ("1 deselected in 0.02s", 5): "inconclusive",
            ("1 error during collection in 0.02s", 2): "defect",
            ("1 passed in 0.02s\nunexplained output", 0): "inconclusive",
            ("internal error\n1 passed in 0.02s", 3): "inconclusive",
        }
        for (detail, code), expected in samples.items():
            with self.subTest(detail=detail, code=code):
                self.assertEqual(suite.outcome("pytest", code, suite.summary("pytest", detail, code)), expected)

    def test_canonical_invocation_and_completed_receipt(self):
        self.write("tests/test_basic.py", "import unittest\n"
                   "class Basic(unittest.TestCase):\n"
                   " def test_works(self): pass\n")
        _, response = self.execute("unittest")
        spec = ("unittest", "runner")
        invocation = suite.command("unittest")
        self.assertEqual(suite.classify({"command": invocation}), spec)
        self.assertIsNone(suite.classify({"command": f"{invocation} extra"}))
        self.assertIsNone(suite.classify({"command": f"{invocation}; echo ok"}))
        self.assertIsNone(suite.receipt(spec, response, self.root / "tests"))
        for changes in ({"exit_code": 1}, {"returncode": 2}, {"session_id": "running"},
                        {"truncated": True}, {"timed_out": True}, {"exit_code": False}):
            self.assertIsNone(suite.receipt(spec, {**response, **changes}, self.root))
        row = json.loads(response["stdout"])
        for changes in ({"summary": {"ran": 9}}, {"diagnostic": "dependency-unavailable"},
                        {"sha256": "bad"}, {"awc_suite": "node"}, {"exit": True}):
            invalid = json.dumps({**row, **changes}, separators=(",", ":"), sort_keys=True)
            self.assertIsNone(suite.receipt(spec, invalid, self.root))
        self.assertIsNone(suite.receipt(spec, json.dumps(row), self.root))
        self.assertIsNone(suite.receipt(spec, response["stdout"] + response["stdout"], self.root))

    def test_permission_failure_needs_evidence(self):
        self.write("tests/test_io.py", "import unittest\nclass Test(unittest.TestCase):\n"
                   " def test_io(self): raise PermissionError('synthetic')\n")
        result, _ = self.execute("unittest")
        self.assertEqual(result["outcome"], "inconclusive")
        self.assertEqual(result["diagnostic"], "execution-unconfirmed")
        self.write("tests/test_problem.py", "import unittest\nclass Test(unittest.TestCase):\n"
                   " def test_defect(self): self.assertEqual(0, 1)\n")
        result, _ = self.execute("unittest")
        self.assertEqual(result["outcome"], "defect")

    def test_native_reports_only_a_proven_failure(self):
        spec = suite.classify({"command": "python3 -m unittest discover -s tests"})
        separator = "-" * 70
        good = f"{separator}\nRan 1 test in 0.001s\n\nOK\n"
        bad = f"{separator}\nRan 1 test in 0.001s\n\nFAILED (failures=1)\n"
        for code, text, expected in ((0, good, "inconclusive"), (1, bad, "defect"),
                                     (1, "interpreter terminated", "inconclusive")):
            receipt = suite.receipt(spec, {"exit_code": code, "output": text}, self.root)
            self.assertEqual(receipt["outcome"], expected)


if __name__ == "__main__":
    unittest.main()
