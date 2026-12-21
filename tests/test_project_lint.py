"""Exercise trusted per-project selection through real Git and the hook dispatcher."""
from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import patch

import test_commit_lint as fixture
from test_checks import workflow


class ProjectLintTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.CommitTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.root, self.data = self.f.root, self.f.data
        self.project = {"ruff": str(self.f.binary), "review": "off"}
        self.open_prompt()
        self.file = self.root / "target.py"

    def open_prompt(self, **overrides):
        self.f.settings.write_text(json.dumps({"projects": {str(self.root): self.project | overrides}}))
        self.f.turn = str(next(self.f.n))
        self.assertEqual(self.f.event("UserPromptSubmit", prompt="Make the change"), {})

    def state(self):
        with closing(sqlite3.connect(self.data / "checks.sqlite3")) as db:
            return json.loads(db.execute("SELECT state FROM tasks ORDER BY rowid DESC LIMIT 1").fetchone()[0])

    def edit(self, body, *, name="Write", args=None, target=None, **post):
        event = dict(tool_name=name, tool_use_id=str(next(self.f.n)),
                     tool_input={"file_path": "target.py"} if args is None else args)
        self.assertEqual(self.f.event("PreToolUse", **event), {})
        (target or self.file).write_text(body)
        return self.f.event("PostToolUse", **(event | post))

    def test_edit_lint_then_recheck_index_and_no_approval(self):
        reply = self.edit("import os\n")
        self.assertIn("target.py:1: F401", reply["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.file.read_text(), "import os\n")
        self.f.git("add", "target.py")
        self.assertEqual(self.edit("value = 1\n"), {})
        self.f.denied(self.f.pre(), "F401")
        self.f.git("add", "target.py")
        self.assertEqual(self.f.pre(), {})
        self.assertEqual(len(self.f.calls()), 4)
        self.f.denied(self.f.pre("git push origin HEAD"), "approval")
        self.assertEqual(self.f.event("Stop"), {})
        state = self.state()
        self.assertIsNone(state["critic"])
        self.assertIsNone(state["verifier"])
        self.assertNotEqual(state["phase"], "approved")
        self.assertNotIn("target.py", json.dumps(state))
        self.assertNotIn("import os", json.dumps(state))

    def test_early_disabled_keeps_gate_and_skips_scanning(self):
        self.open_prompt(early=False)
        with patch.object(workflow.local_checks, "read_sources", side_effect=AssertionError):
            self.assertEqual(self.edit("import os\n"), {})
        self.assertEqual(self.f.calls(), [])
        self.f.git("add", "target.py")
        self.f.denied(self.f.pre(), "F401")

    def test_patch_and_shell_delta_ignore_untouched_and_repeated_edits(self):
        (self.root / "untouched.py").write_text("import os\n")
        text = "*** Begin Patch\n*** Add File: target.py\n+import os\n*** End Patch"
        self.assertIn("F401", str(self.edit("import os\n", name="apply_patch", args={"patch": text})))
        self.assertEqual(self.edit("import os\n", name="apply_patch", args=text), {})
        self.assertEqual(self.edit("value = 1\n", name="Bash", args={"command": "echo x > target.py"}), {})
        self.assertEqual(self.f.calls(), [["target.py", "import os\n"], ["target.py", "value = 1\n"]])

    def test_unmatched_and_cancelled_returns_cannot_report_success(self):
        args = {"file_path": "target.py"}
        self.assertEqual(self.edit("import os\n", status="cancelled"), {})
        self.assertEqual(self.edit("import os\nx=1\n", tool_use_id="unexpected"), {})
        self.assertEqual(self.f.event("PostToolUse", tool_input=args, tool_name="Write",
                                      tool_use_id="unknown", agent_id="other"), {})
        self.assertEqual(self.f.calls(), [])
        self.assertNotIn("last_lint", self.state())

    def test_wrong_session_and_stale_turn_do_not_pick_up_the_edit(self):
        event = {"tool_name": "Write", "tool_use_id": "id", "tool_input": {"path": "target.py"}}
        self.assertEqual(self.f.event("PreToolUse", **event), {})
        self.file.write_text("import os\n")
        self.f.event("PostToolUse", **event, session_id="unrelated")
        old_turn = self.f.turn
        self.open_prompt()
        self.f.event("PostToolUse", **event, turn_id=old_turn)
        self.f.event("PostToolUse", **event)
        self.assertEqual(self.f.calls(), [])

    def test_invalid_binary_yields_advice_then_holds_commit(self):
        self.open_prompt(ruff=str(self.f.base / "missing"))
        result = self.edit("import os\n")
        self.assertIn("No code defect", str(result))
        self.assertNotIn("F401", str(result))
        self.f.git("add", "target.py")
        self.f.denied(self.f.pre(), "environment")

    def test_no_outside_path_or_symlink_input(self):
        external = self.f.base / "external.py"
        external.write_text("import os\n")
        self.file.symlink_to(external)
        for path in ["target.py", str(external), "../external.py", ".git/config.py"]:
            event = dict(tool_name="Write", tool_use_id=str(next(self.f.n)), tool_input={"path": path})
            self.f.event("PreToolUse", **event)
            self.f.event("PostToolUse", **event)
        self.assertEqual(self.f.calls(), [])

    def test_explicit_review_and_opt_out_override_local_only_default(self):
        self.f.turn = str(next(self.f.n))
        self.assertIn("Selected route: short", str(self.f.event("UserPromptSubmit", prompt="Checks: short")))
        self.f.request("Checks: off")
        self.f.stage("import os\n")
        self.assertEqual(self.f.pre(), {})
        self.assertEqual(self.f.calls(), [])

    def test_invalid_selection_rejected_before_suffix_filtering(self):
        for key, value in [("early", "false"), ("review", "disable"), ("linters", {"custom": {}}),
                           ("linters", {"flake8": {"executable": "/tmp/flake8", "args": ["--help"]}})]:
            self.f.configure(**{key: value})
            with self.subTest(key=key), self.assertRaises(workflow.local_checks.CheckError):
                workflow.local_checks.project_settings(self.root, self.data)

    def test_non_ruff_only_uses_index_and_environment_does_not_appear_as_diagnostic(self):
        exe = self.f.base / "flake8"
        exe.write_text("#!/bin/sh\nexit 0\n")
        exe.chmod(0o700)
        self.project = {"review": "off", "linters": {"flake8": {"executable": str(exe)}}}
        self.open_prompt()
        self.f.stage("import os\n").write_text("value = 7\n")
        with patch.object(workflow.local_checks.linters, "run", return_value=["target.py:1: E501"]) as check:
            self.f.denied(self.f.pre(), "E501")
            self.assertEqual(check.call_args.args[2], {"target.py": b"import os\n"})
            self.assertFalse(check.call_args.kwargs["early"])
        exe.unlink()
        self.f.denied(self.f.pre(), "environment")
        self.assertEqual(self.f.calls(), [])

    def test_only_active_tools_need_installed_binaries(self):
        node = self.f.base / "node"
        node.write_text("#!/bin/sh\nexit 0\n")
        node.chmod(0o700)
        mix = {"node": {"executable": str(node)}, "mypy": {"executable": str(self.f.base / "mypy")}}
        self.open_prompt(ruff=str(self.f.base / "missing-ruff"), linters=mix)
        self.f.stage("let value = 1;\n", "ready.js")
        self.assertEqual(self.f.pre(), {})
        self.f.stage("value = 1\n")
        self.f.denied(self.f.pre(), "environment")

    def test_js_only_worktree_does_not_consult_an_unrelated_ruff(self):
        node = self.f.base / "node"
        node.write_text("#!/bin/sh\nexit 0\n")
        node.chmod(0o700)
        self.f.configure(ruff=str(self.root / "invalid"), linters={"node": {"executable": str(node)}})
        self.f.stage("let value = 1;\n", "ready.js")
        for early in (False, True):
            with self.subTest(early=early):
                self.assertEqual(workflow.local_checks.check(self.root, ["ready.js"], self.data, early=early), [])
        self.file.write_text("answer = 1\n")
        with self.assertRaises(workflow.local_checks.CheckError):
            workflow.local_checks.check(self.root, ["target.py"], self.data)

    def test_reviewed_worktree_uses_phase_before_requiring_mypy(self):
        self.f.configure(linters={"mypy": {"executable": str(self.f.base / "mypy")}})
        baseline = workflow.local_checks.snapshot(self.root)
        state = workflow.fresh(baseline, "short")
        self.file.write_text("answer = 1\n")
        snap = workflow.local_checks.snapshot(self.root)
        with patch.object(workflow.local_checks, "run_ruff", return_value=([], 0)) as ruff:
            self.assertEqual(workflow.diagnostics(state, snap, self.root, self.data, False), [])
            ruff.assert_called_once()
            with self.assertRaises(workflow.local_checks.CheckError):
                workflow.diagnostics(state, snap, self.root, self.data, True)

    def test_changed_selection_invalidates_stable_version(self):
        self.f.binary.write_text("#!/bin/sh\nexit 0\n")
        first = workflow.local_checks.lint_identity(self.root, self.data)
        self.open_prompt(early=False)
        self.assertNotEqual(first, workflow.local_checks.lint_identity(self.root, self.data))

    def test_only_applicable_project_checks_run(self):
        # A missing type checker is immaterial to a Markdown-only commit.
        self.open_prompt(linters={"mypy": {"executable": str(self.f.base / "mypy")}})
        self.f.stage("# Proposal\n", "notes.md")
        self.assertEqual(self.f.pre(), {})
        self.assertEqual(self.f.calls(), [])

    def test_local_route_does_not_authorize_another_repository(self):
        other = self.f.base / "other"
        other.mkdir()
        (other / ".git").mkdir()
        self.assertIsNone(workflow.early_lint.scope(other, other, self.data))
        self.assertFalse(workflow.local_checks.has_lint(workflow.local_checks.project_settings(other, self.data)))

    def test_non_git_named_edit_avoids_tree_scan(self):
        # Arc uses named edit inputs rather than a discovery walk of the mount.
        self.root = self.f.root = self.f.base / "arc"
        self.root.mkdir()
        self.file = self.root / "target.py"
        self.open_prompt()
        with patch.object(workflow.local_checks, "_git", side_effect=AssertionError):
            self.assertIn("F401", str(self.edit("import os\n")))
        self.assertEqual(self.f.event("Stop"), {})
