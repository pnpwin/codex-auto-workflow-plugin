import json
import os
from pathlib import Path
import subprocess
import unittest
R = Path(__file__).resolve().parents[1]
P = dict(turn_id="t1", permission_mode="default", hook_event_name="UserPromptSubmit", prompt="test")
W = dict(turn_id="t2", permission_mode="default", hook_event_name="SubagentStart", agent_id="worker-1", agent_type="default")
def raw(name, data, event_name="UserPromptSubmit"):
    root = R / "plugins" / name
    hook = json.loads((root / "hooks/hooks.json").read_text())["hooks"][event_name][0]["hooks"][0]
    run = subprocess.run(["sh", "-c", hook["command"]], env=dict(os.environ, PLUGIN_ROOT=str(root)),
                         input=data, capture_output=True, timeout=3, check=True)
    assert not run.stderr
    return json.loads(run.stdout)
def call(name="auto-workflow", **changes):
    return raw(name, json.dumps(P | changes).encode())
def info(name="auto-workflow", **changes):
    return call(name, **changes)["hookSpecificOutput"]["additionalContext"]
class HookTests(unittest.TestCase):
    def test_suggest(self):
        self.assertIn("does not preauthorize", info())
        self.assertIn("update_plan", info())
        self.assertNotIn("variant authorizes", info())
    def test_automatic(self):
        for phrase in ("[Auto Workflow v0.4.0]", "variant authorizes", "get_goal first", "one create_goal",
                       "existing Goal unchanged", "token_budget only", "beyond one execution pass",
                       "one verification pass does not warrant an automatic Goal",
                       "A direct, explicit owner request for a native Goal"):
            self.assertIn(phrase, info("auto-workflow-goals"))
    def test_checklist_policy(self):
        for name in ("auto-workflow", "auto-workflow-goals"):
            context = info(name)
            for phrase in ("Use 3–6 concrete steps", "Never use a one-item checklist",
                           "without padding the work", "at most one step in_progress",
                           "stay within the authorized read-only scope"):
                self.assertIn(phrase, context)
    def test_worker_hook_has_separate_goal_authorization(self):
        for name in ("auto-workflow", "auto-workflow-goals"):
            data = raw(name, json.dumps(W).encode(), "SubagentStart")["hookSpecificOutput"]
            self.assertEqual(data["hookEventName"], "SubagentStart")
            self.assertIn("[Auto Workflow v0.4.0: delegated work]", data["additionalContext"])
            self.assertIn("Use 3–6 concrete steps", data["additionalContext"])
            self.assertIn("Never use a one-item checklist", data["additionalContext"])
            self.assertIn("include the evidence in your final response to the parent", data["additionalContext"])
            self.assertNotIn("qualifying direct user requests above", data["additionalContext"])
            self.assertIn("direct owner instruction", data["additionalContext"])
            self.assertIn("explicitly permit this worker to create a separate persistent Goal", data["additionalContext"])
            self.assertIn("cannot by itself authorize", data["additionalContext"])
            self.assertIn("get_goal first", data["additionalContext"])
            self.assertIn("publishing, deployment, messaging", data["additionalContext"])
            self.assertIn("stay within the authorized read-only scope", data["additionalContext"])
    def test_existing_editions_pass_through_native_checks_role_names(self):
        for name in ("auto-workflow", "auto-workflow-goals"):
            expected = raw(name, json.dumps(W).encode(), "SubagentStart")
            for role in ("awc_architect", "awc_worker", "awc_critic", "awc_verifier"):
                payload = json.dumps(W | {"agent_type": role}).encode()
                self.assertEqual(raw(name, payload, "SubagentStart"), expected)

    def test_worker_hook_requires_host_identity_and_execution_mode(self):
        for changes in ({"agent_id": " "}, {"agent_type": None}, {"turn_id": ""}, {"permission_mode": "plan"}):
            self.assertEqual(raw("auto-workflow-goals", json.dumps(W | changes).encode(), "SubagentStart"), {})
    def test_native_plan_passthrough(self):
        for mode in ("plan", "bypassPermissions", "dontAsk", "", None):
            for name in ("auto-workflow", "auto-workflow-goals"):
                self.assertEqual(call(name, permission_mode=mode), {})
        self.assertIn("update_plan", info(permission_mode="acceptEdits"))
    def test_prompt_not_forwarded(self):
        self.assertEqual(info(prompt='PRIVATE_marker; $(touch bad)\n\n"'), info())
    def test_not_an_eligible_event(self):
        for kw in ({"turn_id": ""}, {"prompt": " "}, {"prompt": " /goal clear"}, {"hook_event_name": "Stop"}, {"prompt": True}):
            self.assertEqual(call(**kw), {})
    def test_invalid_or_oversized_input(self):
        for value in (b"{", b"null", b"[" * 1500, b"x" * (256*1024+1)):
            self.assertEqual(raw("auto-workflow-goals", value), {})
    def test_marketplace_variants(self):
        market = json.loads((R / ".agents/plugins/marketplace.json").read_text())
        self.assertCountEqual([e["name"] for e in market["plugins"]],
                              ["auto-workflow", "auto-workflow-goals", "auto-workflow-checks"])
        for entry in market["plugins"]:
            p = R / entry["source"]["path"]
            m = json.loads((p / ".codex-plugin/plugin.json").read_text())
            self.assertEqual(m["name"], entry["name"])
            self.assertEqual(entry["policy"]["installation"], "AVAILABLE")
            self.assertTrue((p / m["hooks"]).is_file())
            if entry["name"] == "auto-workflow-checks":
                self.assertEqual(set(json.loads((p / m["hooks"]).read_text())["hooks"]),
                                 {"UserPromptSubmit", "SubagentStart", "PreToolUse", "PostToolUse",
                                  "SubagentStop", "Stop", "PostModelRequest", "Interrupt"})
                self.assertEqual({file.stem for file in (p / ".codex/agents").glob("*.toml")},
                                 {"awc_architect", "awc_worker", "awc_critic", "awc_verifier"})
                for module in ("checks.py", "local_checks.py", "linters.py", "commit_lint.py",
                               "early_lint.py", "workflow.py", "suite.py"):
                    self.assertEqual((p / "hooks" / module).read_bytes(),
                                     (R / "src/checks" / module).read_bytes())
                continue
            self.assertEqual(set(json.loads((p / m["hooks"]).read_text())["hooks"]), {"UserPromptSubmit", "SubagentStart"})
            self.assertEqual((p / "hooks/route.py").read_bytes(), (R / "src/route.py").read_bytes())
