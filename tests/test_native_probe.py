"""Regression tests for native probe deadlines and sanitized results."""
import queue
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import native_probe as live


class LimitsTests(unittest.TestCase):
    def make_rpc(self):
        rpc = live.RPC.__new__(live.RPC)
        rpc.deadline = 100.0
        rpc.messages = queue.Queue()
        rpc.observe = Mock()
        rpc.send = Mock()
        return rpc

    def test_expired_backlog_is_not_consumed(self):
        rpc = self.make_rpc()
        rpc.messages.put({"method": "test/event"})
        with patch.object(live.time, "monotonic", return_value=100.1):
            with self.assertRaisesRegex(TimeoutError, "^wall_limit$"):
                rpc.poll()
        self.assertEqual(rpc.messages.qsize(), 1)
        rpc.observe.assert_not_called()

    def test_message_returning_after_deadline_is_not_processed(self):
        rpc = self.make_rpc()
        rpc.messages.put({"id": 123, "method": "test/approval"})
        with patch.object(live.time, "monotonic", side_effect=[99.9, 100.0]):
            with self.assertRaisesRegex(TimeoutError, "^wall_limit$"):
                rpc.poll()
        rpc.send.assert_not_called()
        rpc.observe.assert_not_called()

    def test_setup_timeout_yields_sanitized_row(self):
        exc = subprocess.TimeoutExpired(["private-argv"], 15, output="private-stdout", stderr="private-stderr")
        with patch.object(live, "configure", side_effect=exc):
            row = live.run_one("codex", "simple", "A", 15, True, "on-request")
        self.assertEqual(row["failure_stage"], "setup")
        self.assertEqual(row["failure"], "subprocess_timeout")
        self.assertEqual(row["fixture_changes"], 0)
        self.assertNotIn("private-", repr(row))

    def test_denied_input_request_is_counted_on_the_worker_only(self):
        out = live.Observation("delegated", "C")
        rpc = self.make_rpc()
        rpc.observe = out
        out({"method": "item/completed", "params": {"threadId": "parent-id", "item": {
            "type": "subAgentActivity", "kind": "started", "agentThreadId": "child-id",
        }}})
        rpc.messages.put({"id": 123, "method": "item/tool/requestUserInput",
                          "params": {"threadId": "child-id", "questions": ["private-question"]}})
        with patch.object(live.time, "monotonic", return_value=99.0):
            rpc.poll()
        rpc.send.assert_called_once_with(id=123, error={"code": -32601, "message": "Client actions disabled"})
        out.export_threads("parent-id")
        self.assertEqual(out.data["native_threads"]["parent"]["user_input_requests"], 0)
        self.assertEqual(out.data["native_threads"]["children"][0]["user_input_requests"], 1)
        self.assertNotIn("private-question", repr(out.data))

    def test_plugin_hook_trust_requires_exact_event_set(self):
        rpc = Mock()
        entry = dict(eventName="userPromptSubmit", source="plugin", handlerType="command",
                     pluginId="auto-workflow-goals@auto-workflow-local")
        entries = [entry]
        rpc.call.return_value = {"data": [{"hooks": entries}]}
        with self.assertRaisesRegex(live.Refused, "unexpected_plugin_hooks"):
            live.find_hooks(rpc, Path("/fixture"), "C")
        entries.append(dict(entry, eventName="subagentStart"))
        self.assertEqual(live.find_hooks(rpc, Path("/fixture"), "C"), entries)
        with self.assertRaisesRegex(live.Refused, "unexpected_plugin_hooks"):
            live.find_hooks(rpc, Path("/fixture"), "A")

    def test_child_turn_completion_does_not_confirm_child_goal_completion(self):
        out = live.Observation("delegated_child_goal", "C")
        out.parent = "parent-id"
        out.thread(out.parent)["goal_snapshot"] = "absent"
        out.children["child-id"] = "running"
        out({"method": "thread/goal/updated", "params": {"threadId": "child-id", "goal": {"status": "active"}}})
        out({"method": "turn/completed", "params": {"threadId": "child-id", "turn": {
            "id": "child-turn", "status": "completed",
        }}})
        self.assertTrue(out.workflow_active())
        self.assertFalse(out.workflow_checks("delegated_child_goal")["child_completion_confirmed"])
        self.assertEqual(out.data["completed_turns"], 0)
        out({"method": "thread/goal/updated", "params": {"threadId": "child-id", "goal": {"status": "complete"}}})
        self.assertFalse(out.workflow_active())
        self.assertFalse(out.workflow_checks("delegated_child_goal")["child_checklist_complete"])
        self.assertFalse(out.workflow_checks("delegated_child_goal")["child_final_result_observed"])
        out({"method": "turn/plan/updated", "params": {"threadId": "child-id", "plan": [
            {"status": "completed"} for _ in range(3)
        ]}})
        out({"method": "item/completed", "params": {"threadId": "child-id", "item": {
            "type": "agentMessage", "phase": "final_answer", "text": "Synthetic result",
        }}})
        self.assertTrue(all(out.workflow_checks("delegated_child_goal").values()))

    def test_native_bounded_worker_needs_final_result_and_completion(self):
        out = live.Observation("delegated", "A")
        out.parent = "parent-id"
        out({"method": "item/completed", "params": {"threadId": "parent-id", "item": {
            "type": "subAgentActivity", "kind": "started", "agentThreadId": "child-id",
        }}})
        out.thread("child-id")["goal_snapshot"] = "absent"
        out({"method": "item/completed", "params": {"threadId": "child-id", "item": {
            "type": "agentMessage", "phase": "final_answer", "text": "Synthetic result",
        }}})
        out({"method": "turn/completed", "params": {"threadId": "child-id", "turn": {
            "id": "child-turn", "status": "completed",
        }}})
        self.assertFalse(out.workflow_checks("delegated")["child_completion_confirmed"])
        out({"method": "item/completed", "params": {"threadId": "parent-id", "item": {
            "type": "subAgentActivity", "kind": "completed", "agentThreadId": "child-id",
        }}})
        self.assertTrue(all(out.workflow_checks("delegated").values()))
        out({"method": "turn/plan/updated", "params": {"threadId": "child-id", "plan": [
            {"status": "completed"} for _ in range(3)
        ]}})
        self.assertFalse(out.workflow_checks("delegated")["bounded_child_execution_checklist_absent"])

    def test_linear_control_uses_same_completed_checklist_policy_and_verifiers(self):
        for case in ("todo", "todo_goal"):
            out = live.Observation(case, "C")
            out.parent = "parent-id"
            out.thread(out.parent)["goal_snapshot"] = "absent"
            if case == "todo_goal":
                for status in ("active", "complete"):
                    out({"method": "thread/goal/updated", "params": {
                        "threadId": out.parent, "goal": {"status": status},
                    }})
            self.assertFalse(out.workflow_checks(case)["parent_checklist_complete"])
            out({"method": "turn/plan/updated", "params": {"threadId": out.parent, "plan": [
                {"status": "completed"} for _ in range(3)
            ]}})
            self.assertTrue(all(out.workflow_checks(case).values()))
            out({"method": "turn/plan/updated", "params": {"threadId": out.parent, "plan": [
                {"status": "completed"},
            ]}})
            self.assertFalse(out.workflow_checks(case)["parent_checklist_complete"])
        with (patch.object(live, "verifier_status", return_value="pass") as verifier,
              patch.object(live, "file_matches", return_value=True) as matches):
            kwargs = {"rpc": Mock(), "cwd": Path("/fixture"), "before": {}}
            self.assertEqual(live.verify_outcome(case="todo", **kwargs), live.verify_outcome(case="todo_goal", **kwargs))
            self.assertEqual(verifier.call_args_list[:2], verifier.call_args_list[2:])
            self.assertTrue(all(call.args[2] == {"type": "readOnly", "networkAccess": False}
                                for call in verifier.call_args_list))
            self.assertEqual(matches.call_args_list[:1], matches.call_args_list[1:])
