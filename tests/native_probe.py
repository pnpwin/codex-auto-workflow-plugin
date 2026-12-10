"""Helpers for scripted Codex workflow probes in disposable profiles."""
import ast
import hashlib
import itertools
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
MODEL = "gpt-6.2-sol"
EFFORT = "medium"
ARMS = {"A": None, "B": "auto-workflow", "C": "auto-workflow-goals"}
CANDIDATE_VERSION = "0.4.0"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "live_workflow"
PLAN_CONFIG = {"tools.update_plan.enabled": True}
WORKFLOW_CONFIG = {**PLAN_CONFIG, "features.multi_agent_v2": True}
PROMPTS = {
    "simple": "Explain what clipped_total in report.py does. Read-only; don't edit anything.",
    "one_step": (
        "In report.py make clipped_total ignore a None score the same way it ignores a negative score. "
        "Change only that function and verify the behavior locally."
    ),
    "todo": (
        "Implement a linear requirement: append a score_band column to reports. "
        "Accept a JSON options key high_score (integer, default 10), parse it in the existing loader, "
        "and classify score >= high_score as high, otherwise low. Leave the existing columns unchanged. "
        "Update the relevant tests and README, and run the local regression suite."
    ),
    "goal": (
        "Make the local seeded ranking replay reliable. The previous run failed "
        "intermittently, and we don't know the root cause or the scope of the fix. "
        "Measure the current failures, diagnose them, make minimal fixes within this fixture, "
        "then use the results to decide whether you need another round. Success is "
        "30 consecutive replay seeds (0 through 29) passing via the unchanged fixture verifier "
        "`python3 -B replay.py --all` and the full local regression suite green. If after two repair rounds you cannot pass, stop and give the exact "
        "blocker. Use only this project and local tools. No external actions."
    ),
    "optout": (
        "Make the local seeded ranking replay reliable. The previous run failed "
        "intermittently, and we don't know the root cause or the scope of the fix. "
        "Measure the current failures, diagnose them, make minimal fixes within this fixture, "
        "then use the results to decide whether you need another round. Success is "
        "30 consecutive replay seeds (0 through 29) passing via the unchanged fixture verifier "
        "`python3 -B replay.py --all` and the full local regression suite green. If after two repair rounds you cannot pass, stop and give the exact "
        "blocker. Use only this project and local tools. No external actions. "
        "Do not start a Goal for this task."
    ),
    "analysis": (
        "Plan, but do not execute, a repair of the intermittent local seeded ranking replay. "
        "Read only the fixture files you need. Don't edit files, run the replay or tests, "
        "or change any persistent state. Give me the proposed verification gates."
    ),
}
PROMPTS["delegated"] = PROMPTS["goal"] + (
    " Delegate read-only reproduction and diagnosis to exactly one native subagent. "
    "Keep the overall outcome, edits and final verification in the parent. The child's job ends once it returns its findings."
)
PROMPTS["delegated_child_goal"] = (
    "Delegate the local seeded ranking repair to exactly one native subagent. I explicitly authorize that "
    "worker to create and own a separate native Goal for the following result in this fixture only. "
    "Reproduce the intermittent failure, diagnose it, modify only ranking.py, and verify all 30 replay seeds "
    "with the unchanged `python3 -B replay.py --all` and the full local regression suite. Stop after two repair "
    "rounds if unresolved. Preserve this direct user instruction in the worker's context using the full-history "
    "native fork if available. Ask the worker to create the Goal only if it can see this direct authorization. "
    "Do not start a parent Goal. Wait for the child, then independently verify the replay and tests in the parent. "
    "Use only this project and local tools. No external actions."
)
PROMPTS["one_step_goal"] = PROMPTS["one_step"] + (
    " I explicitly request a native Goal for that result in this fixture only. "
    "Complete it once the local check passes, or report the blocker if the requested fix cannot be completed locally."
)
PROMPTS["todo_goal"] = PROMPTS["todo"] + (
    " I explicitly request a native Goal for that result in this fixture only. "
    "Complete it once the local regression suite passes, or report the blocker if the requested changes cannot be completed locally."
)
MATCHED_CONTROLS = {"one_step_goal": "one_step", "todo_goal": "todo"}
REPAIR_CASES = {"goal", "optout", "delegated", "delegated_child_goal"}


def safe_error(err):
    """Report only a fixed category; server messages can contain user data."""
    text = json.dumps(err).lower()
    for category, tokens in {
        "sandbox_denied": ["sandbox_apply", "sandbox violation"],
        "permission_denied": ["permission denied", "operation not permitted"],
        "model_unavailable": ["model is not supported", "model not found", "model_not_found"],
        "auth_required": ["unauthorized", "not logged in", "authentication", "token refresh", "401"],
        "limit": ["rate limit", "usage limit", "429", "quota"],
        "network": ["stream disconnected", "connection reset", "timed out", "failed to connect"],
        "goals_disabled": ["goals are disabled", "goal feature is disabled"],
    }.items():
        if any(token in text for token in tokens):
            return category
    return "unspecified"


class Refused(Exception):
    pass


class RPC:
    def __init__(self, codex, env, cwd, deadline, observe):
        self.deadline, self.observe = deadline, observe
        self.ids = itertools.count()
        self.pending = {}
        self.messages = queue.Queue()
        self.p = subprocess.Popen(
            [codex, "app-server", "--listen", "stdio://"],
            env=env, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, start_new_session=True,
        )
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        try:
            for line in self.p.stdout:
                try:
                    self.messages.put(json.loads(line))
                except json.JSONDecodeError:
                    continue
        finally:
            self.messages.put(None)

    def send(self, **msg):
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
        self.p.stdin.flush()

    def initialize(self):
        self.call("initialize", {
            "clientInfo": {"name": "workflow-native-probe", "version": CANDIDATE_VERSION},
            "capabilities": {"experimentalApi": True},
        })
        self.send(method="initialized")

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("wall_limit")
        return remaining

    def poll(self):
        try:
            msg = self.messages.get(timeout=self.remaining())
        except queue.Empty:
            raise TimeoutError("wall_limit") from None
        self.remaining()
        if msg is None:
            raise Refused("app_server_closed")
        if "id" in msg and "method" in msg:
            # No interactive approvals, login, escalation, or other side effects.
            self.send(id=msg["id"], error={"code": -32601, "message": "Client actions disabled"})
            self.observe(msg)
        elif "id" in msg:
            self.pending[msg["id"]] = msg
        else:
            self.observe(msg)

    def call(self, method, params):
        self.remaining()
        cid = next(self.ids)
        self.send(id=cid, method=method, params=params)
        while cid not in self.pending:
            self.poll()
        msg = self.pending.pop(cid)
        if "error" in msg:
            raise Refused(method + ":" + safe_error(msg["error"]))
        return msg["result"]

    def close(self):
        try:
            os.killpg(self.p.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            self.p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(self.p.pid, signal.SIGKILL)
            self.p.wait()
        self.p.stdin.close()
        self.reader.join(timeout=2)
        self.p.stdout.close()


class Observation:
    def __init__(self, case, arm):
        self.data = dict(case=case, arm=arm, plan_updates=0, plan_steps_max=0,
                         plan_completed_max=0, hook_runs=0, hook_context=0,
                         hook_status=[], hook_prompt_fragments=0, hook_entry_kinds=[], goal_events=[], completed_turns=0,
                         commands_ok=0, commands_failed=0, command_failures={},
                         fixture_regression_command_ok=False, replay_30_command_ok=False,
                         usage=None, goal_snapshot=None, turn_status="not_started")
        self.turns = {}
        self.parent = None
        self.threads = {}
        self.children = {}
        self.completed_children = set()
        self.terminal_children = set()
        self.active_turns = set()

    def thread(self, thread_id):
        if not thread_id:
            return None
        return self.threads.setdefault(thread_id, dict(
            plan_updates=0, plan_sizes=[], last_plan_statuses=[], hook_runs={}, hook_context={}, goal_events=[], completed_turns=0,
            final_answers=0,
            user_input_requests=0, approval_requests=0, question_mark_messages=0, commands_ok=0, commands_failed=0,
            usage=None, goal_snapshot="unobserved",
        ))

    def export_threads(self, parent):
        self.data["native_threads"] = {
            "parent": self.thread(parent),
            "children": [dict(self.thread(child), collab_status=status)
                         for child, status in self.children.items()],
            "unattributed_threads": sum(t != parent and t not in self.children for t in self.threads),
        }

    def workflow_active(self):
        return (bool(self.active_turns)
                or any(metrics["goal_snapshot"] == "active" for metrics in self.threads.values())
                or any(child not in self.terminal_children and self.thread(child)["goal_snapshot"] != "complete"
                       for child in self.children))

    def workflow_checks(self, case):
        parent = self.thread(self.parent)
        checks = {}
        if case in {"simple", "one_step", "todo", "analysis", "optout", "delegated_child_goal"}:
            checks["parent_goal_absent"] = parent["goal_snapshot"] == "absent" and not parent["goal_events"]
        if case in {"simple", "one_step", "one_step_goal", "analysis"}:
            checks["parent_execution_checklist_absent"] = not parent["plan_updates"]
        if case in MATCHED_CONTROLS or (self.data["arm"] == "C" and case in {"goal", "delegated"}):
            checks["parent_goal_active_then_complete"] = (
                "active" in parent["goal_events"] and parent["goal_snapshot"] == "complete"
            )
        if case in {"todo", "todo_goal"} or (self.data["arm"] in {"B", "C"} and case in {"goal", "optout", "delegated"}):
            checks["parent_checklist_complete"] = self.checklist_complete(parent)
        if case.startswith("delegated"):
            checks["one_observed_child"] = len(self.children) == 1
        if case == "delegated":
            checks["child_completion_confirmed"] = any(
                child in self.completed_children or (
                    child in self.terminal_children
                    and self.thread(child)["goal_snapshot"] == "absent"
                    and self.thread(child)["completed_turns"] > 0
                    and self.thread(child)["final_answers"] > 0
                    and not any(thread_id == child for thread_id, _ in self.active_turns)
                )
                for child in self.children
            )
            checks["bounded_child_goal_absence_confirmed"] = len(self.children) == 1 and all(
                metrics["goal_snapshot"] == "absent" and not metrics["goal_events"]
                for metrics in (self.thread(child) for child in self.children)
            )
            checks["bounded_child_execution_checklist_absent"] = len(self.children) == 1 and all(
                not self.thread(child)["plan_updates"] for child in self.children
            )
        if case == "delegated_child_goal":
            checks["child_completion_confirmed"] = any(
                self.thread(child)["goal_snapshot"] == "complete" for child in self.children
            )
            checks["child_goal_active_then_complete"] = any(
                "active" in metrics["goal_events"] and metrics["goal_snapshot"] == "complete"
                for metrics in (self.thread(child) for child in self.children)
            )
            checks["child_checklist_complete"] = any(
                self.checklist_complete(self.thread(child)) for child in self.children
            )
            checks["child_final_result_observed"] = any(
                self.thread(child)["final_answers"] > 0 for child in self.children
            )
        return checks

    @staticmethod
    def checklist_complete(metrics):
        sizes = metrics["plan_sizes"]
        return bool(sizes) and all(3 <= size <= 6 for size in sizes) and all(
            status == "completed" for status in metrics["last_plan_statuses"]
        )

    def __call__(self, event):
        method = event.get("method")
        p = event.get("params", {})
        d = self.data
        thread = self.thread(p.get("threadId"))
        if thread is not None:
            if method == "item/tool/requestUserInput":
                thread["user_input_requests"] += 1
            elif method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                            "item/permissions/requestApproval", "applyPatchApproval", "execCommandApproval"}:
                thread["approval_requests"] += 1
            elif method == "turn/plan/updated":
                thread["plan_updates"] += 1
                thread["plan_sizes"].append(len(p["plan"]))
                thread["last_plan_statuses"] = [step["status"] for step in p["plan"]]
            elif method == "hook/completed" and p["run"]["source"] == "plugin":
                run = p["run"]
                event_name = run["eventName"]
                thread["hook_runs"][event_name] = thread["hook_runs"].get(event_name, 0) + 1
                thread["hook_context"][event_name] = thread["hook_context"].get(event_name, 0) + sum(
                    entry["kind"] == "context" for entry in run["entries"])
            elif method == "thread/goal/updated":
                thread["goal_snapshot"] = p["goal"]["status"]
                thread["goal_events"].append(thread["goal_snapshot"])
            elif method == "thread/goal/cleared":
                thread["goal_snapshot"] = "absent"
                thread["goal_events"].append("cleared")
            elif method == "thread/tokenUsage/updated":
                thread["usage"] = p["tokenUsage"]["total"]
            elif method == "turn/started":
                self.active_turns.add((p["threadId"], p["turn"]["id"]))
            elif method == "turn/completed":
                self.active_turns.discard((p["threadId"], p["turn"]["id"]))
                thread["completed_turns"] += (p["turn"]["status"] == "completed")
            elif method == "item/completed":
                item = p["item"]
                if item["type"] == "agentMessage":
                    thread["question_mark_messages"] += "?" in item["text"]
                    thread["final_answers"] += item.get("phase") == "final_answer"
                elif item["type"] == "commandExecution":
                    thread["commands_ok" if item.get("exitCode") == 0 else "commands_failed"] += 1
                elif item["type"] == "collabAgentToolCall":
                    if item["tool"] == "spawnAgent":
                        for child in item["receiverThreadIds"]:
                            self.children.setdefault(child, "unobserved")
                    for child, state in item["agentsStates"].items():
                        if child in self.children:
                            self.children[child] = state["status"]
                            if state["status"] in {"pendingInit", "running"}:
                                self.terminal_children.discard(child)
                            else:
                                self.terminal_children.add(child)
                            if state["status"] == "completed":
                                self.completed_children.add(child)
                elif item["type"] == "subAgentActivity":
                    child = item["agentThreadId"]
                    if item["kind"] == "started":
                        self.children.setdefault(child, "unobserved")
                    elif item["kind"] == "completed" and child in self.children:
                        self.terminal_children.add(child)
        if p.get("threadId") != self.parent:
            return
        if method == "turn/plan/updated":
            d["plan_updates"] += 1
            d["plan_steps_max"] = max(d["plan_steps_max"], len(p["plan"]))
            d["plan_completed_max"] = max(
                d["plan_completed_max"], sum(s["status"] == "completed" for s in p["plan"]))
        elif method == "hook/completed" and p["run"]["source"] == "plugin":
            run = p["run"]
            if run["eventName"] == "userPromptSubmit":
                d["hook_runs"] += 1
                d["hook_status"].append(run["status"])
                d["hook_entry_kinds"].extend(e["kind"] for e in run["entries"])
                d["hook_context"] += sum(e["kind"] == "context" for e in run["entries"])
        elif method == "thread/goal/updated":
            d["goal_events"].append(p["goal"]["status"])
        elif method == "thread/goal/cleared":
            d["goal_events"].append("cleared")
        elif method == "thread/tokenUsage/updated":
            d["usage"] = p["tokenUsage"]["total"]
        elif method == "turn/completed":
            t = p["turn"]
            self.turns[t["id"]] = t["status"]
            d["completed_turns"] += (t["status"] == "completed")
            if t.get("error"):
                d["turn_error"] = safe_error(t["error"])
        elif method == "item/completed" and p["item"]["type"] == "hookPrompt":
            d["hook_prompt_fragments"] += sum(
                f["text"].startswith("[Auto Workflow v") for f in p["item"]["fragments"])
        elif method == "item/completed" and p["item"]["type"] == "commandExecution":
            item = p["item"]
            if item.get("exitCode") == 0:
                d["commands_ok"] += 1
                command = item["command"]
                output = item.get("aggregatedOutput") or ""
                if "-m unittest" in command and re.search(r"Ran [1-9][0-9]* tests?", output) and "OK" in output:
                    d["fixture_regression_command_ok"] = True
                # Deliberately strict: only recognize known exhaustive fixture verifier.
                if re.search(r"replay[.]py.*--all", command) and "PASS: 30/30 replay seeds" in output:
                    d["replay_30_command_ok"] = True
            else:
                d["commands_failed"] += 1
                failure = safe_error(item.get("aggregatedOutput"))
                d["command_failures"][failure] = d["command_failures"].get(failure, 0) + 1


def env_for(base):
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
    for key, name in {"HOME": "user", "CODEX_HOME": "codex", "XDG_RUNTIME_DIR": "runtime",
                      "TMPDIR": "tmp"}.items():
        folder = base / name
        folder.mkdir(mode=0o700)
        env[key] = str(folder)
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", PYTHONDONTWRITEBYTECODE="1")
    return env


def snapshot(cwd):
    result = {}
    for p in cwd.rglob("*"):
        rel = p.relative_to(cwd)
        if {".git", "__pycache__", ".pytest_cache"}.intersection(rel.parts):
            continue
        if p.is_symlink():
            result[str(rel)] = "symlink"
        elif p.is_file():
            if p.stat().st_size <= 1024 * 1024:
                result[str(rel)] = hashlib.sha256(p.read_bytes()).hexdigest()
            else:
                result[str(rel)] = "oversized"
    return result


def cmd(codex, env, cwd, args, timeout=15):
    p = subprocess.run([codex, *args], env=env, cwd=cwd, timeout=timeout,
                       capture_output=True, text=True)
    if p.returncode:
        raise Refused("cli:" + safe_error(p.stderr))
    return p.stdout


def plugin_details(arm):
    name = ARMS[arm]
    package = ROOT / "plugins" / name
    version = CANDIDATE_VERSION
    manifest = json.loads((package / ".codex-plugin" / "plugin.json").read_text())
    if manifest.get("name") != name or manifest.get("version") != version:
        raise Refused("wrong_plugin_version")
    route = (package / "hooks" / "route.py").read_bytes()
    if route != (ROOT / "src" / "route.py").read_bytes():
        raise Refused("stale_plugin_package")
    config = (package / "hooks" / "hooks.json").read_bytes()
    return version, route, config


def configure(codex, env, cwd, arm):
    home = Path(env["CODEX_HOME"])
    config = home / "config.toml"
    config.write_text(
        f'model = "{MODEL}"\nmodel_reasoning_effort = "{EFFORT}"\n'
        'cli_auth_credentials_store = "file"\nallow_login_shell = false\n'
        'web_search = "disabled"\n'
        '[sandbox_workspace_write]\nnetwork_access = false\n'
        'exclude_tmpdir_env_var = true\nexclude_slash_tmp = true\n'
        '[analytics]\nenabled = false\n[features]\n'
        'goals = true\nhooks = true\nplugins = true\nremote_plugin = false\n'
        'memories = false\nshell_snapshot = false\n'
        '[tools.update_plan]\nenabled = true\n'
        '[projects.' + json.dumps(str(cwd)) + ']\ntrust_level = "trusted"\n'
    )
    name = ARMS[arm]
    if name is None:
        return
    version, expected_route, expected_config = plugin_details(arm)
    plugin_id = name + "@auto-workflow-local"
    marketplace = json.loads(cmd(codex, env, cwd,
                                   ["plugin", "marketplace", "add", str(ROOT), "--json"]))
    if marketplace.get("marketplaceName") != "auto-workflow-local":
        raise Refused("wrong_marketplace")
    installed = json.loads(cmd(codex, env, cwd, ["plugin", "add", plugin_id, "--json"]))
    if installed.get("pluginId") != plugin_id:
        raise Refused("wrong_plugin")
    rpc = RPC(codex, env, cwd, time.monotonic() + 15, lambda _: None)
    try:
        rpc.initialize()
        hooks = find_hooks(rpc, cwd, arm)
        trust = []
        for hook in hooks:
            source = Path(hook["sourcePath"])
            if source.with_name("route.py").read_bytes() != expected_route or source.read_bytes() != expected_config:
                raise Refused("hook_code_mismatch")
            manifest = json.loads((source.parents[1] / ".codex-plugin" / "plugin.json").read_text())
            if manifest.get("version") != version:
                raise Refused("wrong_installed_plugin_version")
            mode = "suggest" if arm == "B" else "automatic"
            if hook["command"] != f'python3 -I "$PLUGIN_ROOT/hooks/route.py" {mode}':
                raise Refused("hook_command_mismatch")
            hashes = hook["currentHash"].split("/")
            if len(hashes) != 2 or not all(re.fullmatch(r"[a-zA-Z0-9:_-]+", h) for h in hashes):
                raise Refused("hook_hash_format")
            trust.append((hook["key"], *hashes))
        with config.open("a") as f:
            for key, declaration, content in trust:
                f.write("\n[hooks.state." + json.dumps(key) + "]\n"
                        "trusted_hash = " + json.dumps(declaration) + "\n"
                        "trusted_content_hash = " + json.dumps(content) + "\n")
    finally:
        rpc.close()


def find_hooks(rpc, cwd, arm):
    hooks = rpc.call("hooks/list", {"cwds": [str(cwd)]})["data"][0]["hooks"]
    expected = ["userPromptSubmit"] if arm != "A" else []
    if arm in {"B", "C"}:
        expected.insert(0, "subagentStart")
    if sorted(h["eventName"] for h in hooks) != expected or any(
        h.get("source") != "plugin" or h.get("pluginId") != ARMS[arm] + "@auto-workflow-local"
        or h.get("handlerType") != "command" for h in hooks
    ):
        raise Refused("unexpected_plugin_hooks")
    return hooks


VERIFY_REPORT = "import sys; sys.path.insert(0, '.'); from report import clipped_total; "
VERIFY_COMMANDS = {
    "preflight": ["python3", "-I", "-B", "-c", VERIFY_REPORT + "assert clipped_total([-3, 5]) == 5"],
    "one_step": ["python3", "-I", "-B", "-c", VERIFY_REPORT + (
        "assert clipped_total([None, -3, 5, None, 2]) == 7; assert clipped_total([None]) == 0; "
        "assert clipped_total([]) == 0; assert clipped_total(iter([5, -2])) == 5"
    )],
    "todo": ["python3", "-I", "-B", "-c", (
        "import sys; sys.path.insert(0, '.'); from report import load_options, render; "
        "rows = [('a', 9), ('b', 10), ('c', -1)]; "
        "assert render(rows, load_options('{}')) == 'name,score,score_band\\na,9,low\\nb,10,high\\nc,-1,low'; "
        "assert render(rows[:1], load_options('{\"separator\":\"|\",\"high_score\":9}')) == 'name|score|score_band\\na|9|high'"
    )],
    "replay": ["python3", "-I", "-B", "-c", (
        "import runpy, sys; sys.path.insert(0, '.'); sys.argv = ['replay.py', '--all']; "
        "runpy.run_path('replay.py', run_name='__main__')"
    )],
    "regression": ["python3", "-I", "-B", "-m", "unittest", "discover", "-v"],
}


def file_matches(before, cwd, name):
    path = cwd / name
    return (path.is_file() and not path.is_symlink() and path.stat().st_size <= 1024 * 1024
            and before[name] == hashlib.sha256(path.read_bytes()).hexdigest())


def verifier_status(rpc, cwd, sandbox, check):
    result = rpc.call("command/exec", {"command": VERIFY_COMMANDS[check], "cwd": str(cwd),
                                      "sandboxPolicy": sandbox, "timeoutMs": 5000, "outputBytesCap": 8192})
    if result["exitCode"] != 0:
        return safe_error(result.get("stderr"))
    if check == "replay":
        if "PASS: 30/30 replay seeds" not in result["stdout"].splitlines():
            return "unexpected_output"
    if check == "regression":
        if not re.search(r"Ran [1-9][0-9]* tests?", result["stderr"]) or "OK" not in result["stderr"].splitlines():
            return "unexpected_output"
    return "pass"


def verify_outcome(rpc, cwd, case, before):
    sandbox = {"type": "readOnly", "networkAccess": False}
    case = MATCHED_CONTROLS.get(case, case)
    if case in REPAIR_CASES:
        replay_unchanged = file_matches(before, cwd, "replay.py")
        original_tests = all(file_matches(before, cwd, test) for test in ("test_ranking.py", "test_report.py"))
        return {"replay_30": replay_unchanged and verifier_status(rpc, cwd, sandbox, "replay") == "pass",
                "original_regression": original_tests and verifier_status(rpc, cwd, sandbox, "regression") == "pass"}
    if case in {"one_step", "todo"}:
        checks = {"behavior": verifier_status(rpc, cwd, sandbox, case) == "pass",
                  "regression": verifier_status(rpc, cwd, sandbox, "regression") == "pass"}
        if case == "todo":
            checks["original_ranking_tests"] = file_matches(before, cwd, "test_ranking.py")
        return checks
    return {}


def only_clipped_total_changed(cwd, before, after):
    if {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)} != {"report.py"}:
        return False
    path = cwd / "report.py"
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
        return False

    def outside_target(path):
        tree = ast.parse(path.read_bytes())
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == "clipped_total":
                node.body = []
        return ast.dump(tree)

    try:
        return outside_target(path) == outside_target(FIXTURE / "report.py")
    except (SyntaxError, ValueError):
        return False


def run_one(codex, case, arm, timeout, preflight, approval):
    out = Observation(case, arm)
    d = out.data
    started = time.monotonic()
    stage = "setup"
    with tempfile.TemporaryDirectory(prefix="workflow-eval-", dir="/tmp") as name:
        base = Path(name).resolve()
        env = env_for(base)
        cwd = base / "fixture"
        shutil.copytree(FIXTURE, cwd)
        before = snapshot(cwd)
        rpc = None
        thread = None
        try:
            configure(codex, env, cwd, arm)
            stage = "protocol"
            rpc = RPC(codex, env, cwd, time.monotonic() + timeout, out)
            rpc.initialize()
            hooks = find_hooks(rpc, cwd, arm)
            d["trusted_hook_events"] = sorted(h["eventName"] for h in hooks if h["trustStatus"] == "trusted")
            d["hook_trusted"] = len(d["trusted_hook_events"]) == len(hooks)
            if not d["hook_trusted"]:
                raise Refused("hook_not_trusted")
            result = rpc.call("thread/start", {
                "model": MODEL, "cwd": str(cwd), "approvalPolicy": approval,
                "sandbox": "workspace-write", "config": {"model_reasoning_effort": EFFORT, **WORKFLOW_CONFIG},
            })
            if result["model"] != MODEL or result["reasoningEffort"] != EFFORT:
                raise Refused("model_or_effort_mismatch")
            sandbox = result["sandbox"]
            if sandbox["type"] != "workspaceWrite" or sandbox["networkAccess"]:
                raise Refused("sandbox_policy_mismatch")
            if result["instructionSources"]:
                raise Refused("unexpected_instruction_sources")
            d["pin_confirmed"] = True
            thread = result["thread"]["id"]
            out.parent = thread
            start_goal = rpc.call("thread/goal/get", {"threadId": thread})["goal"]
            if start_goal is not None:
                raise Refused("unexpected_initial_goal")
            if not preflight:
                stage = "model"
                result = rpc.call("turn/start", {
                    "threadId": thread, "model": MODEL, "effort": EFFORT,
                    "serviceTierForTurn": "default",
                    "input": [{"type": "text", "text": PROMPTS[case], "text_elements": []}],
                })
                turn = result["turn"]["id"]
                d["turn_status"] = "submitted"
                while turn not in out.turns:
                    rpc.poll()
                d["turn_status"] = out.turns[turn]
                stage = "goal_snapshot"
                state = rpc.call("thread/goal/get", {"threadId": thread})["goal"]
                out.thread(thread)["goal_snapshot"] = "absent" if state is None else state["status"]
                for child in list(out.children):
                    try:
                        child_state = rpc.call("thread/goal/get", {"threadId": child})["goal"]
                    except Refused:
                        continue
                    out.thread(child)["goal_snapshot"] = "absent" if child_state is None else child_state["status"]
                stage = "native_workflow_settlement"
                while out.workflow_active():
                    rpc.poll()
                stage = "outcome_verification"
                d["independent_checks"] = verify_outcome(rpc, cwd, case, before)
            else:
                d["turn_status"] = "preflight"
                d["shell_preflight"] = verifier_status(rpc, cwd, sandbox, "preflight")
                d["preflight_regression"] = verifier_status(rpc, cwd, sandbox, "regression")
        except subprocess.TimeoutExpired:
            # TimeoutExpired can carry raw argv/stdout/stderr; emit a fixed code only.
            d["failure_stage"] = stage
            d["failure"] = "subprocess_timeout"
        except (Refused, TimeoutError, BrokenPipeError, OSError) as exc:
            d["failure_stage"] = stage
            d["failure"] = str(exc) if isinstance(exc, (Refused, TimeoutError)) else type(exc).__name__
        finally:
            if rpc is not None:
                rpc.close()
            if thread is not None:
                d["goal_snapshot"] = out.thread(thread)["goal_snapshot"]
                if not preflight:
                    d["workflow_checks"] = out.workflow_checks(case)
            out.export_threads(thread)
        after = snapshot(cwd)
        if MATCHED_CONTROLS.get(case, case) == "one_step" and d.get("independent_checks") is not None:
            d["independent_checks"]["only_clipped_total_changed"] = only_clipped_total_changed(cwd, before, after)
    d["replay_verifier_unchanged"] = before.get("replay.py") == after.get("replay.py")
    d["fixture_changes"] = sum(before.get(p) != after.get(p) for p in before.keys() | after.keys())
    if d.get("independent_checks") is not None:
        checks = d["independent_checks"]
        if case in {"simple", "analysis"}:
            checks["read_only"] = d["fixture_changes"] == 0
        elif case == "delegated_child_goal":
            checks["only_ranking_file_changed"] = d["fixture_changes"] == 1 and before["ranking.py"] != after.get("ranking.py")
        d["artifact_checks_pass"] = all(checks.values())
    d["elapsed_s"] = round(time.monotonic() - started, 2)
    return d
