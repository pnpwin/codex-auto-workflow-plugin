"""Versioned test evidence and incomplete shell-delivery controls."""
import json
import shlex
import subprocess
import unittest
from unittest.mock import patch

import test_checks

workflow = test_checks.workflow
suite = workflow.suite


class Receipts(unittest.TestCase):
    def setUp(self):
        f = self.f = test_checks.WorkflowTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        (f.root / "test_local.py").write_text(
            "import unittest\nclass Test(unittest.TestCase):\n"
            "    def test_one(self): self.assertEqual(4, 2+2)\n"
        )
        self.prompt = str(f.start())

    def call(self, cmd, **fields):
        return dict(tool_name="Bash", tool_use_id=str(next(self.f.calls)),
                    tool_input={"command": cmd}, **fields)

    def pair(self, cmd, output):
        call = self.call(cmd)
        self.assertEqual(self.f.event("PreToolUse", **call), {})
        return self.f.event("PostToolUse", tool_response=output, **call)

    def run_suite(self):
        cmd = suite.command("unittest")
        call = self.call(cmd)
        self.assertEqual(self.f.event("PreToolUse", **call), {})
        result = subprocess.run(shlex.split(cmd), cwd=self.f.root, text=True,
                                capture_output=True, timeout=15)
        self.assertEqual(json.loads(result.stdout)["exit"], result.returncode)
        self.f.event("PostToolUse", tool_response=result.stdout, **call)
        return result

    def capture(self, role="verifier"):
        replies = []
        original = workflow.context

        def record(name, msg):
            if name == "SubagentStart":
                replies.append(msg)
            return original(name, msg)

        with patch.object(workflow, "context", side_effect=record):
            fields = self.f.spawn(role)
        self.assertEqual(len(replies), 1)
        return fields, replies[0]

    def test_first_verifier_gets_proof_from_parent(self):
        self.assertIn("suite.py", self.prompt)
        proc = self.run_suite()
        self.assertEqual(proc.returncode, 0)
        f = self.f
        f.review("critic")
        fields, msg = self.capture()
        self.assertIn(f.state()["version"], msg)
        proof = json.loads(msg.split("unknown): ", 1)[1])
        self.assertEqual(len(proof["tests"]), 1)
        result = proof["tests"][0]
        self.assertEqual((result["source"], result["suite"], result["exit"]), ("runner", "unittest-root", 0))
        self.assertIn("output", result)
        self.assertEqual(result["summary"], suite.counts(1))
        self.assertEqual(result["outcome"], "passed")
        self.assertIsNone(result["shell_exit"])
        self.assertIsNone(proof["ruff"])
        self.assertNotIn("Ran 1 test", msg)
        self.assertNotIn(b"Ran 1 test", (f.data/"checks.sqlite3").read_bytes())
        f.finish("verifier", fields)
        self.assertEqual(f.state()["phase"], "approved")

    def test_nonzero_suite_blocks_until_fixed(self):
        f = self.f
        (f.root/"test_local.py").write_text("raise ValueError('PRIVATE_MARKER')\n")
        result = self.run_suite()
        self.assertNotEqual(result.returncode, 0)
        f.spawn("critic", allowed=False)
        self.pair("python3 -B -m unittest -q", "flaky stdout")
        f.spawn("critic", allowed=False)
        self.assertNotIn(b"PRIVATE_MARKER", (f.data/"checks.sqlite3").read_bytes())
        (f.root/"test_local.py").write_text("import unittest\nclass Test(unittest.TestCase):\n def test_valid(self): pass\n")
        self.pair("python3 -B -m unittest -q", {"exit_code": 0, "output": "done"})
        self.assertTrue(workflow.unconfirmed_tests(f.state()))
        self.run_suite()
        self.assertFalse(f.state().get("failed_suites"))
        f.approve()

    def test_stdout_alone_does_not_confirm_a_suite(self):
        f = self.f
        self.pair("python3 -B -m unittest -q", '{"exit_code":0, "stdout":"pass"}')
        f.review("critic")
        fields, msg = self.capture()
        self.assertIn('"exit":null', msg)
        f.finish("verifier", fields, "missing", "Need exit code")
        self.pair("python3 -B -m unittest -q", "Process exited with code 0\nOutput:\npass")
        self.assertEqual(f.state()["evidence"], [])
        self.run_suite()
        before = f.state()
        second, detail = self.capture()
        self.assertIn(before["evidence"][-1], detail)
        f.finish("verifier", second)
        self.assertEqual(f.state()["phase"], "approved")
        self.assertEqual(f.state()["critic"], before["critic"])

    def test_mismatch_and_incomplete_result_cannot_supply_a_status(self):
        good = self.run_suite().stdout
        for wrong in ("", "noise\n"+good, good+good, good.replace('"unittest"', '"pytest"'),
                      good.replace('"exit":0', '"exit":false'), {"stdout":good, "exit_code":1},
                      {"returncode":0,"session_id":"job","stdout":good}):
            self.assertIsNone(suite.receipt(("unittest", "runner"), wrong, self.f.root))
        for bad in ({"exit_code":True}, {"exit_code":0,"returncode":1},
                    {"exit_code":0,"status":"running"}, {"exit_code":0,"success":False},
                    {"exit_code":0,"truncated":True},{"exit_code":0,"interrupted":True}):
            self.assertIsNone(suite.completed_code(bad))
        for command in (suite.command("unittest")+" ; echo", "echo "+good, "python3 -c 'print(1)'"):
            self.assertIsNone(suite.classify({"command":command}))

    def test_delayed_test_after_edit_is_not_bound(self):
        f = self.f
        call = self.call("python3 -B -m unittest -q")
        f.event("PreToolUse", **call)
        f.file.write_text("changed")
        f.event("PostToolUse", tool_response={"exit_code":0}, **call)
        self.assertFalse(f.state().get("suites"))
        f.review("critic")
        fields, msg = self.capture()
        self.assertIn('"tests":[]', msg)
        f.finish("verifier", fields, "missing")
        self.pair("python3 -B -m unittest -q", {"returncode":0,"output":"pass"})
        self.assertFalse(f.state()["evidence"])
        self.run_suite()
        self.assertTrue(f.state()["evidence"])
        f.file.write_text("again")
        f.spawn("verifier", allowed=False)
        self.assertFalse(f.state().get("suites"))

    def test_unknown_post_is_not_approval(self):
        f = self.f
        f.review("critic")
        fields = f.spawn("verifier")
        f.event("PostToolUse", **self.call("cat artifact.md", **fields), tool_response="ok")
        f.finish("verifier", fields)
        self.assertTrue(f.state()["delivery_gap"])
        self.assertEqual(f.state()["phase"],"blocked")
        f.denied(f.push())

    def test_denial_is_accounted_and_missing_can_recover(self):
        f = self.f
        f.review("critic")
        fields = f.spawn("verifier")
        answer = f.shell("python3 -B -m unittest -q", **fields)
        f.denied(answer)
        self.assertIn("missing", str(answer))
        f.finish("verifier", fields, "missing", "Need tests")
        self.run_suite()
        f.review("verifier")
        self.assertEqual(f.state()["phase"], "approved")
        self.assertEqual(f.select("SELECT decision,returned FROM shell_calls ORDER BY rowid"),
                         [("deny",0),("pass",1)])

    def test_missing_post_does_not_count_as_read(self):
        f = self.f
        f.review("critic")
        fields = f.spawn("verifier")
        call = self.call("cat artifact.md", **fields)
        f.event("PreToolUse", **call)
        f.finish("verifier", fields)
        self.assertIsNone(f.state()["verifier"])
        f.event("PostToolUse", tool_response=f.file.read_text(), **call)
        self.assertIsNone(f.state()["verifier"])
        f.review("verifier")
        self.assertEqual(f.state()["phase"],"approved")

    def test_handler_interruption_leaves_only_entry(self):
        f = self.f
        c = self.call("cat artifact.md")
        with patch.object(workflow, "run", side_effect=RuntimeError("aborted")):
            with self.assertRaises(RuntimeError):
                f.event("PreToolUse", **c)
        self.assertEqual(f.select("SELECT decision,returned FROM shell_calls"), [("entered",0)])
        f.event("PostToolUse", tool_response="ok", **c)
        self.assertTrue(f.state()["delivery_gap"])

    def test_successful_post_replay_and_changed_parameters(self):
        f = self.f
        c = self.call("cat artifact.md")
        f.event("PreToolUse", **c)
        f.event("PostToolUse", tool_response=f.file.read_text(), **c)
        before = f.state()
        f.event("PostToolUse", tool_response=f.file.read_text(), **c)
        self.assertEqual(before, f.state())
        f.denied(f.event("PreToolUse", **c))
        f.event("PostToolUse", **(c | {"tool_input":{"command":"ls"}}))
        self.assertTrue(f.state()["delivery_gap"])

    def test_other_session_cannot_contribute_results(self):
        f = self.f
        self.run_suite()
        f.session = "other"
        f.start()
        f.review("critic")
        _, msg = self.capture()
        self.assertIn('"tests":[]', msg)
        self.assertNotIn('"exit":0', msg)

    def test_approval_expires_on_test_rerun(self):
        self.f.approve()
        self.run_suite()
        self.assertIsNone(self.f.state()["verifier"])
        self.assertIsNone(self.f.state()["critic"])

    def overlapping(self, first, second, *, reverse=False, runner=True):
        f = self.f
        commands = ("python3 -B -m unittest -q",
                    suite.command("unittest") if runner else "python3 -m unittest -q")
        calls = [(self.call(command), result) for command, result in zip(commands, (first, second))]
        for call, _ in calls:
            self.assertEqual(f.event("PreToolUse", **call), {})
        if reverse:
            calls.reverse()
        (one, value), (two, other) = calls
        f.event("PostToolUse", tool_response=value, **one)
        # A duplicate return must not complete the other command.
        f.event("PostToolUse", tool_response=value, **one)
        self.assertIn("unittest-root", f.state()["pending_suites"])
        self.assertNotIn("unittest-root", f.state()["suites"])
        f.spawn("critic", allowed=False)
        reply = f.event("PostToolUse", tool_response=other, **two)
        self.assertFalse(f.state()["pending_suites"])
        return reply

    def test_overlapping_suite_cannot_replace_pending_failure(self):
        f = self.f
        proof = self.run_suite().stdout
        for reverse in (False, True):
            self.overlapping({"exit_code": 1}, proof, reverse=reverse)
            self.assertEqual(f.state()["failed_suites"], ["unittest-root"])
            self.assertEqual(f.state()["suites"]["unittest-root"]["exit"], 1)
            f.spawn("critic", allowed=False)
            self.overlapping({"exit_code": 0}, "invalid runner output", reverse=reverse)
            self.assertEqual(f.state()["failed_suites"], ["unittest-root"])
            f.spawn("critic", allowed=False)
        self.run_suite()
        f.approve()

    def test_parallel_stdout_and_runner_require_separate_confirmation(self):
        f = self.f
        proof = self.run_suite().stdout
        for reverse in (False, True):
            reply = self.overlapping("OK", proof, reverse=reverse)
            self.assertIn("on its own", str(reply))
            self.assertIsNone(f.state()["suites"]["unittest-root"]["exit"])
            self.assertEqual(f.state()["suites"]["unittest-root"]["overlapping_calls"], 2)
            f.review("critic")
            f.review("verifier")
            self.assertIsNone(f.state()["verifier"])
            self.run_suite()
            f.review("verifier")
            self.assertEqual(f.state()["phase"], "approved")

    def test_parallel_confirmed_pass_and_separate_suite(self):
        f = self.f
        proof = self.run_suite().stdout
        self.pair("pytest -q", {"exit_code": 1})
        self.overlapping({"exit_code": 0}, proof, reverse=True)
        self.assertEqual(f.state()["suites"]["unittest-root"]["outcome"], "inconclusive")
        self.assertEqual(f.state()["failed_suites"], ["pytest"])
        self.pair("pytest -q", {"exit_code": 0})
        self.overlapping({"exit_code": 0}, {"exit_code": 0}, runner=False)
        self.assertEqual(f.state()["suites"]["unittest-root"]["overlapping_calls"], 2)
        # A bare process exit does not prove that any tests ran. Each suite
        # needs its own nonempty confirmation after an ambiguous return.
        f.spawn("critic", allowed=False)
        simulated = dict(awc_suite="pytest", exit=0, sha256="d"*64, diagnostic=None,
                         cwd=suite.cwd_digest(f.root), summary=suite.counts(1))
        self.pair(suite.command("pytest"), json.dumps(simulated, sort_keys=True, separators=(",", ":")))
        self.assertTrue(workflow.unconfirmed_tests(f.state()))
        self.run_suite()
        f.approve()

    def test_parallel_evidence_waits_for_last_result_and_uses_current_version(self):
        f = self.f
        f.review("critic")
        f.review("verifier", "missing", "Need tests")
        a, b = [self.call("python3 -m unittest -q") for _ in range(2)]
        for call in (a, b):
            self.assertEqual(f.event("PreToolUse", **call), {})
        f.event("PostToolUse", tool_response={"exit_code": 0}, **a)
        self.assertFalse(f.state()["evidence"])
        f.spawn("verifier", allowed=False)
        f.file.write_text("changed after first test")
        f.post()
        f.spawn("critic", allowed=False)
        self.run_suite()
        before = f.state()["suites"]
        f.spawn("critic", allowed=False)
        f.event("PostToolUse", tool_response={"exit_code": 1}, **b)
        self.assertEqual(f.state()["suites"], before)
        self.assertFalse(f.state()["evidence"])
        f.approve()

    def test_multiple_prior_generations_require_each_matching_return(self):
        f = self.f
        a = self.call("python3 -B -m unittest -q")
        b = self.call("pytest -q")
        for i, call in enumerate((a, b)):
            self.assertEqual(f.event("PreToolUse", **call), {})
            f.file.write_text("revision " + str(i))
            f.post()
        self.run_suite()
        for _ in range(2):
            f.event("PostToolUse", tool_response={"exit_code": 0}, **b)
            f.spawn("critic", allowed=False)
        f.event("PostToolUse", tool_response={"exit_code": 1}, **a)
        self.assertFalse(f.state().get("failed_suites"))
        self.assertEqual(set(f.state()["suites"]), {"unittest-root"})
        f.approve()

    def test_pending_call_from_previous_version_keeps_identity(self):
        state = self.f.state()
        call = self.call("python3 -B -m unittest discover -s tests -q")
        call.update(cwd=str(self.f.root), turn_id="previous")
        state["pending_suites"] = {"unittest": [workflow.tool_stamp(call), state["generation"], None]}
        self.assertIsNone(workflow.finish_suite(state, dict(call, tool_use_id="wrong")))
        self.assertTrue(state["pending_suites"])
        self.assertIsNone(workflow.finish_suite(state, dict(call, tool_response={"exit_code": 0})))
        self.assertEqual(state["suites"]["unittest"]["exit"], 0)
        self.assertTrue(workflow.unconfirmed_tests(state))
        self.assertFalse(state["pending_suites"])

    def test_running_result_never_clears_an_older_barrier(self):
        f = self.f
        call = self.call("python3 -m unittest -q")
        self.assertEqual(f.event("PreToolUse", **call), {})
        f.file.write_text("changed while testing")
        reply = f.event("PostToolUse", tool_response={"status": "running"}, **call)
        self.assertIn("still running", str(reply))
        self.run_suite()
        f.spawn("critic", allowed=False)
        self.assertTrue(f.state()["previous_suite_calls"])

    def test_session_handle_is_not_a_terminal_suite_result(self):
        f = self.f
        self.pair("python3 -B -m unittest -q", {"session_id": 45, "output": "OK"})
        self.run_suite()
        f.spawn("critic", allowed=False)
        self.assertTrue(f.state()["pending_suites"])
        self.assertFalse(f.state().get("suites"))

    def test_short_guidance_preserves_first_hint_and_approval_reset(self):
        f = self.f
        for token in ("awc_architect", "awc_worker", "awc_critic", "awc_verifier",
                      "agent_type", "AGENTS.md", "model", "reasoning_effort", "Selected route: short"):
            self.assertIn(token, self.prompt)
        self.assertEqual(self.prompt.count("suite.py"), 1)
        for value in ("one", "two"):
            f.file.write_text(value)
            msg = f.post()["hookSpecificOutput"]["additionalContext"]
            self.assertEqual(msg, "Version changed.")
        f.approve()
        f.file.write_text("after approval")
        ctx = f.post()["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Approvals expired", ctx)
        self.assertIn("awc_critic", ctx)
        self.assertNotIn("suite.py", ctx)
        self.assertIsNone(f.state()["verifier"])
        self.assertIsNone(f.state()["critic"])

    def test_native_unknown_cannot_be_approved_even_with_favorable_verdict(self):
        f = self.f
        self.pair("python3 -B -m unittest -q", "OK")
        f.review("critic")
        f.review("verifier")
        self.assertIsNone(f.state()["verifier"])
        self.assertEqual(f.state()["phase"], "verify")
        self.run_suite()
        f.review("verifier")
        self.assertEqual(f.state()["phase"], "approved")

    def test_explicit_native_failure_and_incomplete_status(self):
        f = self.f
        for result in ({"exit_code": 1, "success": False}, {"returncode": 2, "status": "failed"}):
            self.pair("python3 -B -m unittest -q", result)
            self.assertIn(f.state()["suites"]["unittest-root"]["exit"], (1, 2))
            f.spawn("critic", allowed=False)
        self.pair("python3 -B -m unittest -q", {"exit_code": 0, "truncated": True})
        f.spawn("critic", allowed=False)
        self.run_suite()
        f.approve()

    def test_runner_scope_and_outer_status_are_separate(self):
        f = self.f
        body = self.run_suite().stdout
        spec = ("unittest", "runner")
        self.assertIsNone(suite.receipt(spec, body, f.data))
        captured = suite.receipt(spec, {"exit_code": 0, "stdout": body}, f.root)
        self.assertEqual((captured["exit"], captured["shell_exit"]), (0, 0))
        call = self.call(suite.command("unittest"))
        f.event("PreToolUse", **call)
        f.event("PostToolUse", tool_response=body, interrupted=True, **call)
        self.assertEqual(f.state()["failed_suites"], ["unittest-root"])
        f.spawn("critic", allowed=False)

    def test_already_presented_suite_cannot_supply_new_evidence(self):
        f = self.f
        self.run_suite()
        f.review("critic")
        f.review("verifier", "missing", "Need the source")
        self.run_suite()
        self.pair("python3 -B -m unittest -q", {"exit_code": 0})
        self.assertEqual(f.state()["evidence"], [])
        f.spawn("verifier", allowed=False)
        self.assertTrue(workflow.unconfirmed_tests(f.state()))
        self.run_suite()
        self.assertFalse(workflow.unconfirmed_tests(f.state()))
        self.assertEqual(f.state()["evidence"], [])
        self.pair("cat artifact.md", f.file.read_text())
        f.review("verifier")
        self.assertEqual(f.state()["phase"], "approved")

    def test_interrupted_or_unconfirmed_read_is_not_a_valid_review(self):
        f = self.f
        f.review("critic")
        for bad in ({"exit_code": 1}, {"exit_code": 0, "truncated": True},
                    {"exit_code": 0, "interrupted": True}, None, "partial", ""):
            fields = f.spawn("verifier")
            call = self.call("cat artifact.md", **fields)
            f.event("PreToolUse", **call)
            f.event("PostToolUse", tool_response=bad, **call)
            f.finish("verifier", fields)
            self.assertIsNone(f.state()["verifier"])
        fields = f.spawn("verifier")
        call = self.call("cat artifact.md", **fields)
        f.event("PreToolUse", **call)
        f.event("PostToolUse", tool_response=f.file.read_text(), **call)
        f.finish("verifier", fields)
        self.assertEqual(f.state()["phase"], "approved")

    def test_negative_dispatch_status_and_interrupted_stop(self):
        f = self.f
        for n, flag in enumerate(({"success": False}, {"cancelled": True}, {"status": "failed"})):
            name = "rejected" + str(n)
            data = dict(tool_name="spawn_agent", tool_use_id="c" + str(n),
                        tool_input={"task_name": name, "agent_type": "awc_critic", "message": "Read"})
            self.assertEqual(f.event("PreToolUse", **data), {})
            reply = {"task_name": "/root/" + name, **flag}
            f.event("PostToolUse", tool_response=reply, **data)
            self.assertFalse(f.state()["pending"])
        fields = f.spawn("critic")
        f.finish("critic", fields | {"interrupted": True})
        self.assertIsNone(f.state()["critic"])
        f.approve()

    def test_partial_read_is_specific_to_file_and_reviewer(self):
        f = self.f
        f.review("critic")

        def read(fields, path, output):
            event = self.call("cat " + path, **fields)
            self.assertEqual(f.event("PreToolUse", **event), {})
            f.event("PostToolUse", tool_response=output, **event)

        for bad in ("not found", {"exit_code": 0}, {"exit_code": 0, "stdout": "partial"}):
            fields = f.spawn("verifier")
            read(fields, "artifact.md", f.file.read_text())
            read(fields, "test_local.py", bad)
            read(fields, "artifact.md", f.file.read_text())
            f.finish("verifier", fields)
            self.assertIsNone(f.state()["verifier"])
        fields = f.spawn("verifier")
        read(fields, "artifact.md", "partial")
        read(fields, "./artifact.md", {"exit_code": 0, "stdout": f.file.read_text()})
        f.finish("verifier", fields)
        self.assertEqual(f.state()["phase"], "approved")

    def test_discovery_cannot_attest_an_artifact(self):
        f = self.f
        for follow in (False, True):
            fields = f.spawn("critic")
            args = self.call("ls artifact.md", **fields)
            self.assertEqual(f.event("PreToolUse", **args), {})
            f.event("PostToolUse", tool_response={"exit_code": 0, "stdout": "artifact.md"}, **args)
            if follow:
                args = self.call("cat artifact.md", **fields)
                f.event("PreToolUse", **args)
                f.event("PostToolUse", tool_response=f.file.read_text(), **args)
            f.finish("critic", fields)
            self.assertEqual(bool(f.state()["critic"]), follow)

    def test_explicit_blocked_is_terminal_even_with_positive_tests(self):
        f = self.f
        self.run_suite()
        f.review("critic")
        f.review("verifier", "blocked", "No access to a required external source")
        self.assertEqual(f.state()["phase"], "blocked")
        f.spawn("verifier", allowed=False)
        f.denied(f.push())
        self.assertIsNone(f.state()["verifier"])

    def test_list_evidence_enters_missing_and_still_requires_a_new_observation(self):
        f = self.f
        f.review("critic")
        verifier = f.spawn("verifier")
        report = {"role": "verifier", "verdict": "missing", "evidence": ["First file read", "Test status"],
                  "findings": [], "gaps": ["Need original file bytes"]}
        f.event("SubagentStop", **verifier, last_assistant_message=json.dumps(report))
        self.assertEqual(f.state()["phase"], "missing")
        f.spawn("verifier", allowed=False)
        self.pair("cat artifact.md", f.file.read_text())
        f.review("verifier", "approve", ["Compared source", "Confirmed coverage"])
        self.assertEqual(f.state()["phase"], "approved")

    def test_reject_ambiguous_evidence_or_open_gaps(self):
        f = self.f
        f.review("critic")
        for bad in (None, {}, [], [""], ["test", False], ["abc", {}], "  ", 42):
            f.review("verifier", "approve", bad)
            self.assertIsNone(f.state()["verifier"])
        verifier = f.spawn("verifier")
        report = {"role": "verifier", "verdict": "approve", "evidence": ["A"], "gaps": ["B"]}
        f.event("SubagentStop", **verifier, last_assistant_message=json.dumps(report))
        self.assertIsNone(f.state()["verifier"])
        self.assertEqual(workflow.review_text(["A", "B "]), workflow.review_text(" a   B"))
        f.review("verifier", "approve", ["A", "B"])
        self.assertEqual(f.state()["phase"], "approved")

    def test_changed_file_and_untouched_test_have_different_receipts(self):
        f = self.f
        f.file.write_text("changed")
        f.post()
        f.review("critic")
        fields, ctx = self.capture()
        self.assertIn('"vs_task_start":{"added":0,"modified":1,"removed":0}', ctx)
        for file, relation in ((f.file, "modified"), (f.root / "test_local.py", "unchanged")):
            args = self.call("cat " + file.name, **fields)
            f.event("PreToolUse", **args)
            report = f.event("PostToolUse", tool_response=file.read_text(), **args)
            detail = report["hookSpecificOutput"]["additionalContext"]
            self.assertIn(workflow.digest(file.read_text()), detail)
            self.assertIn("File " + relation + " since task start", detail)
            self.assertNotIn(file.name, detail)
        f.finish("verifier", fields, evidence=["Report verified"])
        self.assertEqual(f.state()["phase"], "approved")

    def test_empty_and_whitespace_files_require_exact_bytes(self):
        f = self.f
        (f.root / "__init__.py").write_bytes(b"")
        (f.root / "spaces.txt").write_bytes(b"  \n")
        f.post()
        f.review("critic")
        fields = f.spawn("verifier")
        for path, output in (("__init__.py", ""), ("spaces.txt", "  \n")):
            args = self.call("cat " + path, **fields)
            f.event("PreToolUse", **args)
            result = f.event("PostToolUse", tool_response=output, **args)
            self.assertIn(workflow.digest(output), str(result))
        f.finish("verifier", fields)
        self.assertEqual(f.state()["phase"], "approved")

    def test_duplicate_verdict_or_gaps_cannot_override_a_refusal(self):
        f = self.f
        f.review("critic")
        for extra in ('"verdict":"blocked",', '"gaps":["missing proof"],', '"evidence":"",'):
            fields = f.spawn("verifier")
            message = ('{"role":"verifier",' + extra +
                       '"verdict":"approve","evidence":"ok","gaps":[]}')
            f.event("SubagentStop", **fields, last_assistant_message=message)
            self.assertIsNone(f.state()["verifier"])
        f.review("verifier")
        self.assertEqual(f.state()["phase"], "approved")

    def test_first_two_parallel_auto_edits_both_have_receipts(self):
        f = self.f
        f.turn = "auto-1"
        f.event("UserPromptSubmit", prompt="Adjust the local artifact")
        first = self.call("touch artifact.md")
        second = self.call("touch test_local.py")
        self.assertEqual(f.event("PreToolUse", **first), {})
        self.assertEqual(f.event("PreToolUse", **second), {})
        f.file.write_text("changed")
        f.event("PostToolUse", tool_response="", **second)
        f.event("PostToolUse", tool_response="", **first)
        self.assertEqual(f.select("SELECT decision,returned FROM shell_calls"),
                         [("pass", 1), ("pass", 1)])
        self.assertEqual(f.state()["phase"], "work")
        f.approve()
