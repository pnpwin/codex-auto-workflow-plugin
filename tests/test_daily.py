"""Lightweight profile scope and non-identifying receipts from native hooks."""
from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import patch

import test_commit_lint as fixture
from test_checks import workflow


class DailyTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.CommitTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.root, self.data = self.f.root, self.f.data
        self.f.turn = "daily"
        self.project = {"review": "off", "ruff": str(self.f.binary),
                        "early": True, "prompt_guidance": False}
        self.configure({str(self.root): self.project})

    def configure(self, projects, unlisted="off"):
        self.f.settings.write_text(json.dumps({"unlisted": unlisted, "projects": projects}))

    def prompt(self, **kw):
        return self.f.event("UserPromptSubmit", prompt="Fix the faulty function in item.py", **kw)

    def rows(self, sql):
        with closing(sqlite3.connect(self.data / "checks.sqlite3")) as db:
            return db.execute(sql).fetchall()

    def counts(self):
        return dict(self.rows("SELECT kind, count(*) FROM events GROUP BY kind"))

    def edit(self, content, call):
        args = dict(tool_name="Write", tool_use_id=call, tool_input={"file_path": "item.py"})
        self.assertEqual(self.f.event("PreToolUse", **args), {})
        (self.root / "item.py").write_text(content)
        return self.f.event("PostToolUse", **args)

    def test_scoped_profile_does_not_inject_guidance_or_collect_other_tasks(self):
        self.configure({})
        for i, cwd in enumerate((self.root, self.f.base)):
            with self.subTest(cwd=cwd), patch.object(workflow, "snapshot", side_effect=AssertionError):
                context = {"cwd": str(cwd), "session_id": "unlisted-" + str(i)}
                self.assertEqual(self.prompt(**context), {})
                for event in ("PreToolUse", "PostToolUse", "PostModelRequest", "Stop"):
                    self.assertEqual(self.f.event(event, tool_name="Write", tool_use_id="w",
                                                  tool_input={"file_path": "x.py"}, **context), {})
        self.assertEqual(self.rows("SELECT id FROM tasks"), [])
        self.assertEqual(self.rows("SELECT * FROM usage"), [])

    def test_project_and_explicit_routes_take_precedence(self):
        self.configure({})
        self.assertEqual(self.prompt(), {})
        self.f.turn = "explicit"
        result = self.f.event("UserPromptSubmit", prompt="Checks: short\nFix the module")
        self.assertIn("Selected route: short", result["hookSpecificOutput"]["additionalContext"])
        self.configure({str(self.root): {"ruff": str(self.f.binary)}})
        self.f.turn = "listed"
        self.assertIn(workflow.GUIDE, self.prompt()["hookSpecificOutput"]["additionalContext"])
        self.configure({})
        self.f.turn = "empty"
        self.assertEqual(self.prompt(), {})
        self.assertEqual(self.rows("SELECT id FROM tasks WHERE active=1"), [])

    def test_plugin_data_cannot_hide_in_another_directory_of_the_worktree(self):
        nested = self.root / "source"
        nested.mkdir()
        data = self.root / "other" / "data"
        data.mkdir(parents=True, mode=0o700)
        with self.assertRaises(ValueError):
            workflow.handle({"hook_event_name": "UserPromptSubmit", "permission_mode": "default",
                             "session_id": "s2", "turn_id": "t2", "cwd": str(nested),
                             "prompt": "Make the change"}, data)
        self.assertFalse((data / "checks.sqlite3").exists())

    def test_non_git_project_cannot_provide_its_own_plugin_data(self):
        project = self.f.base / "mounted-project"
        data = project / ".checks"
        data.mkdir(parents=True, mode=0o700)
        (data / "local_checks.json").write_text(json.dumps({"projects": {str(project): self.project}}))
        with self.assertRaises(workflow.local_checks.CheckError):
            workflow.local_checks.project_settings(project, data)
        nested = project / "src"
        nested.mkdir()
        checkout = project / "nested-checkout"
        (checkout / ".git").mkdir(parents=True)
        for location in (project, nested, checkout, self.root):
            for prompt in ("Fix the code", "Checks: text notes.md", "Checks: off"):
                with self.subTest(location=location, prompt=prompt), self.assertRaises(ValueError):
                    workflow.handle({"hook_event_name": "UserPromptSubmit", "permission_mode": "default",
                                     "session_id": "s", "turn_id": "t", "cwd": str(location),
                                     "prompt": prompt}, data)
                self.assertEqual(list(data.iterdir()), [data / "local_checks.json"])

    def test_reviewed_document_is_one_safe_operand(self):
        for name in (".env report.md", "notes\tarchive.txt", "-option.md", "../guide.rst", "a;who.txt"):
            with self.subTest(name=name), self.assertRaises(workflow.local_checks.SnapshotError):
                workflow.document_snapshot(self.root, name)
        self.assertEqual(workflow.document_snapshot(self.root, "notes-2026.md").files, {})
        self.f.event("UserPromptSubmit", prompt="Checks: text .env report.md\nReview")
        self.assertEqual(self.rows("SELECT id FROM tasks WHERE active=1"), [])

    def test_explicit_opt_out_can_recover_from_invalid_route_setting(self):
        self.configure({str(self.root): self.project}, unlisted=False)
        self.assertEqual(self.f.event("UserPromptSubmit", prompt="Checks: off\nRepair the settings"), {})
        self.assertEqual(self.f.event("PreToolUse", tool_name="Bash", tool_use_id="fix",
                                      tool_input={"command": "git status"}), {})
        self.assertEqual(self.rows("SELECT enabled FROM prompts WHERE enabled>=0"), [(0,)])
        self.assertEqual(self.rows("SELECT id FROM tasks WHERE active=1"), [])

    def test_invalid_unlisted_setting_does_not_opt_out(self):
        for bad in (None, True, 0, "false", {}, [], "off "):
            self.configure({}, bad)
            with self.assertRaises(workflow.local_checks.CheckError):
                workflow.local_checks.read_settings(self.data)

    def test_only_completed_lint_runs_count_and_no_diagnostics_are_stored(self):
        self.assertEqual(self.prompt(), {})
        self.assertIn("F401", str(self.edit("import os\n", "w1")))
        self.assertEqual(self.edit("import os\n", "w2"), {})
        self.f.git("add", "item.py")
        self.f.denied(self.f.pre(), "F401")
        self.assertEqual(self.edit("value = 1\n", "w3"), {})
        self.f.git("add", "item.py")
        for _ in range(2):
            self.assertEqual(self.f.event("PostToolUse", tool_name="Write", tool_use_id="w3",
                                          tool_input={"file_path": "item.py"}), {})
        self.assertEqual(self.f.pre("git status"), {})
        self.assertEqual(self.f.pre(), {})
        self.f.denied(self.f.pre("git push origin HEAD"), "approval")
        self.assertEqual(self.f.event("Stop"), {})
        self.assertEqual(self.counts(), {"EarlyLintFinding": 1, "EarlyLintClean": 1,
                                         "CommitLintFinding": 1, "CommitLintClean": 1})
        rows = str(self.rows("SELECT * FROM events"))
        for raw in ("import os", "git commit", "item.py", "F401", str(self.root), "faulty"):
            self.assertNotIn(raw, rows)

    def test_no_applicable_input_and_missing_tool_do_not_count_as_clean(self):
        self.assertEqual(self.prompt(), {})
        self.f.stage("text", "readme.md")
        self.assertEqual(self.f.pre(), {})
        self.assertEqual(self.counts(), {})
        self.f.binary.unlink()
        self.assertIn("incomplete", str(self.edit("value = 1\n", "write")))
        self.f.git("add", "item.py")
        self.f.denied(self.f.pre(), "environment")
        self.assertEqual(self.counts(), {"EarlyLintIncomplete": 1, "CommitLintIncomplete": 1})

    def test_late_parent_usage_deduplicates_without_reopening_or_crossing_turns(self):
        self.assertEqual(self.prompt(), {})
        self.assertEqual(self.f.event("Stop"), {})
        usage = dict(request_id="late", status="completed", thread_id="s",
                     token_usage={"input_tokens": 25, "cached_input_tokens": 13, "output_tokens": 5})
        for _ in range(2):
            self.f.event("PostModelRequest", **usage)
        for override in ({"thread_id": "unknown"}, {"agent_id": "worker"}, {"turn_id": "other"}):
            self.f.event("PostModelRequest", **(usage | override | {"request_id": "foreign"}))
        self.assertEqual(self.rows("SELECT id FROM tasks WHERE active=1"), [])
        self.f.turn = "new"
        self.assertEqual(self.prompt(), {})
        self.f.event("PostModelRequest", **(usage | {"turn_id": "daily", "request_id": "stale"}))
        self.assertEqual(self.rows("SELECT role, input_tokens, cached_tokens, output_tokens FROM usage"),
                         [("main", 25, 13, 5)])
