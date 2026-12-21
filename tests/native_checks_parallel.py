"""Run overlapping native Codex sessions against one disposable Checks database."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time

from native_checks_smoke import (
    CHECKS, FINAL, FIXTURE, MARKETPLACE, ROLES, assigned_role, install_checks, native_spawn,
    verify_child_metadata,
)
from native_probe import ARMS, RPC, cmd, configure, env_for
from native_worker_smoke import tool_names


FILE = "report.md"
CASES = ("git_a", "git_b", "home_a", "home_b", "outside")
SYSTEM_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def digest(value):
    return sha256(value.encode()).hexdigest()


class Session:
    def __init__(self, case, cwd, tokens):
        self.case, self.cwd, self.tokens = case, cwd, tokens
        self.text = not case.startswith("git_")
        self.prompt = (
            (f"Checks: text {FILE}" if self.text else "Checks: short")
            + f"\nVerify the local {FILE} fixture."
        )
        self.script = iter([
            native_spawn("critic", "parallel"),
            ("wait_agent", {"timeout_ms": 10000}),
            native_spawn("verifier", "parallel"),
            ("wait_agent", {"timeout_ms": 10000}),
            None,
        ])
        self.requests = Counter()
        self.children = {}
        self.finished = {role: threading.Event() for role in ROLES}
        self.hooks, self.completed, self.messages = [], [], []
        self.root = None

    def serve(self, request, barriers):
        role = assigned_role(request["input"])
        attempt = self.requests[role]
        self.requests[role] += 1
        if attempt == 0:
            barriers[role].wait(timeout=20)
        response_id = f"parallel-{role}-{attempt}"
        if role == "parent":
            action = next(self.script)
            if attempt == 2:
                assert self.finished["critic"].wait(8), self.case
            if action is None:
                assert self.finished["verifier"].wait(8), self.case
            message = FINAL
        else:
            assert attempt == 0, (self.case, role, attempt)
            action = None
            message = json.dumps({
                "role": role, "verdict": "approve", "evidence": f"{FILE} matches the fixture",
            })
        if action is None:
            output = {"type": "message", "role": "assistant", "id": response_id + "-message",
                      "phase": "final_answer", "content": [{"type": "output_text", "text": message}]}
        else:
            name, arguments = action
            namespace = dict(tool_names(request["tools"]))[name]
            output = {"type": "function_call", "name": name, "call_id": response_id + "-call",
                      "arguments": json.dumps(arguments)}
            if namespace is not None:
                output["namespace"] = namespace
        usage = {"input_tokens": self.tokens, "output_tokens": 10, "total_tokens": self.tokens + 10,
                 "input_tokens_details": {"cached_tokens": 5},
                 "output_tokens_details": {"reasoning_tokens": 2}}
        return [
            {"type": "response.created", "response": {"id": response_id}},
            {"type": "response.output_item.done", "item": output},
            {"type": "response.completed", "response": {"id": response_id, "usage": usage}},
        ]

    def run(self, codex, env, source, errors):
        def observe(event):
            method = event.get("method")
            params = event.get("params", {})
            thread = params.get("threadId")
            if method == "item/completed":
                item = params["item"]
                assert item["type"] != "commandExecution", (self.case, item)
                if item["type"] == "subAgentActivity" and item["kind"] == "started":
                    role = item["agentPath"].split("/")[-1].removesuffix("_native_parallel")
                    assert role in ROLES and role not in self.children, (self.case, item)
                    self.children[role] = item["agentThreadId"]
                elif item["type"] == "agentMessage" and thread == self.root:
                    self.messages.append(item["text"])
            elif method == "hook/completed":
                run = params["run"]
                self.hooks.append((thread, run))
                if run["sourcePath"] == source and run["eventName"] == "subagentStop":
                    for role, child in self.children.items():
                        if thread == child:
                            assert run["status"] == "completed", (self.case, run)
                            self.finished[role].set()
            elif method == "turn/completed" and thread == self.root:
                self.completed.append(params["turn"]["status"])

        rpc = RPC(codex, env, self.cwd, time.monotonic() + 50, observe)
        try:
            self.pid = rpc.p.pid
            rpc.initialize()
            self.root = rpc.call("thread/start", {
                "cwd": str(self.cwd), "model": "gpt-5.4", "sandbox": "workspace-write",
                "approvalPolicy": "on-request", "config": {
                    "features.code_mode": False, "features.multi_agent_v2": True,
                    "model_provider": self.case,
                },
            })["thread"]["id"]
            rpc.call("turn/start", {"threadId": self.root, "input": [
                {"type": "text", "text": self.prompt, "text_elements": []},
            ]})
            while not self.completed and not errors:
                rpc.poll()
        finally:
            rpc.close()

    def verify_hooks(self, source):
        assert self.completed == ["completed"] and self.messages == [FINAL], (
            self.case, self.completed, self.messages, self.hooks,
        )
        assert self.requests == {"parent": 5, "critic": 1, "verifier": 1}, (self.case, self.requests)
        assert set(self.children) == set(ROLES), (self.case, self.children)
        successful = {
            (thread, run["eventName"]) for thread, run in self.hooks
            if run["sourcePath"] == source and run["status"] == "completed"
        }
        assert {(self.root, event) for event in ("userPromptSubmit", "stop")} <= successful
        for role, child in self.children.items():
            assert {(child, event) for event in ("subagentStart", "subagentStop")} <= successful, role
        assert any(
            thread == self.root and run["eventName"] == "userPromptSubmit"
            and f"/{ARMS['C']}/" in run["sourcePath"] and run["status"] == "completed"
            for thread, run in self.hooks
        ), self.case


def provider(sessions, barriers, errors):
    routes = {f"/{case}/v1/responses": session for case, session in sessions.items()}

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            try:
                session = routes[self.path]
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                records = session.serve(request, barriers)
                data = "".join("data: " + json.dumps(record) + "\n\n" for record in records).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as error:
                errors.append(error)
                for barrier in barriers.values():
                    barrier.abort()
                self.send_error(500, "Scripted response failed")

    return Provider


def configure_provider(env, port, text_dirs):
    config = Path(env["CODEX_HOME"]) / "config.toml"
    # The default stays on loopback if a thread override is unsupported.
    prefix = 'model_provider = "git_a"\ncheck_for_update_on_startup = false\n'
    blocks = [
        f'\n[model_providers.{case}]\nname = "Scripted loopback {case}"\n'
        f'base_url = "http://127.0.0.1:{port}/{case}/v1"\n'
        'wire_api = "responses"\nrequires_openai_auth = false\n'
        'request_max_retries = 0\nstream_max_retries = 0\n'
        for case in CASES
    ]
    text = config.read_text()
    for cwd in text_dirs:
        text += f'\n[projects.{json.dumps(str(cwd))}]\ntrust_level = "trusted"\n'
    config.write_text(prefix + text + "".join(blocks))


def verify_database(database, sessions):
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        tasks = db.execute("SELECT id, project, session, active, state FROM tasks").fetchall()
        roles = db.execute("SELECT task, role, agent FROM bindings").fetchall()
        events = db.execute("SELECT task, role, agent, kind, version FROM events").fetchall()
        usage = db.execute(
            "SELECT task, role, agent, input_tokens, cached_tokens, output_tokens, identified, version "
            "FROM usage"
        ).fetchall()
    assert len(tasks) == len(sessions), tasks
    assert len(roles) == len(ROLES) * len(sessions), roles
    assert len({session.pid for session in sessions}) == len(sessions)
    threads = [thread for session in sessions for thread in (session.root, *session.children.values())]
    assert len(set(threads)) == len(threads) == 3 * len(sessions), threads
    versions = {}
    for session in sessions:
        ((task, project, _, active, encoded),) = [
            row for row in tasks if row[2] == digest(session.root)
        ]
        state = json.loads(encoded)
        assert project == digest(str(session.cwd)), (session.case, project)
        assert active == 0 and state["phase"] == "approved", (session.case, state)
        assert bool(state["target"]) == session.text, (session.case, state)
        assert not state.get("push") and not state.get("sent"), (session.case, state)
        expected = {role: digest(thread) for role, thread in {"main": session.root, **session.children}.items()}
        assert {role: state[role] for role in ROLES} == {role: expected[role] for role in ROLES}
        assert {(role, agent) for key, role, agent in roles if key == task} == {
            (role, expected[role]) for role in ROLES
        }
        version = versions[session.case] = state["version"]
        scoped_events = [(role, agent, kind) for key, role, agent, kind, rev in events
                         if key == task and rev == version]
        assert {(role, expected[role], "SubagentStop") for role in ROLES} <= set(scoped_events)
        assert {agent for _, agent, _ in scoped_events} <= set(expected.values())
        scoped_usage = [row[1:] for row in usage if row[0] == task]
        assert Counter(row[0] for row in scoped_usage) == {"main": 5, "critic": 1, "verifier": 1}, (
            session.case, scoped_usage,
        )
        for role, agent, inputs, cached, outputs, identified, revision in scoped_usage:
            assert (agent, inputs, cached, outputs, identified, revision) == (
                expected[role], session.tokens, 5, 10, 1, version,
            ), (session.case, role, inputs, revision)
    assert versions["git_a"] == versions["git_b"]
    assert versions["home_a"] == versions["home_b"]
    return len(tasks), len(threads), len(usage)


def main():
    codex = shutil.which("codex", path=SYSTEM_PATH)
    assert codex is not None, "Install the Codex CLI on the system or Homebrew PATH"
    with tempfile.TemporaryDirectory(prefix="workflow-native-parallel-", dir="/tmp") as name:
        base = Path(name).resolve()
        env = env_for(base)
        env.update(
            PATH=SYSTEM_PATH, PYTHONNOUSERSITE="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_CEILING_DIRECTORIES=str(base),
            HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1",
            ALL_PROXY="http://127.0.0.1:1", NO_PROXY="127.0.0.1",
        )
        version = cmd(codex, env, base, ["--version"]).strip()
        git, outside, home = base / "git", base / "outside", Path(env["HOME"])
        git.mkdir()
        outside.mkdir()
        subprocess.run(["git", "init", "-q"], env=env, cwd=git, check=True)
        for cwd in (home, outside):
            no_git = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd,
                                    env=env, capture_output=True, check=False)
            assert no_git.returncode != 0 and not no_git.stdout, cwd
        for cwd in (git, home, outside):
            (cwd / FILE).write_text(FIXTURE)
        configure(codex, env, git, "C")
        source = install_checks(codex, env, git)
        sessions = {
            case: Session(case, cwd, 31 + index)
            for index, (case, cwd) in enumerate(zip(CASES, (git, git, home, home, outside)))
        }
        barriers = {role: threading.Barrier(len(sessions)) for role in ("parent", *ROLES)}
        errors = []
        started = time.monotonic()
        with ThreadingHTTPServer(("127.0.0.1", 0), provider(sessions, barriers, errors)) as server:
            configure_provider(env, server.server_port, (home, outside))
            listener = threading.Thread(target=server.serve_forever)
            listener.start()
            failures = {}
            try:
                with ThreadPoolExecutor(max_workers=len(sessions)) as workers:
                    futures = {case: workers.submit(session.run, codex, env, source, errors)
                               for case, session in sessions.items()}
                    for case, future in futures.items():
                        try:
                            future.result()
                        except Exception as error:
                            failures[case] = error
            finally:
                server.shutdown()
                listener.join()

        assert not (errors or failures), (
            errors, failures, {case: session.requests for case, session in sessions.items()},
            {case: [(run["eventName"], run["status"]) for _, run in session.hooks]
             for case, session in sessions.items()},
        )
        for session in sessions.values():
            session.verify_hooks(source)
            verify_child_metadata(Path(env["CODEX_HOME"]), session.root, session.children, "parallel")
        data = Path(env["CODEX_HOME"]) / "plugins" / "data" / f"{CHECKS}-{MARKETPLACE}"
        task_count, threads, usage_count = verify_database(data / "checks.sqlite3", sessions.values())
        assert all((cwd / FILE).read_text() == FIXTURE for cwd in (git, home, outside))
        elapsed = time.monotonic() - started
    print(
        f"{version}: {task_count} overlapping root processes, {threads} distinct native threads, "
        f"{usage_count} attributed usage receipts, one SQLite database in {elapsed:.2f}s."
    )
    print("Approved independently: Git ×2 in the same root, HOME text ×2 in the same directory, "
          "text ×1 in a different non-Git directory.")
    print("The controller overlapped all five sessions at parent, critic and verifier requests. "
          "Provider judgments and token values were scripted.")


if __name__ == "__main__":
    main()
