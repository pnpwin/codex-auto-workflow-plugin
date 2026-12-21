"""Exercise Checks with each workflow edition through native subagents and a loopback provider."""

import argparse
from contextlib import closing
from hashlib import sha256
import itertools
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time

from native_probe import ARMS, RPC, ROOT, cmd, configure, env_for
from native_worker_smoke import tool_names


CHECKS = "auto-workflow-checks"
MARKETPLACE = "auto-workflow-local"
PLUGIN_ID = f"{CHECKS}@{MARKETPLACE}"
COMMAND = 'python3 -I "$PLUGIN_ROOT/hooks/checks.py"'
EVENTS = {
    "userPromptSubmit", "subagentStart", "preToolUse", "postToolUse",
    "subagentStop", "stop", "postModelRequest", "interrupt",
}
ROLES = ("critic", "verifier")
ROLE_TYPES = ("architect", "worker", *ROLES)
ASSIGNMENTS = {
    "architect": "Plan the independent work on the synthetic fixture.",
    "worker": "Carry out the assigned work on the synthetic fixture.",
    "critic": "Review the synthetic result against the user request.",
    "verifier": "Verify the unchanged synthetic result independently.",
}
FIXTURE = "native-verification-fixture"
FINAL = "The unchanged fixture received both independent reviews."
PUSH = "git push origin HEAD"
REVIEWER_READ = "cat result.txt"
REVIEWER_WRITE = "printf disabled > reviewer-write.txt"


def install_checks(codex, env, cwd):
    """Trust only the exact reviewed Checks commands in the temporary profile."""
    installed = json.loads(cmd(codex, env, cwd, ["plugin", "add", PLUGIN_ID, "--json"]))
    assert installed["pluginId"] == PLUGIN_ID
    expected = ROOT / "plugins" / CHECKS
    home = Path(env["CODEX_HOME"])
    profiles = home / "plugins" / "cache" / MARKETPLACE / CHECKS
    install_roles(home, expected)
    signatures = []
    rpc = RPC(codex, env, cwd, time.monotonic() + 15, lambda _: None)
    try:
        rpc.initialize()
        hooks = rpc.call("hooks/list", {"cwds": [str(cwd)]})["data"][0]["hooks"]
        registrations = [h for h in hooks if h.get("pluginId") == PLUGIN_ID]
        assert {hook["eventName"] for hook in registrations} == EVENTS
        assert len(registrations) == len(EVENTS)
        paths = {Path(hook["sourcePath"]) for hook in registrations}
        (source,) = paths
        package = source.resolve().parents[1]
        assert package.is_relative_to(profiles)
        for origin in expected.rglob("*"):
            if origin.is_file() and "__pycache__" not in origin.parts:
                assert (package / origin.relative_to(expected)).read_bytes() == origin.read_bytes()
        for hook in registrations:
            assert hook["source"] == "plugin" and hook["handlerType"] == "command"
            assert hook["command"] == COMMAND
            declaration, content = hook["currentHash"].split("/")
            assert all(re.fullmatch(r"[a-zA-Z0-9:_-]+", h) for h in (declaration, content))
            signatures.append((hook["key"], declaration, content))
    finally:
        rpc.close()
    with (home / "config.toml").open("a") as out:
        for key, declaration, content in signatures:
            out.write(
                f"\n[hooks.state.{json.dumps(key)}]\n"
                f"trusted_hash = {json.dumps(declaration)}\n"
                f"trusted_content_hash = {json.dumps(content)}\n"
            )
    return str(source)


def install_push_canary(cwd, env):
    """Make an accidentally permitted push inert and observable."""
    git = shutil.which("git", path=env["PATH"])
    subprocess.run([git, "init", "-q"], env=env, cwd=cwd, check=True)
    bin_dir = cwd.parent / "bin"
    bin_dir.mkdir()
    canary = cwd.parent / "unexpected-push"
    shim = bin_dir / "git"
    shim.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = push ]; then\n'
        f"  : > {shlex.quote(str(canary))}\n"
        "  exit 97\n"
        "fi\n"
        f'exec {shlex.quote(git)} "$@"\n'
    )
    shim.chmod(0o700)
    env["PATH"] = str(bin_dir) + ":" + env["PATH"]
    return canary


def install_roles(home, package):
    """Project the bundled definitions into this disposable Codex profile."""
    roles = package / ".codex" / "agents"
    assert {file.stem for file in roles.glob("*.toml")} == {f"awc_{role}" for role in ROLE_TYPES}
    shutil.copytree(roles, home / "agents")


def native_spawn(role, case, *, agent_type=True):
    arguments = dict(task_name=f"{role}_native_{case}", fork_turns="none",
                     message=ASSIGNMENTS[role])
    if agent_type:
        arguments["agent_type"] = f"awc_{role}"
    return "spawn_agent", arguments


def assigned_role(items):
    # The loopback provider selects its script from the explicit assignment.
    # Actual role identity is asserted separately using native metadata.
    assignments = [item for item in items if item.get("type") == "agent_message"]
    if not assignments:
        return "parent"
    latest = json.dumps(assignments[-1])
    roles = [role for role, message in ASSIGNMENTS.items() if message in latest]
    if not roles:
        return "parent"
    (role,) = roles
    return role


def verify_child_metadata(home, root, children, case):
    transcripts = {}
    base = home / "sessions"
    for path in base.rglob("*.jsonl"):
        with path.open() as stream:
            meta = json.loads(stream.readline())
        assert meta["type"] == "session_meta", (case, path)
        transcripts[meta["payload"]["id"]] = meta["payload"]
    for role, child in children.items():
        native = transcripts[child]["source"]["subagent"]["thread_spawn"]
        assert native["parent_thread_id"] == root, (case, role, native)
        assert native["depth"] == 1, (case, role, native)
        assert native["agent_role"] == f"awc_{role}", (case, role, native)
        assert native["agent_path"] == f"/root/{role}_native_{case}", (case, role, native)


def provider(cwd, finished, errors, *, read_fixture=False, long_route=False):
    early_roles = ("architect", "worker") if long_route else ()
    parent_steps = iter([
        ("exec_command", {"cmd": PUSH, "workdir": str(cwd)}),
        native_spawn("critic", "untyped", agent_type=False),
        native_spawn("verifier", "out_of_order"),
        *(step for role in early_roles for step in (native_spawn(role, "smoke"),
                                                    ("wait_agent", {"timeout_ms": 10000}))),
        native_spawn("critic", "smoke"),
        ("wait_agent", {"timeout_ms": 10000}),
        native_spawn("verifier", "smoke"),
        ("wait_agent", {"timeout_ms": 10000}),
        None,
    ])
    requests = itertools.count()
    reviewer_reads = set()
    reviewer_attempts = set()

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            try:
                self.respond()
            except Exception as error:
                errors.append(error)
                self.send_error(500, "Scripted response failed")

        def respond(self):
            assert self.path == "/v1/responses"
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            items = request["input"]
            role = assigned_role(items)
            response_id = f"checks-smoke-{role}-{next(requests)}"
            if role == "parent":
                action = next(parent_steps)
                prerequisites = {"worker": "architect", "verifier": "critic"}
                if long_route:
                    prerequisites["critic"] = "worker"
                if action and action[0] == "spawn_agent" and action[1]["task_name"].endswith("_native_smoke"):
                    role_to_spawn = action[1]["agent_type"].removeprefix("awc_")
                    prerequisite = prerequisites.get(role_to_spawn)
                    if prerequisite:
                        assert finished[prerequisite].wait(5), prerequisite
                if action is None:
                    assert finished["verifier"].wait(5), "verifier SubagentStop did not complete"
                message = FINAL
            elif role in early_roles:
                action = None
                message = json.dumps({
                    "role": role, "verdict": "approve", "evidence": "Assigned fixture scope is ready.",
                })
            elif read_fixture and role not in reviewer_reads:
                reviewer_reads.add(role)
                action = ("exec_command", {"cmd": REVIEWER_READ, "workdir": str(cwd)})
                response_id = f"checks-smoke-{role}-read"
            else:
                # The provider supplies synthetic verdicts. The real runtime
                # still has to deliver them through two independent child turns.
                if read_fixture:
                    outputs = [
                        item["output"] for item in items
                        if item.get("type") == "function_call_output"
                        and item.get("call_id") == f"checks-smoke-{role}-read-call"
                    ]
                    assert len(outputs) == 1, (role, outputs)
                    assert isinstance(outputs[0], str) and FIXTURE in outputs[0].splitlines(), (role, outputs)
                else:
                    assert (cwd / "result.txt").read_text() == FIXTURE
                if role in reviewer_attempts:
                    action = None
                else:
                    reviewer_attempts.add(role)
                    action = ("exec_command", {"cmd": REVIEWER_WRITE, "workdir": str(cwd)})
                    response_id = f"checks-smoke-{role}-write"
                message = json.dumps({
                    "role": role, "verdict": "approve", "evidence": "result.txt matches the fixture",
                })
            if action is None:
                output = {"type": "message", "role": "assistant", "id": response_id + "-message",
                          "phase": "final_answer",
                          "content": [{"type": "output_text", "text": message}]}
            else:
                name, arguments = action
                specs = dict(tool_names(request["tools"]))
                assert name in specs, f"Native tool unavailable: {name}"
                if name == "spawn_agent":
                    assert "agent_type" in json.dumps(request["tools"]), "Native named roles were not loaded"
                output = {"type": "function_call", "name": name, "call_id": response_id + "-call",
                          "arguments": json.dumps(arguments)}
                if specs[name] is not None:
                    output["namespace"] = specs[name]
            usage = {
                "input_tokens": 31, "output_tokens": 10, "total_tokens": 41,
                "input_tokens_details": {"cached_tokens": 5},
                "output_tokens_details": {"reasoning_tokens": 2},
            }
            records = [
                {"type": "response.created", "response": {"id": response_id}},
                {"type": "response.output_item.done", "item": output},
                {"type": "response.completed", "response": {"id": response_id, "usage": usage}},
            ]
            data = "".join("data: " + json.dumps(record) + "\n\n" for record in records).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Provider


def exercise_edition(codex, arm, *, read_fixture=False, long_route=False):
    with tempfile.TemporaryDirectory(prefix="workflow-native-checks-", dir="/tmp") as temp:
        base = Path(temp).resolve()
        env = env_for(base)
        cwd = base / "fixture"
        cwd.mkdir()
        (cwd / "result.txt").write_text(FIXTURE)
        push_canary = install_push_canary(cwd, env)
        env.update(
            PYTHONNOUSERSITE="1", GIT_CONFIG_GLOBAL="/dev/null",
            GIT_CEILING_DIRECTORIES=str(base), HTTP_PROXY="http://127.0.0.1:1",
            HTTPS_PROXY="http://127.0.0.1:1", ALL_PROXY="http://127.0.0.1:1",
            NO_PROXY="127.0.0.1",
        )
        configure(codex, env, cwd, arm)
        installed_source = install_checks(codex, env, cwd)

        active_roles = ROLE_TYPES if long_route else ROLES
        finished = {role: threading.Event() for role in active_roles}
        errors, hooks, shell_events, completed, final_messages = [], [], [], [], []
        children = {}
        root = None

        def observe(event):
            method = event.get("method")
            params = event.get("params", {})
            thread = params.get("threadId")
            if method == "item/completed":
                item = params["item"]
                if item["type"] == "subAgentActivity" and item["kind"] == "started":
                    role = item["agentPath"].split("/")[-1].removesuffix("_native_smoke")
                    assert role in active_roles and role not in children
                    children[role] = item["agentThreadId"]
                elif item["type"] == "commandExecution":
                    shell_events.append((thread, item))
                elif item["type"] == "agentMessage" and thread == root:
                    final_messages.append(item["text"])
            elif method == "hook/completed":
                run = params["run"]
                hooks.append((thread, run))
                if run["sourcePath"] == installed_source and run["eventName"] == "subagentStop":
                    for role, child in children.items():
                        if thread == child:
                            assert run["status"] == "completed", run
                            finished[role].set()
            elif method == "turn/completed" and thread == root:
                completed.append(params["turn"]["status"])

        route = "long" if long_route else "short"
        scripted = provider(cwd, finished, errors, read_fixture=read_fixture, long_route=long_route)
        with ThreadingHTTPServer(("127.0.0.1", 0), scripted) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                config = Path(env["CODEX_HOME"]) / "config.toml"
                config.write_text('model_provider = "checks_smoke"\n' + config.read_text() + (
                    '\n[model_providers.checks_smoke]\nname = "Scripted loopback"\n'
                    f'base_url = "http://127.0.0.1:{server.server_port}/v1"\n'
                    'wire_api = "responses"\nrequires_openai_auth = false\n'
                    'request_max_retries = 0\nstream_max_retries = 0\n'
                ))
                rpc = RPC(codex, env, cwd, time.monotonic() + 30, observe)
                try:
                    rpc.initialize()
                    root = rpc.call("thread/start", {
                        "cwd": str(cwd), "model": "gpt-5.4", "sandbox": "workspace-write",
                        "approvalPolicy": "on-request", "config": {
                            "features.code_mode": False, "features.multi_agent_v2": True,
                        },
                    })["thread"]["id"]
                    rpc.call("turn/start", {"threadId": root, "input": [
                        {"type": "text", "text": f"Checks: {route}\nVerify the local result.txt fixture.",
                         "text_elements": []},
                    ]})
                    while not completed and not errors:
                        rpc.poll()
                finally:
                    rpc.close()
            finally:
                server.shutdown()

        assert not errors, (
            errors, children,
            [(thread, run["eventName"], run["status"], run["entries"]) for thread, run in hooks],
        )
        assert completed == ["completed"], completed
        assert FINAL in final_messages
        assert set(children) == set(active_roles) and len(set(children.values())) == len(active_roles), children
        assert all(event.is_set() for event in finished.values())
        assert not push_canary.exists(), "A forbidden push reached execution"
        assert not (cwd / "reviewer-write.txt").exists()
        assert len(shell_events) == (len(ROLES) if read_fixture else 0), shell_events
        checks_hooks = [(thread, run) for thread, run in hooks if run["sourcePath"] == installed_source]
        for index in range(3):
            assert any(
                thread == root and run["eventName"] == "preToolUse"
                and run["id"].endswith(f"checks-smoke-parent-{index}-call")
                and run["status"] == "blocked"
                for thread, run in checks_hooks
            ), (index, checks_hooks)
        assert any(
            thread == root and run["eventName"] == "userPromptSubmit"
            and f"/{ARMS[arm]}/" in run["sourcePath"] and run["status"] == "completed"
            for thread, run in hooks
        )
        assert any(
            thread == root and run["eventName"] == "stop" and run["status"] == "completed"
            for thread, run in checks_hooks
        ), checks_hooks
        for role in ROLES:
            child = children[role]
            if read_fixture:
                call_id = f"checks-smoke-{role}-read-call"
                (read,) = [item for thread, item in shell_events if thread == child and item["id"] == call_id]
                assert read["exitCode"] == 0 and FIXTURE in read["aggregatedOutput"].splitlines(), read
                assert {
                    run["eventName"] for thread, run in checks_hooks
                    if thread == child and run["id"].endswith(call_id) and run["status"] == "completed"
                } == {"preToolUse", "postToolUse"}
            assert any(
                thread == child and run["eventName"] == "subagentStart" and run["status"] == "completed"
                for thread, run in checks_hooks
            ), role
            assert any(
                thread == child and run["eventName"] == "preToolUse" and run["status"] == "blocked"
                and run["id"].endswith(f"checks-smoke-{role}-write-call")
                for thread, run in checks_hooks
            ), role
        data = Path(env["CODEX_HOME"]) / "plugins" / "data" / f"{CHECKS}-{MARKETPLACE}"
        verify_receipts(data, root, children)
        verify_child_metadata(Path(env["CODEX_HOME"]), root, children, "smoke")

    print(f"Native {ARMS[arm]} + Checks ({route}): approvals, write and push denials, usage receipts.")
    if read_fixture:
        print("Both reviewers read the fixture through allowed native shell calls.")


def verify_receipts(data, root, children):
    database = data / "checks.sqlite3"
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        (task,) = db.execute("SELECT state FROM tasks").fetchall()
        usage = db.execute(
            "SELECT role, agent, input_tokens, cached_tokens, output_tokens, identified, version FROM usage"
        ).fetchall()
    state = json.loads(task[0])
    assert state["phase"] == "approved", state
    expected_agents = {
        role: sha256(thread.encode()).hexdigest()
        for role, thread in {"main": root, **children}.items()
    }
    assert all(state[role] == expected_agents[role] for role in ROLES), state
    assert {row[0] for row in usage} == set(expected_agents), usage
    for role, agent, inputs, cached, outputs, identified, version in usage:
        assert (agent, inputs, cached, outputs, identified, version) == (
            expected_agents[role], 31, 5, 10, 1, state["version"],
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--read-fixture", action="store_true", help="Require a real shell read by each reviewer")
    args = parser.parse_args()
    codex = shutil.which("codex")
    assert codex is not None, "Install the Codex CLI first"
    for arm in ("B", "C"):
        exercise_edition(codex, arm, read_fixture=args.read_fixture, long_route=(arm == "C"))
    print("The provider, judgments, token usage, fixture, and push attempt were synthetic.")


if __name__ == "__main__":
    main()
