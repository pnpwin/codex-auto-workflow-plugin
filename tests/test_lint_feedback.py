"""Checks should describe recoverable errors without leaking command inputs."""
import os
from unittest.mock import patch

from test_commit_lint import LintCase, checks


class FeedbackTests(LintCase):
    def setUp(self):
        super().setUp()
        self.stage("ok = True\n")

    def denied(self, command, reason, **kw):
        reply = self.pre(command, **kw)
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
        self.assertFalse(self.calls())
        self.assertEqual(self.pre("git commit -m 'fix formatting; keep & symbols'"), {})
        self.assertEqual(len(self.calls()), 1)

    def test_invalid_workdir_and_arc_do_not_suggest_switching_tools(self):
        self.denied("git commit", "working directory", workdir=42)
        self.denied("git commit", "not a directory", workdir="target.py")
        msg = self.denied("arc commit -am PRIVATE_FIXTURE", "commit options")
        self.assertIn("arc commit", msg)
        self.assertNotIn("git commit", msg)
        self.assertFalse(self.calls())

    def test_index_override_is_not_a_linter_error(self):
        with patch.dict(os.environ, GIT_INDEX_FILE="PRIVATE_FIXTURE"):
            msg = self.denied("git commit -m fix", "Git environment")
        self.assertNotIn("commit -m", msg)
        self.assertFalse(self.calls())

    def test_escape_guidance_is_conditional_and_has_syntax_priority(self):
        msg = ("file.py:1:10: [flake8] E999 SyntaxError: unexpected character "
               "after line continuation character")
        length = "file.py:1:80: [flake8] E501 line too long (100 > 79 characters)"
        hint = checks.local.linters.diagnostic_hint
        reply = hint([length, msg, msg])
        self.assertEqual(reply.count("apply_patch"), 1)
        self.assertIn("intentional string escapes", reply)
        self.assertNotIn("adjacent", reply)
        self.assertIn("adjacent", hint([length]))
        for different in (msg.replace("flake8", "mypy"), msg.replace("E999", "E901"),
                          "file.py:1:10: [flake8] E999 SyntaxError: invalid syntax", "unavailable"):
            self.assertEqual(hint([different]), "")


class RuleHintTests(LintCase):
    def test_no_phantom_tip_on_other_rules(self):
        for findings in ([], ["f.py:5 F401"], ["f.py:1:2: [flake8] E302 before"],
                         ["E501.py:1:2: [mypy] assignment"], ["flake8 missing"]):
            self.assertEqual(checks.local.linters.diagnostic_hint(findings), "")

    def test_e501_guidance_for_specific_findings_only(self):
        msg = "sample.py:1:80: [flake8] E501 line too long (85 > 79 characters)"
        hint = checks.local.linters.diagnostic_hint([msg, msg])
        self.assertIn("adjacent literals", hint)
        self.assertIn("exact value", hint)
        self.assertEqual(hint.count("adjacent literals"), 1)
        self.assertNotIn("sample.py", hint)
        self.stage("value = 1\n")
        with patch.object(checks.local, "run_ruff", return_value=([msg], None)):
            denial = self.denied(self.pre(), "E501")
        self.assertIn("stage only", denial)
        self.assertIn("retry", denial)
        self.assertIn(msg, denial)
        self.assertNotIn("NOTE", denial)
        self.assertEqual(self.pre(), {})
