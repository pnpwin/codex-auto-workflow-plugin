"""Temporal isolation of synthetic Codex hook payloads on one local SQLite store."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_checks


class TemporalIsolationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name) / "home"
        home.mkdir()
        environment = patch.dict(os.environ, {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "PYTHONNOUSERSITE": "1",
        }, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.fixture = test_checks.WorkflowTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def counts(self):
        return tuple(self.fixture.select(f"SELECT count(*) FROM {table}")[0][0]
                     for table in ("events", "usage", "tasks", "bindings"))

    def test_changed_cwd_cannot_lose_review_restrictions(self):
        f = self.fixture
        f.start()
        child = f.spawn("critic")
        other = f.root / "nested"
        other.mkdir()
        f.denied(f.shell("touch file", cwd=str(other), **child))
        self.assertFalse(f.event("Stop", cwd=str(other))["continue"])
        self.assertEqual(f.state()["phase"], "work")

    def test_late_child_metrics_follow_dispatch_version(self):
        f = self.fixture
        f.start()
        child = f.spawn("critic")
        earlier = f.state()["version"]
        f.file.write_text("changed")
        f.post()
        self.assertNotEqual(f.state()["version"], earlier)
        self.usage(**child)
        self.assertEqual(f.select("SELECT version FROM usage"), [(earlier,)])

    def test_approval_is_rechecked_before_followup_send(self):
        f = self.fixture
        f.start()
        f.approve()
        f.event("Stop")
        f.file.write_text("new physical edit")
        f.turn = "later"
        self.assertIn("blocked", str(f.event("UserPromptSubmit", prompt="Checks: push origin HEAD")))
        f.denied(f.push())
        self.assertIsNone(f.state()["verifier"])

    def test_retirement_does_not_restore_stale_verdict_before_stop(self):
        f = self.fixture
        f.start()
        f.approve()
        f.file.write_text("changed before Stop")
        f.turn = "early-handoff"
        self.assertIn("blocked", str(f.event("UserPromptSubmit", prompt="Checks: push origin HEAD")))
        f.denied(f.push())
        self.assertIsNone(f.state()["critic"])
        self.assertIsNone(f.state()["verifier"])

    def test_transport_fields_do_not_count_as_new_evidence(self):
        f = self.fixture
        f.start()
        f.review("critic")
        f.review("verifier", "missing", "no source")
        f.post({"exit_code":0, "stdout":"same", "duration_ms":3})
        f.post({"exit_code":0, "stdout":"same", "duration_ms":9})
        f.post("Chunk ID: new\nWall time: 3 seconds\nProcess exited with code 0\nOutput:\nsame\n")
        self.assertEqual(len(f.state()["evidence"]), 1)

    def test_document_basename_cleared_on_replacement(self):
        f = self.fixture
        f.event("UserPromptSubmit", prompt="Checks: text report.md")
        f.turn = "replacement"
        f.start()
        self.assertNotIn("report.md", str(f.select("SELECT state FROM tasks")))

    def test_terminal_block_survives_shared_edit(self):
        f = self.fixture
        f.start()
        f.review("critic")
        f.review("verifier", "blocked", "no evidence available")
        f.file.write_text("changed by neighbor")
        with patch.object(test_checks.workflow.local_checks, "check", side_effect=AssertionError("resurrected")):
            self.assertFalse(f.event("Stop")["continue"])
            self.assertEqual(f.state()["phase"], "blocked")

    def test_home_task_reads_only_named_document(self):
        f = self.fixture
        f.root = Path(os.environ["HOME"]).resolve()
        f.data = f.root / ".codex/plugins/data/checks"
        f.data.mkdir(parents=True)
        (f.root / "report.md").write_text("only this report")
        (f.root / "other.md").write_text("unrelated fixture")
        with patch.object(Path, "iterdir", side_effect=AssertionError("unexpected enumeration")), \
                patch.object(test_checks.workflow.local_checks, "_git", side_effect=AssertionError("Git in HOME")):
            f.event("UserPromptSubmit", prompt="Checks: text report.md")
            child = f.spawn("critic")
            read = dict(tool_name="Bash", tool_input={"command": "cat report.md"},
                        tool_use_id="home-read", **child)
            self.assertEqual(f.event("PreToolUse", **read), {})
            f.event("PostToolUse", tool_response="only this report", **read)
            f.denied(f.shell("cat other.md", **child))
            f.denied(f.shell("ls", **child))
            f.denied(f.shell("ls", turn_id=child["turn_id"]))
            f.denied(f.shell("ls", agent_id="unknown", turn_id="unknown"))
            f.denied(f.shell("cat other.md", turn_id="unassigned"))
            f.denied(f.shell("cat other.md", agent_id=child["agent_id"], turn_id=""))
            f.finish("critic", child)
            f.review("verifier")
            self.assertEqual(f.event("Stop"), {})
            self.assertEqual(f.state()["phase"], "approved")

    def test_nonproject_requires_named_artifact(self):
        f = self.fixture
        f.root = Path(os.environ["HOME"]).resolve()
        self.assertIn("No Git root", str(f.start()))
        f.denied(f.push())
        self.assertEqual(f.select("SELECT count(*) FROM tasks"), [(0,)])

    def test_unknown_child_cannot_send_or_recurse(self):
        f = self.fixture
        f.start()
        f.denied(f.shell("git push origin HEAD", agent_id="unknown", turn_id="foreign"))
        f.denied(f.event("PreToolUse", agent_id="unknown", turn_id="foreign", **self.spawn_call("extra")))

    def test_unbound_review_cannot_write_before_or_after_start(self):
        f = self.fixture
        f.start()
        f.event("PreToolUse", **self.spawn_call("pending"))
        f.denied(f.shell("touch file", agent_id="unknown", turn_id="foreign"))
        f.event("SubagentStart", turn_id="foreign", agent_id="unknown", agent_type="default")
        f.denied(f.shell("touch file", agent_id="unknown", turn_id="foreign"))
        f.denied(f.shell("touch file", turn_id="foreign"))

    def test_delayed_or_failed_observation_is_not_new_evidence(self):
        f = self.fixture
        f.start()
        f.review("critic")
        command = dict(tool_name="Bash", tool_use_id="premature", tool_input={"command":"cat artifact.md"})
        f.event("PreToolUse", **command)
        f.review("verifier", "missing", "no source")
        f.event("PostToolUse", **command, tool_response="old output")
        f.post({"exit_code":1,"stdout":"failed"})
        f.post("Process exited with code 1\nOutput:\nfailed")
        self.assertEqual(f.state()["evidence"], [])
        f.post({"exit_code":0,"stdout":"new data"})
        f.review("verifier")
        self.assertEqual(f.state()["phase"], "approved")

    def test_foreign_edit_does_not_activate_a_discussion(self):
        f = self.fixture
        f.event("UserPromptSubmit", prompt="Explain the change")
        read = dict(tool_name="Bash", tool_input={"command":"git status"}, tool_use_id="read")
        f.event("PreToolUse", **read)
        f.session = "writer"
        f.start()
        f.file.write_text("changed by other session")
        f.post()
        f.session = "parent"
        self.assertEqual(f.event("PostToolUse", **read, tool_response="status"), {})
        self.assertEqual(f.event("Stop"), {})
        self.assertEqual(f.state()["phase"], "work")

    def usage(self, **fields):
        return self.fixture.event(
            "PostModelRequest", request_id="same-request", attempt_number=1,
            status="completed", model="synthetic", duration_ms=18,
            token_usage={"input_tokens": 25, "cached_input_tokens": 5, "output_tokens": 3},
            **fields,
        )

    def spawn_call(self, name, call_id="spawn-race"):
        return dict(tool_name="collaborationspawn_agent", tool_use_id=call_id,
                    tool_input={"task_name": name, "agent_type": "awc_critic", "message": "Inspect artifact."})

    def child_transcript(self, name="same_name", actor="witness"):
        f = self.fixture
        path = f.data.parent / (actor + ".jsonl")
        source = {"subagent": {"thread_spawn": {
            "parent_thread_id": f.session, "depth": 1, "agent_path": "/root/" + name,
            "agent_role": "awc_critic",
        }}}
        path.write_text(json.dumps({"type": "session_meta", "payload": {
            "source": source, "id": actor,
        }}) + "\n")
        return {"agent_id": actor, "agent_type": "awc_critic", "turn_id": actor + "-turn"}, path

    def test_delayed_events_do_not_contribute_to_next_task_in_same_session(self):
        f = self.fixture
        first_turn = f.turn
        f.start()
        abandoned = f.spawn("critic")
        old_transcript = abandoned["agent_transcript_path"]
        self.usage(turn_id=first_turn)
        f.turn = "second-prompt"
        f.start()
        f.review("critic")
        f.review("verifier", "missing", "fixture status")
        current = f.state()
        counts = self.counts()

        # Interleave old main and child events with a duplicate prompt and matching artifact.
        f.event("Interrupt", turn_id=first_turn)
        f.event("UserPromptSubmit", turn_id=first_turn, prompt="Checks: short\nPrivate synthetic request")
        f.event("SubagentStart", transcript_path=old_transcript,
                **{key: value for key, value in abandoned.items() if key != "agent_transcript_path"})
        f.finish("critic", abandoned, "approach", "alien finding")
        f.event("PostToolUse", turn_id=first_turn, tool_name="Bash",
                tool_use_id="old-call", tool_input={"command": "cat artifact.md"},
                tool_response="alien output")
        f.event("Stop", turn_id=first_turn, stop_hook_active=True)
        self.usage(turn_id=first_turn)
        self.usage(**abandoned)
        self.assertEqual(self.counts(), counts)
        self.assertEqual(f.state(), current)

        f.post({"exit_code":0,"stdout":"current fixture status"}, "current-call")
        f.review("verifier")
        self.assertEqual(f.state()["phase"], "approved")
        self.assertEqual(f.event("Stop"), {})

    def test_child_turn_mismatch_does_not_add_usage_or_apply_worker_output(self):
        f = self.fixture
        f.start("long")
        f.review("architect")
        worker = f.spawn("worker")
        displaced = worker | {"turn_id": "unrelated-turn"}
        before = self.counts()
        self.usage(**displaced)
        f.event("PostToolUse", tool_name="apply_patch", tool_input={"command": "patch"},
                tool_use_id="mismatched-post", **displaced)
        f.finish("worker", displaced)
        self.assertEqual(self.counts(), before)
        self.assertEqual(f.state()["workers"], 0)

        self.usage(**worker)
        self.usage(**worker)
        self.assertEqual(self.counts()[1], before[1] + 1)
        f.finish("worker", worker)
        f.approve()

    def test_unrelated_child_cannot_claim_reused_name_in_second_task(self):
        f = self.fixture
        f.start()
        name = "same_name"
        self.assertEqual(f.event("PreToolUse", **self.spawn_call(name)), {})
        old_fields, old_path = self.child_transcript()
        f.event("SubagentStart", transcript_path=str(old_path), **old_fields)
        f.turn = "second-prompt"
        f.start()
        f.denied(f.event("PreToolUse", **self.spawn_call(name, "new-spawn")))
        f.finish("critic", old_fields | {"agent_transcript_path": str(old_path)})
        self.assertIsNone(f.state()["critic"])
        f.approve()

    def test_duplicate_prompt_usage_and_inactive_stop_delivery(self):
        f = self.fixture
        f.start()
        f.start()
        self.usage()
        self.usage()
        self.assertEqual(self.counts()[1:3], (1, 1))
        first = f.event("Stop", stop_hook_active=False)
        self.assertEqual(first["decision"], "block")
        current = f.state()
        self.assertEqual(f.event("Stop", stop_hook_active=False), first)
        self.assertEqual(f.state(), current)
        self.assertFalse(f.event("Stop", stop_hook_active=True)["continue"])
        self.assertEqual(f.state()["phase"], "blocked")

    def test_stop_can_arrive_before_confirming_spawn_post(self):
        f = self.fixture
        f.start()
        name = "same_name"
        call = self.spawn_call(name)
        self.assertEqual(f.event("PreToolUse", **call), {})
        fields, path = self.child_transcript()
        f.event("SubagentStart", transcript_path=str(path), **fields)
        f.finish("critic", fields | {"agent_transcript_path": str(path)})
        self.assertIsNone(f.state()["critic"])

        response = json.dumps({"task_name": "/root/" + name})
        f.event("PostToolUse", tool_response=response, **call)
        self.assertEqual(f.state()["phase"], "verify")
        current = f.state()
        f.event("PostToolUse", tool_response=response, **call)
        f.finish("critic", fields | {"agent_transcript_path": str(path)})
        self.assertEqual(f.state(), current)
        f.review("verifier")
        self.assertEqual(f.state()["phase"], "approved")

    def test_child_start_and_spawn_post_without_dispatch_cannot_approve(self):
        f = self.fixture
        f.start()
        name = "same_name"
        call = self.spawn_call(name)
        fields, path = self.child_transcript()
        f.event("SubagentStart", transcript_path=str(path), **fields)
        f.event("PostToolUse", tool_response=json.dumps({"task_name": "/root/" + name}), **call)
        f.finish("critic", fields | {"agent_transcript_path": str(path)})
        self.assertIsNone(f.state()["critic"])
        f.approve()

    def test_mismatched_spawn_confirmation_cannot_finalize_early_stop(self):
        f = self.fixture
        f.start()
        name = "same_name"
        call = self.spawn_call(name)
        self.assertEqual(f.event("PreToolUse", **call), {})
        fields, path = self.child_transcript()
        f.event("SubagentStart", transcript_path=str(path), **fields)
        f.finish("critic", fields | {"agent_transcript_path": str(path)})
        response = json.dumps({"task_name": "/root/" + name, "agent_id": "different-actor"})
        result = f.event("PostToolUse", tool_response=response, **call)
        self.assertIn("identit", str(result).lower())
        self.assertIsNone(f.state()["critic"])
        f.approve()

    def test_replayed_push_authorization_never_rearms_new_task(self):
        f = self.fixture
        f.start()
        f.approve()
        f.event("Stop")
        authorization_turn = "authorize"
        f.turn = authorization_turn
        f.event("UserPromptSubmit", prompt="Checks: push origin HEAD")

        f.turn = "second-prompt"
        f.start()
        f.event("UserPromptSubmit", turn_id=authorization_turn, prompt="Checks: push origin HEAD")
        f.denied(f.shell("git push origin HEAD", turn_id=authorization_turn))
        f.denied(f.push())
        self.assertFalse(f.state()["push"])
        f.approve()
        f.denied(f.push())
        f.event("Stop")

        f.turn = "fresh-authorization"
        f.event("UserPromptSubmit", prompt="Checks: push origin HEAD")
        self.assertEqual(f.push(), {})
        f.denied(f.push())
