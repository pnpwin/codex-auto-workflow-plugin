"""A moving worktree is neither a missing shell event nor successful evidence."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_checks

w = test_checks.workflow
lc = w.local_checks


class HookRecovery(unittest.TestCase):
    def setUp(self):
        f = self.f = test_checks.WorkflowTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.start()

    def test_motion_restarts_entire_snapshot_once(self):
        original = lc._git
        root = self.f.root
        probe = root / "temp"
        probe.write_text("test data")
        changed = []

        def moving(work, *args, **kw):
            out = original(work, *args, **kw)
            if args[:2] == ("ls-files", "--others") and not changed:
                probe.unlink()
                changed.append(True)
            return out

        with patch.object(lc, "_git", moving), patch.object(lc, "_snapshot_once", wraps=lc._snapshot_once) as spy:
            stable = lc.snapshot(root)
            self.assertEqual(spy.call_count, 2)
        self.assertEqual(stable, lc.snapshot(root))
        with patch.object(lc, "_snapshot_once", side_effect=lc.SnapshotError("unsupported")) as spy:
            with self.assertRaises(lc.SnapshotError):
                lc.snapshot(root)
            self.assertEqual(spy.call_count, 1)

    def test_continuous_writes_lose_all_proof_but_keep_call_pair(self):
        f = self.f
        f.approve()
        old = f.state()
        with patch.object(lc, "_snapshot_once", side_effect=lc.WorkspaceBusy("private")) as scan:
            msg = str(f.post())
            self.assertEqual(scan.call_count, 2)
        self.assertIn("workspace-changing", msg)
        self.assertNotIn("private", msg)
        self.assertEqual(f.select("SELECT decision,returned FROM shell_calls"), [("pass", 1)])
        state = f.state()
        self.assertIsNone(state["critic"])
        self.assertIsNone(state["verifier"])
        self.assertFalse(state.get("delivery_gap"))
        self.assertGreater(state["generation"], old["generation"])
        f.denied(f.push())
        f.approve()
        self.assertNotEqual(f.state()["critic"], old["critic"])

    def test_nested_git_never_disappears_from_scope(self):
        f = self.f
        scratch = f.root / "staging" / "evaluation"
        scratch.mkdir(parents=True)
        f.git("init", "--quiet", "--template=", str(scratch))
        with self.assertRaises(lc.NestedWorktree):
            lc.snapshot(f.root)
        self.assertIn("nested-worktree", str(f.post()))
        f.spawn("critic", allowed=False)
        self.assertIn("nested-worktree", str(f.event("Stop")))
        self.assertEqual(f.state()["phase"], "blocked")
        self.assertTrue((scratch / ".git" / "HEAD").exists())
        self.assertFalse(f.state().get("push"))

    def test_moving_before_review_does_not_consume_assignment(self):
        f = self.f
        with patch.object(lc, "_snapshot_once", side_effect=lc.WorkspaceBusy()):
            f.spawn("critic", allowed=False)
        self.assertFalse(f.state()["pending"])
        f.approve()

    def test_stale_reviewer_cannot_approve_after_motion(self):
        f = self.f
        f.review("critic")
        reviewer = f.spawn("verifier")
        with patch.object(lc, "_snapshot_once", side_effect=lc.WorkspaceBusy()):
            f.finish("verifier", reviewer)
        self.assertIsNone(f.state()["critic"])
        self.assertIsNone(f.state()["verifier"])
        f.approve()

    def test_suite_result_with_unreadable_version_is_retired(self):
        f = self.f
        call = dict(tool_name="Bash", tool_input={"command": "python3 -m unittest"}, tool_use_id="suite")
        self.assertEqual(f.event("PreToolUse", **call), {})
        with patch.object(lc, "_snapshot_once", side_effect=lc.WorkspaceBusy()):
            msg = f.event("PostToolUse", tool_response={"exit_code": 0}, **call)
        self.assertIn("workspace-changing", str(msg))
        self.assertFalse(w.awaiting_results(f.state()))
        self.assertFalse(f.state()["suites"])
        self.assertEqual(f.select("SELECT returned FROM shell_calls"), [(1,)])

    def test_immediate_test_retry_resolves_an_inspection_gap(self):
        f = self.f
        with patch.object(lc, "_snapshot_once", side_effect=lc.SnapshotError()):
            f.post()
        call = dict(tool_name="Bash", tool_input={"command": "python3 -m unittest"}, tool_use_id="retry")
        self.assertEqual(f.event("PreToolUse", **call), {})
        self.assertFalse(f.state().get("workspace_gap"))
        f.event("PostToolUse", tool_response={"exit_code": 1}, **call)
        self.assertIn("unittest-root", f.state()["failed_suites"])
        f.spawn("critic", allowed=False)

    def test_incomplete_snapshot_preserves_pair_and_expires_approvals(self):
        f = self.f
        f.approve()
        with patch.object(lc, "_snapshot_once", side_effect=lc.SnapshotError("PRIVATE")):
            answer = str(f.post())
        self.assertIn("snapshot-incomplete", answer)
        self.assertNotIn("PRIVATE", answer)
        self.assertEqual(f.select("SELECT decision,returned FROM shell_calls"), [("pass", 1)])
        self.assertIsNone(f.state()["critic"])
        self.assertIsNone(f.state()["verifier"])
        f.denied(f.push())
        f.approve()

    def test_incomplete_push_preflight_consumes_prior_authorization(self):
        f = self.f
        f.approve()
        self.assertEqual(f.event("Stop"), {})
        f.turn = "unavailable"
        with patch.object(lc, "_snapshot_once", side_effect=lc.SnapshotError("missing")):
            out = f.event("UserPromptSubmit", prompt="Checks: push origin HEAD")
        self.assertIn("snapshot-incomplete", str(out))
        self.assertIsNone(f.state()["critic"])
        self.assertIsNone(f.state()["verifier"])
        self.assertFalse(f.event("Stop")["continue"])
        f.turn = "later"
        self.assertIn("blocked", str(f.event("UserPromptSubmit", prompt="Checks: push origin HEAD")))
        f.denied(f.push())

    def test_initial_and_automatic_failures_cannot_become_approval(self):
        f = self.f
        f.turn = "new"
        with patch.object(lc, "_snapshot_once", side_effect=lc.WorkspaceBusy()):
            self.assertIn("workspace-changing", str(f.start()))
        f.spawn("critic", allowed=False)
        self.assertFalse(f.event("Stop")["continue"])
        f.turn = "auto"
        f.event("UserPromptSubmit", prompt="Correct the file")
        with patch.object(lc, "_snapshot_once", side_effect=lc.SnapshotError()):
            f.denied(f.shell("touch artifact.md"))
        f.spawn("critic", allowed=False)
        self.assertFalse(f.event("Stop")["continue"])
        f.turn = "fresh"
        f.start()
        f.approve()

    def test_document_access_error_revokes_approval_and_pairs_bash(self):
        f = self.f
        f.root = f.data.parent / "documents"
        f.root.mkdir()
        f.turn = "text"
        doc = f.root / "report.md"
        doc.write_text("Named report")
        f.event("UserPromptSubmit", prompt="Checks: text report.md")
        f.approve()
        doc.rename(f.root / "actual.md")
        doc.symlink_to("actual.md")
        self.assertIn("snapshot-incomplete", str(f.post()))
        self.assertIsNone(f.state()["verifier"])
        self.assertIsNone(f.state()["critic"])
        self.assertEqual(f.select("SELECT decision,returned FROM shell_calls"), [("pass", 1)])
        self.assertFalse(f.event("Stop")["continue"])

    def test_document_motion_is_not_a_successful_read(self):
        f = self.f
        with patch.object(Path, "lstat", side_effect=FileNotFoundError()):
            with self.assertRaises(lc.WorkspaceBusy):
                w.snapshot(f.root, "artifact.md")

    def test_git_root_loss_during_command_revokes_the_bound_task_only(self):
        f = self.f
        f.approve()
        call = dict(tool_name="Bash", tool_input={"command": "ls"}, tool_use_id="vanish")
        self.assertEqual(f.event("PreToolUse", **call), {})
        with patch.object(w, "git_scope", return_value=None):
            f.event("Stop", turn_id="stale")
            self.assertEqual(f.state()["phase"], "approved")
            self.assertIn("context-changed", str(f.event("PostToolUse", tool_response="ok", **call)))
        self.assertIsNone(f.state()["critic"])
        self.assertIsNone(f.state()["verifier"])
        self.assertEqual(f.select("SELECT decision,returned FROM shell_calls"), [("pass", 1)])
        self.assertFalse(f.event("Stop")["continue"])

    def test_git_root_loss_before_separate_push_request(self):
        f = self.f
        f.approve()
        self.assertEqual(f.event("Stop"), {})
        f.turn = "new-push-turn"
        with patch.object(w, "git_scope", return_value=None):
            self.assertIn("snapshot-incomplete", str(f.event("UserPromptSubmit", prompt="Checks: push origin HEAD")))
        self.assertIsNone(f.state()["critic"])
        self.assertIsNone(f.state()["verifier"])
        f.denied(f.push())

    def test_fallback_diagnostic_has_no_untrusted_strings(self):
        f = self.f
        event = dict(session_id="test", turn_id="test", hook_event_name="PreToolUse",
                     cwd=str(f.root), tool_name="Bash", tool_input={"command": "PRIVATE_DETAILS"})
        bad = f.data / "secret-path-marker"
        bad.write_text("PRIVATE_DETAILS")
        script = Path(w.__file__).with_name("checks.py")
        p = subprocess.run([sys.executable, "-I", "-B", str(script)], input=json.dumps(event), text=True,
                           env={**os.environ, "PLUGIN_DATA": str(bad)}, capture_output=True, check=True)
        f.denied(json.loads(p.stdout))
        self.assertIn("[filesystem]", p.stdout)
        self.assertNotIn("secret-path-marker", p.stdout + p.stderr)
        self.assertNotIn("PRIVATE_DETAILS", p.stdout + p.stderr)


if __name__ == "__main__":
    unittest.main()
