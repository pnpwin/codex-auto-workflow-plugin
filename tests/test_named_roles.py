"""Regression cases for native named assignments, using isolated hook events."""

import json
from pathlib import Path
import unittest

import test_checks


class NamedRoleTests(unittest.TestCase):
    def setUp(self):
        self.f = test_checks.WorkflowTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def call(self, kind="awc_critic", name="review", use="call"):
        args = dict(task_name=name, message="Review the bounded assignment only.")
        if kind is not None:
            args["agent_type"] = kind
        return dict(tool_name="collaborationspawn_agent", tool_input=args, tool_use_id=use)

    def start_child(self, kind="awc_critic", meta_kind="awc_critic", agent="reviewer", **changes):
        f = self.f
        path = f.data.parent / (agent + ".jsonl")
        origin = dict(parent_thread_id=f.session, depth=1, agent_role=meta_kind,
                      agent_path="/root/review") | changes
        meta = {"type": "session_meta", "payload": {
            "id": agent, "source": {"subagent": {"thread_spawn": origin}}
        }}
        path.write_text(json.dumps(meta) + "\n")
        fields = dict(agent_type=kind, agent_id=agent, turn_id=agent + "-turn")
        start = f.event("SubagentStart", transcript_path=str(path), **fields)
        return start, fields | {"agent_transcript_path": str(path)}

    def test_text_or_model_never_authorizes_a_review(self):
        f = self.f
        f.start()
        for kind in (None, "critic", "default", "other", "awc_worker", "AWC_CRITIC"):
            call = self.call(kind)
            call["tool_input"].update(message="AWC critic\nReview.", model="gpt-6.1-terra")
            f.denied(f.event("PreToolUse", **call))
        self.assertFalse(f.state()["pending"])
        f.approve()

    def test_ordinary_delegation_unaffected_and_automatic_architect(self):
        f = self.f
        f.event("UserPromptSubmit", prompt="Discuss a design")
        ordinary = self.call(None)
        ordinary["tool_input"]["message"] = "AWC critic\nA quotation only."
        self.assertEqual(f.event("PreToolUse", **ordinary), {})
        self.assertFalse(f.select("SELECT * FROM tasks"))
        self.assertEqual(f.event("Stop"), {})
        f.turn = "new-work"
        f.event("UserPromptSubmit", prompt="Implement the local change")
        arch = f.spawn("architect")
        self.assertEqual(f.state()["phase"], "architect")
        f.denied(f.shell("touch artifact.md", **arch))
        f.finish("architect", arch)
        self.assertEqual(f.state()["phase"], "work")
        f.review("worker")
        f.approve()

    def test_standby_can_start_named_long_route_before_edits(self):
        f = self.f
        f.event("UserPromptSubmit", prompt="Build the local feature")
        f.event("PreToolUse", tool_input={"command":"proposal"}, tool_name="apply_patch", tool_use_id="idea")
        self.assertEqual(f.state()["phase"], "standby")
        f.review("architect")
        self.assertEqual((f.state()["phase"],f.state()["route"]), ("work","long"))
        f.spawn("critic", allowed=False)
        f.review("worker")
        f.approve()

    def test_native_parent_depth_and_type_required_before_claiming_path(self):
        f = self.f
        f.start()
        call = self.call()
        self.assertEqual(f.event("PreToolUse", **call), {})
        f.event("PostToolUse", tool_response={"task_name":"/root/review"}, **call)
        for i, overrides in enumerate((
            {"meta_kind": None}, {"kind":"awc_verifier"}, {"meta_kind":"awc_worker"},
            {"parent_thread_id":"elsewhere"}, {"depth":2},
            {"kind":"awc_worker","meta_kind":"awc_worker"},
        )):
            start, fields = self.start_child(agent="other"+str(i), **overrides)
            self.assertNotIn("Bound role:", str(start))
            f.denied(f.shell("touch artifact.md", **fields))
            f.finish("critic", fields)
            self.assertIsNone(f.state()["critic"])
        start, fields = self.start_child()
        self.assertIn("Bound role: critic.", str(start))
        f.finish("critic", fields)
        self.assertEqual(f.state()["phase"], "verify")
        f.review("verifier")
        self.assertEqual(f.state()["phase"],"approved")

    def test_changed_tool_input_and_replayed_id_cannot_confirm(self):
        f = self.f
        f.start()
        f.event("PreToolUse", **self.call())
        f.denied(f.event("PreToolUse", **self.call(name="other")))
        f.event("PostToolUse", tool_response={"task_name":"/root/review"},
                **self.call("awc_verifier"))
        _, fields = self.start_child()
        f.finish("critic", fields)
        self.assertIsNone(f.state()["critic"])
        f.denied(f.push())

    def test_stop_with_forged_role_version_or_observation_never_approves(self):
        f = self.f
        f.start()
        for changes in ({"role":"verifier"}, {"version":"another"},
                        {"observation":"not-observed"}, {"evidence":""}):
            child = f.spawn("critic")
            report = {"role":"critic", "verdict":"approve", "evidence":"Examined the fixture"} | changes
            f.event("SubagentStop", last_assistant_message=json.dumps(report), **child)
            self.assertIsNone(f.state()["critic"])
        f.approve()

    def test_early_result_invalidated_by_edit_before_confirmation(self):
        f = self.f
        f.start()
        f.event("PreToolUse", **self.call())
        _, fields = self.start_child()
        f.finish("critic", fields)
        f.file.write_text("changed before confirmation")
        f.event("PostToolUse", tool_response={"task_name":"/root/review"}, **self.call())
        self.assertIsNone(f.state()["critic"])
        f.approve()

    def test_mismatched_requested_and_observed_model_is_reported(self):
        f = self.f
        f.start()
        call = self.call()
        call["tool_input"].update(model="requested", reasoning_effort="medium", fork_turns="none")
        f.event("PreToolUse", **call)
        f.event("PostToolUse", tool_response={"task_name":"/root/review"}, **call)
        _, fields = self.start_child()
        out = f.event("PostModelRequest", model="different", request_id="r",
                      token_usage={"input_tokens":11}, **fields)
        self.assertIn("differ", str(out))
        f.finish("critic", fields)
        self.assertEqual(f.state()["phase"],"blocked")
        f.denied(f.push())

    def test_missing_permission_mode_only_denies_controlled_launch(self):
        f = self.f
        self.assertEqual(f.event("PreToolUse",permission_mode=None,**self.call(None)),{})
        f.start()
        for mode in (None,"plan","dontAsk"):
            f.denied(f.event("PreToolUse",permission_mode=mode,**self.call()))
        self.assertFalse(f.state()["pending"])

    def test_late_mismatch_before_and_after_stop_revokes_send(self):
        for close in (False,True):
            with self.subTest(close=close):
                f = self.f
                f.session = "late-"+str(close)
                f.turn="initial"
                f.start()
                call=self.call()
                call["tool_input"].update(model="expected",reasoning_effort="medium")
                f.event("PreToolUse",**call)
                f.event("PostToolUse",tool_response={"task_name":"/root/review"},**call)
                _,fields=self.start_child()
                f.finish("critic",fields)
                f.review("verifier")
                self.assertEqual(f.state()["phase"],"approved")
                if close:
                    self.assertEqual(f.event("Stop"),{})
                body=dict(model="unexpected",request_id="late-request",**fields)
                self.assertIn("differ",str(f.event("PostModelRequest",**body)))
                self.assertEqual(f.state()["phase"],"blocked")
                self.assertIsNone(f.state()["verifier"])
                f.turn="separate"
                f.event("UserPromptSubmit",prompt="Checks: push origin HEAD")
                f.denied(f.push())

    def test_incomplete_or_failed_evidence_does_not_advance(self):
        f = self.f
        f.start()
        f.review("critic")
        f.review("verifier","missing","Need completed command output")
        for value in ("unknown output", "Process exited with code 0\nOutput:\nclaim",
                      {"stdout":"not confirmed"},
                      {"exit_code":None,"stdout":"no code"},
                      {"exit_code":0,"status":"running","stdout":"in progress"},
                      {"exit_code":0,"session_id":"x","stdout":"still running"},
                      {"exit_code":0,"returncode":1,"stdout":"conflicting codes"},
                      {"exit_code":0,"interrupted":True,"stdout":"cancelled"}):
            f.post(value)
        self.assertEqual(f.state()["evidence"],[])
        f.spawn("verifier", allowed=False)
        f.post({"exit_code":0,"output":"finished observations"})
        f.review("verifier")
        self.assertEqual(f.state()["phase"],"approved")

    def test_matched_shell_edit_enters_work_without_explicit_header(self):
        f = self.f
        f.event("UserPromptSubmit",prompt="Update the artifact")
        args=dict(tool_name="Bash",tool_input={"command":"printf sample > artifact.md"},tool_use_id="write")
        f.event("PreToolUse",**args)
        f.file.write_text("sample")
        f.event("PostToolUse",tool_response={"exit_code":0},**args)
        self.assertEqual(f.state()["phase"],"work")
        self.assertEqual(f.event("Stop")["decision"],"block")

    def test_old_worker_cannot_satisfy_new_architecture(self):
        f = self.f
        f.start("long")
        f.review("architect")
        w = f.spawn("worker")
        f.finish("worker", w)
        f.review("critic", "approach", "Separate independent units")
        f.review("architect")
        state = f.state()
        old = next(i for i in state["agents"].values() if i["role"] == "worker")
        self.assertNotEqual(old["cohort"], state["cohort"])
        test_checks.workflow.apply_receipt(state, "delayed", old)
        self.assertEqual(state["workers"], 0)
        self.assertFalse(test_checks.workflow.eligible(state, "critic"))
        f.finish("worker", w)
        f.spawn("critic", allowed=False)
        f.review("worker")
        f.approve()

    def test_only_literal_pinned_ref_and_unmodified_destination(self):
        f = self.f
        f.start()
        f.approve()
        f.event("Stop")
        f.turn = "later"
        f.event("UserPromptSubmit", prompt="Checks: push origin HEAD")
        head = f.state()["reviewed_head"]
        url = str(f.data.parent / "offline.git")
        for source in (head[:8], "HEAD", "0" * len(head)):
            f.denied(f.shell(f"git push -- {url} {source}:refs/heads/any"))
        f.denied(f.shell(f"git push -- {url} {head}:refs/heads/other-name"))
        # The value is local, the test only constructs PreToolUse events.
        f.git("config", "url." + str(f.data / "rewritten.git") + ".insteadOf", url)
        f.denied(f.push())
        f.git("config", "--unset", "url." + str(f.data / "rewritten.git") + ".insteadOf")
        self.assertEqual(f.push(), {})
        f.denied(f.push())

    def test_plain_stdout_requires_verified_complete_file(self):
        f = self.f
        f.start()
        f.review("critic")
        before = f.state()
        f.review("verifier", "missing", "Need the complete supporting document")
        for value in ("test artifact", "unsubstantiated", "test artifact extra"):
            f.post(value)
        self.assertEqual(f.state()["evidence"], [])
        reply = f.post(f.file.read_text())
        self.assertIn("file bytes only", str(reply))
        self.assertEqual(len(f.state()["evidence"]), 1)
        f.review("verifier")
        self.assertEqual(f.state()["phase"], "approved")
        self.assertEqual(f.state()["critic"], before["critic"])
        self.assertEqual(f.state()["version"], before["version"])

    def test_conflicting_repeat_recorded_without_double_charge(self):
        f = self.f
        f.start()
        info = f.spawn("critic")
        recorded = dict(request_id="r", model="a", effort="medium", status="completed",
                        token_usage={"input_tokens": 19}, **info)
        f.event("PostModelRequest", **recorded)
        f.event("PostModelRequest", **recorded)
        self.assertEqual(f.select("SELECT status,input_tokens FROM usage"), [("completed", 19)])
        f.finish("critic", info)
        f.review("verifier")
        f.event("PostModelRequest", **(recorded | {"effort": "high"}))
        self.assertEqual(f.select("SELECT status,input_tokens FROM usage"), [("conflict", 19)])
        self.assertEqual(f.state()["phase"], "blocked")

    def test_late_fields_merge_and_conflicting_terminal_status_is_recorded(self):
        f = self.f
        f.start()
        child = f.spawn("critic")
        empty = dict(request_id="incomplete", **child)
        f.event("PostModelRequest", **empty)
        f.event("PostModelRequest", **empty, model="role_model", effort="medium",
                status="completed", token_usage={"input_tokens":11})
        sql = "SELECT model,status,input_tokens,cached_tokens FROM usage"
        self.assertEqual(f.select(sql), [("role_model","completed",11,None)])
        f.event("PostModelRequest", **empty, status="failed")
        self.assertEqual(f.select(sql), [("role_model","conflict",11,None)])
        self.assertEqual(f.state()["phase"],"blocked")

    def test_role_files_are_exact_and_model_neutral(self):
        root = Path(__file__).resolve().parents[1]
        package = root / "plugins/auto-workflow-checks/.codex/agents"
        self.assertEqual({p.stem for p in package.glob("*.toml")},
                         {"awc_architect","awc_worker","awc_critic","awc_verifier"})
        for path in package.glob("*.toml"):
            self.assertEqual(path.read_bytes(),(root/"src/checks/agents"/path.name).read_bytes())
            text=path.read_text()
            self.assertIn('name = "'+path.stem+'"',text)
            self.assertNotIn("model =",text)
            self.assertNotIn("model_reasoning_effort =",text)


if __name__ == "__main__":
    unittest.main()
