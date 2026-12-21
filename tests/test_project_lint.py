"""Exercise trusted per-project selection through real Git and the hook dispatcher."""
import json
import sys
from unittest.mock import patch

from test_commit_lint import LintCase, checks


class ProjectLintTests(LintCase):
    def setUp(self):
        super().setUp()
        self.project = {"ruff": str(self.binary), "early": True}
        self.configure_project()
        self.file = self.root / "target.py"

    def configure_project(self, **overrides):
        self.settings.write_text(json.dumps({"projects": {str(self.root): self.project | overrides}}))
        self.turn = str(next(self.n))

    def edit(self, body, *, name="Write", args=None, target=None, **post):
        event = dict(tool_name=name, tool_use_id=str(next(self.n)),
                     tool_input={"file_path": "target.py"} if args is None else args)
        self.assertEqual(self.event("PreToolUse", **event), {})
        (target or self.file).write_text(body)
        return self.event("PostToolUse", **(event | post))

    def test_edit_lint_then_recheck_the_staged_version(self):
        reply = self.edit("import os\n")
        self.assertIn("target.py:1: F401", reply["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.file.read_text(), "import os\n")
        self.git("add", "target.py")
        self.assertEqual(self.edit("value = 1\n"), {})
        self.denied(self.pre(), "F401")
        self.git("add", "target.py")
        self.assertEqual(self.pre(), {})
        self.assertEqual(len(self.calls()), 4)

    def test_early_disabled_keeps_gate_and_skips_scanning(self):
        self.configure_project(early=False)
        with patch.object(checks.local, "read_sources", side_effect=AssertionError):
            self.assertEqual(self.edit("import os\n"), {})
        self.assertEqual(self.calls(), [])
        self.git("add", "target.py")
        self.denied(self.pre(), "F401")

    def test_patch_and_shell_delta_ignore_untouched_and_repeated_edits(self):
        (self.root / "untouched.py").write_text("import os\n")
        text = "*** Begin Patch\n*** Add File: target.py\n+import os\n*** End Patch"
        self.assertIn("F401", str(self.edit("import os\n", name="apply_patch", args={"patch": text})))
        self.assertEqual(self.edit("import os\n", name="apply_patch", args=text), {})
        self.assertEqual(self.edit("value = 1\n", name="Bash", args={"command": "echo x > target.py"}), {})
        self.assertEqual(self.calls(), [["target.py", "import os\n"], ["target.py", "value = 1\n"]])


    def test_invalid_binary_yields_advice_then_holds_commit(self):
        self.configure_project(ruff=str(self.base / "missing"))
        result = self.edit("import os\n")
        self.assertIn("No code defect", str(result))
        self.assertNotIn("F401", str(result))
        self.git("add", "target.py")
        self.denied(self.pre(), "environment")

    def test_ruff_rejects_oversized_stdout_and_stderr(self):
        for stream in ("stdout", "stderr"):
            with self.subTest(stream=stream):
                self.binary.write_text(
                    f"#!{sys.executable}\n"
                    "import sys, time\n"
                    "print('[]')\n"
                    f"print(' ' * 4096, file=sys.{stream}, flush=True)\n"
                    "time.sleep(10)\n"
                )
                with patch.object(checks.local.linters, "MAX_OUTPUT", 1024):
                    with self.assertRaisesRegex(checks.local.CheckError, "Ruff could not complete") as error:
                        checks.local.run_ruff(
                            self.root, (self.binary, None), {"target.py"}, source=b"value = 1\n", timeout=2,
                        )
                    self.assertIn("output limit", str(error.exception.__cause__))

    def test_no_outside_path_or_symlink_input(self):
        external = self.base / "external.py"
        external.write_text("import os\n")
        self.file.symlink_to(external)
        for path in ["target.py", str(external), "../external.py", ".git/config.py"]:
            event = dict(tool_name="Write", tool_use_id=str(next(self.n)), tool_input={"path": path})
            self.event("PreToolUse", **event)
            self.event("PostToolUse", **event)
        self.assertEqual(self.calls(), [])

    def test_invalid_selection_rejected_before_suffix_filtering(self):
        for key, value in [("early", "false"), ("review", "disable"), ("linters", {"custom": {}}),
                           ("linters", {"flake8": {"executable": "/tmp/flake8", "args": ["--help"]}})]:
            self.configure(**{key: value})
            with self.subTest(key=key), self.assertRaises(checks.local.CheckError):
                checks.local.project_settings(self.root, self.data)

    def test_non_ruff_only_uses_index_and_environment_does_not_appear_as_diagnostic(self):
        exe = self.base / "flake8"
        exe.write_text("#!/bin/sh\nexit 0\n")
        exe.chmod(0o700)
        self.project = {"linters": {"flake8": {"executable": str(exe)}}}
        self.configure_project()
        self.stage("import os\n").write_text("value = 7\n")
        with patch.object(checks.local.linters, "run", return_value=["target.py:1: E501"]) as check:
            self.denied(self.pre(), "E501")
            self.assertEqual(check.call_args.args[2], {"target.py": b"import os\n"})
            self.assertFalse(check.call_args.kwargs.get("early", False))
        exe.unlink()
        self.denied(self.pre(), "environment")
        self.assertEqual(self.calls(), [])

    def test_only_active_tools_need_installed_binaries(self):
        node = self.base / "node"
        node.write_text("#!/bin/sh\nexit 0\n")
        node.chmod(0o700)
        mix = {"node": {"executable": str(node)}, "mypy": {"executable": str(self.base / "mypy")}}
        self.configure_project(ruff=str(self.base / "missing-ruff"), linters=mix)
        self.stage("let value = 1;\n", "ready.js")
        self.assertEqual(self.pre(), {})
        self.stage("value = 1\n")
        self.denied(self.pre(), "environment")



    def test_ruff_identity_changes_with_executable_and_rejects_worktree_target(self):
        project = checks.local.project_settings(self.root, self.data)
        settings = checks.local.ruff_settings(self.root, project)
        first = checks.local.lint_identity(self.root, project, settings)
        self.binary.write_text("#!/bin/sh\nexit 0\n")
        self.assertNotEqual(first, checks.local.lint_identity(self.root, project, settings))
        self.binary.unlink()
        self.binary.symlink_to(self.root / "target.py")
        with self.assertRaises((checks.local.CheckError, OSError)):
            checks.local.ruff_settings(self.root, project)

    def test_only_applicable_project_checks_run(self):
        # A missing type checker is immaterial to a Markdown-only commit.
        self.configure_project(linters={"mypy": {"executable": str(self.base / "mypy")}})
        self.stage("# Proposal\n", "notes.md")
        self.assertEqual(self.pre(), {})
        self.assertEqual(self.calls(), [])

    def test_policy_is_specific_to_a_worktree(self):
        other = self.base / "other"
        other.mkdir()
        (other / ".git").mkdir()
        self.assertEqual(checks.early_lint.scope(other, other, self.data), other)
        self.assertFalse(checks.local.has_lint(checks.local.project_settings(other, self.data)))

    def test_non_git_named_edit_avoids_tree_scan(self):
        # Arc uses named edit inputs rather than a discovery walk of the mount.
        self.root = self.base / "arc"
        self.root.mkdir()
        self.file = self.root / "target.py"
        self.configure_project()
        with patch.object(checks.local, "_git", side_effect=AssertionError):
            self.assertIn("F401", str(self.edit("import os\n")))
