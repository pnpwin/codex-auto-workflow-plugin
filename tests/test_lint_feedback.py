"""Checks should describe recoverable errors without leaking command inputs."""
import os
import unittest
from unittest.mock import patch

import test_commit_lint as fixture
from test_checks import workflow


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.CommitTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.stage("ok = True\n")

    def denied(self, command, reason, **kw):
        reply = self.f.pre(command, **kw)
        item = reply["hookSpecificOutput"]
        self.assertEqual(item["permissionDecision"], "deny")
        msg = item["permissionDecisionReason"]
        self.assertIn("candidate", msg)
        self.assertIn(reason, msg)
        self.assertNotIn("PRIVATE_FIXTURE", msg)
        return msg

    def test_separate_static_reasons(self):
        messages = set()
        for example, reason in (
            ("git status && git commit -m PRIVATE_FIXTURE", "other commands"),
            ('git commit -m "$PRIVATE_FIXTURE"', "expansion"),
            ("git -c a=PRIVATE_FIXTURE commit", "configuration"),
            ("FOO=PRIVATE_FIXTURE git commit", "environment"),
            ("git commit -m 'PRIVATE_FIXTURE", "quoting"),
            ("git --git-dir=PRIVATE_FIXTURE commit", "before commit"),
            ("/opt/PRIVATE_FIXTURE/git commit", "executable path"),
            ("git commit -- PRIVATE_FIXTURE", "commit options or paths"),
        ):
            with self.subTest(example=example):
                msg = self.denied(example, reason)
                self.assertIn("intended full staged commit", msg)
                messages.add(msg)
        self.assertEqual(len(messages), 8)
        self.assertFalse(self.f.calls())
        self.assertEqual(self.f.pre("git commit -m 'fix formatting; keep & symbols'"), {})
        self.assertEqual(len(self.f.calls()), 1)

    def test_invalid_workdir_and_arc_do_not_suggest_switching_tools(self):
        self.denied("git commit", "working directory", workdir=42)
        self.denied("git commit", "not a directory", workdir="target.py")
        msg = self.denied("arc commit -am PRIVATE_FIXTURE", "commit options")
        self.assertIn("arc commit", msg)
        self.assertNotIn("git commit", msg)
        self.assertFalse(self.f.calls())

    def test_index_override_is_not_a_linter_error(self):
        with patch.dict(os.environ, GIT_INDEX_FILE="PRIVATE_FIXTURE"):
            msg = self.denied("git commit -m fix", "Git environment")
        self.assertNotIn("commit -m", msg)
        self.assertFalse(self.f.calls())

    def test_escape_guidance_is_conditional_and_has_syntax_priority(self):
        msg = ("file.py:1:10: [flake8] E999 SyntaxError: unexpected character "
               "after line continuation character")
        length = "file.py:1:80: [flake8] E501 line too long (100 > 79 characters)"
        hint = workflow.local_checks.linters.wrap_hint
        reply = hint([length, msg, msg])
        self.assertEqual(reply.count("apply_patch"), 1)
        self.assertIn("intentional string escapes", reply)
        self.assertNotIn("adjacent", reply)
        self.assertIn("adjacent", hint([length]))
        for different in (msg.replace("flake8", "mypy"), msg.replace("E999", "E901"),
                          "file.py:1:10: [flake8] E999 SyntaxError: invalid syntax", "unavailable"):
            self.assertEqual(hint([different]), "")
