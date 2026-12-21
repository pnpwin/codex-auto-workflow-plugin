"""The optional pre-edit hint is not part of lint, review or approval."""
import json
import unittest
from unittest.mock import patch

import test_commit_lint as fixture
from test_checks import workflow


class PromptGuidanceTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.CommitTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.settings = {"review": "off", "prompt_guidance": True,
                         "linters": {"flake8": {"executable": str(self.f.binary),
                                                "max_line_length": 93}}}
        self.prompt = "Fix sample.py and preserve the value of TEXT. Make a local commit."

    def send(self, prompt=None, project=None, **kw):
        if project is None:
            project = self.settings
        self.f.settings.write_text(json.dumps({"projects": {str(self.f.root): project}}))
        self.f.turn = str(next(self.f.n))
        return self.f.event("UserPromptSubmit", prompt=prompt or self.prompt, **kw)

    def test_once_on_direct_task_no_external_program_or_source_scan(self):
        with patch.object(workflow.local_checks, "read_sources", side_effect=AssertionError):
            result = self.send()
        out = result["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "UserPromptSubmit")
        message = out["additionalContext"]
        for token in ("Flake8 E501", "93", "spaces", "source", "bytes"):
            self.assertIn(token, message)
        for token in ("TEXT", "sample.py", str(self.f.binary), "approve"):
            self.assertNotIn(token, message)
        self.assertLess(len(message), 360)
        self.assertEqual(self.f.event("UserPromptSubmit", prompt=self.prompt), {})
        self.assertEqual(self.f.calls(), [])
        self.f.denied(self.f.pre("git push origin HEAD"), "approval")

    def test_original_note_case_and_isolated_default(self):
        project = {"review": "off", "prompt_guidance": True,
                   "linters": {"flake8": {"executable": str(self.f.binary)}}}
        prompt = ("This is an isolated local exercise. Edit only sample.py. "
                  "Cap adjust at 99, leaving smaller integers untouched. "
                  "Keep the module constant NOTE exactly.")
        tip = self.send(prompt, project)["hookSpecificOutput"]["additionalContext"]
        for token in ("79", "adjacent", "only", "source", "spaces"):
            self.assertIn(token, tip)
        self.assertNotIn("NOTE", tip)
        self.assertNotIn("99", tip)
        hint = workflow.local_checks.linters.wrap_hint(
            ["example.py:3:80: [flake8] E501 line too long (85 > 79 characters)"])
        self.assertIn("only if its layout may change", hint)

    def test_silent_without_opt_in_or_applicable_intent(self):
        self.assertEqual(self.send(project=self.settings | {"prompt_guidance": False}), {})
        self.assertEqual(self.send(project={"review": "off", "ruff": str(self.f.binary)}), {})
        for prompt in ("Fix index.js", "Fix sample.py.bak", "Update the documentation",
                       "Explain how to fix x.py", "Do not fix x.py", "Explain x.py",
                       "/review x.py", "Checks: off\nFix sample.py", "Fix assets.py/file.md",
                       "Исправлять x.py не надо", "Fix " + "x" * 2048 + " example.py"):
            with self.subTest(prompt=prompt[:50]):
                self.assertEqual(self.send(prompt), {})
        self.assertEqual(self.send(agent_id="other"), {})
        self.assertEqual(self.send(permission_mode="plan"), {})

    def test_filter_and_settings(self):
        settings = self.settings | {"ruff": str(self.f.binary), "early": False}
        settings["linters"].update(mypy={"executable": str(self.f.binary), "strict": True},
                                   pyright={"executable": str(self.f.binary), "node": str(self.f.binary),
                                            "mode": "standard"})
        msg = self.send("Исправь src/main.pyi.", settings)["hookSpecificOutput"]["additionalContext"]
        for name in ("Ruff", "Flake8", "93", "mypy strict", "Pyright mode: standard"):
            self.assertIn(name, msg)
        self.assertNotIn("adjacent", msg)
        msg = self.send("Пожалуйста, исправь app.pyw и сохрани значение строки", settings)
        msg = msg["hookSpecificOutput"]["additionalContext"]
        self.assertIn("adjacent", msg)
        self.assertNotIn("mypy", msg)
        self.assertNotIn("Pyright", msg)
        self.assertEqual(self.send("Edit test.js", settings), {})

    def test_numeric_timer_does_not_get_string_advice(self):
        output = self.send("Update timer.py and preserve old when no deadline is due.")
        hint = output["hookSpecificOutput"]["additionalContext"]
        self.assertIn("E501", hint)
        self.assertNotIn("adjacent", hint)

    def test_skip_external_paths_secondary_examples_and_ambiguous_edits(self):
        for request in (
            "Fix /outside/project-b/file.py", "Исправь /other/project/B/file.py",
            "Update ../project-b/file.py", "Fix src/../else.py", "Fix `~/wrong/file.py`.",
            'Fix "/outside/another project/file.py"', "Fix C:\\repo\\file.py",
            "Fix https://site.test/path/file.py", "Fix good.py and ../other/file.py",
            "Fix a.py and b.py", "Fix README.md. For example:\nEdit module.py",
            "Fix a.py?", "Fix a.py. Edit ../project-b/b.py.", "Fix a.py\nFix b.py",
            "Fix a.py. Also fix ../other/b.py", "Fix a.py\nand /outside/b.py",
            "Исправь a.py. Ещё проверь /other/модуль.pyw.",
            "Fix a.py" + " " * 2048 + "Edit ../outside.py",
            "Исправь опечатку в README.md. Пример команды содержит file.py",
            "Edit README.md mentioning file.py", "Fix the docs. For example:\nEdit example.py",
            "Explain this. Edit file.py", "Review another file. Fix foo.py",
            "Fix .git/metadata.py", "Fix ./nested/.git/bar.py",
        ):
            with self.subTest(request=request):
                self.assertEqual(self.send(request), {})

    def test_local_target_metadata_only_without_following_symlinks(self):
        cat = self.f.root / "sub"
        cat.mkdir()
        (cat / "target.py").write_text("raise RuntimeError('unread')\n")
        (self.f.root / "linked").symlink_to(self.f.base, target_is_directory=True)
        (self.f.root / "link.py").symlink_to(self.f.binary)
        with patch.object(workflow.local_checks, "read_sources", side_effect=AssertionError):
            self.assertIn("E501", str(self.send("Fix `sub/target.py`.")))
            self.assertIn("E501", str(self.send("Create ./new.py")))
            self.assertEqual(self.send("Fix linked/target.py"), {})
            self.assertEqual(self.send("Fix link.py"), {})
            (cat / ".git").write_text("gitdir: ../other")
            self.assertEqual(self.send("Fix sub/target.py"), {})

    def test_policy_does_not_spill_into_review_or_other_project(self):
        for prompt in ("Checks: short\nFix sample.py", "Checks: long\nFix sample.py"):
            self.assertNotIn("Project checks for Python:", str(self.send(prompt)))
        self.assertNotIn("Project checks for Python:", str(self.send(
            project=self.settings | {"review": "required"})))
        # A configured parent and a nested Git checkout, with data outside both.
        parent = self.f.base / "parent"
        parent.mkdir()
        checkout = self.f.root.rename(parent / "work")
        self.f.settings.write_text(json.dumps({"projects": {str(parent): self.settings}}))
        self.f.turn = str(next(self.f.n))
        other = self.f.event("UserPromptSubmit", prompt=self.prompt, cwd=str(checkout))
        self.assertNotIn("Project checks for Python:", str(other))

    def test_rejects_text_and_numbers_not_boolean(self):
        for value in (1, 0, "true", None, ["inject"], {"foo": "bar"}):
            self.f.settings.write_text(json.dumps({"projects": {
                str(self.f.root): self.settings | {"prompt_guidance": value}
            }}))
            with self.assertRaises(workflow.local_checks.CheckError):
                workflow.local_checks.project_settings(self.f.root, self.f.data)

    def test_hint_never_replaces_staged_gate(self):
        self.send(project={"review": "off", "prompt_guidance": True,
                           "ruff": str(self.f.binary), "early": False})
        self.f.stage("import os\n")
        self.f.denied(self.f.pre(), "F401")
        self.f.stage("value = 1\n")
        self.assertEqual(self.f.pre(), {})
