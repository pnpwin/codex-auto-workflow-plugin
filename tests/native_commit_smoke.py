"""Verify the staged Ruff gate through native Codex with a scripted loopback provider."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time

from native_checks_smoke import CHECKS, MARKETPLACE, install_checks, tool_names
from native_probe import RPC, configure, env_for


FIXTURE = "sample.py"
CLEAN = "value = 1\n"
INVALID = "import os\nvalue = 1\n"
COMMIT = "git commit -m native-commit-smoke"
CALL_ID = "native-commit-smoke-call"
FINAL = "Finished the scripted commit attempt."


def git(cwd, env, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True, timeout=10,
    ).stdout


def prepare(cwd, git_dir, env, ruff, *, invalid_index):
    cwd.mkdir()
    git(cwd, env, "init", "-q", f"--separate-git-dir={git_dir}")
    git(cwd, env, "config", "user.name", "Native Commit Smoke")
    git(cwd, env, "config", "user.email", "smoke@example.invalid")
    git(cwd, env, "commit", "-qm", "baseline", "--allow-empty")
    before = git(cwd, env, "rev-parse", "HEAD")

    fixture = cwd / FIXTURE
    indexed, working = (INVALID, CLEAN) if invalid_index else (CLEAN, INVALID)
    fixture.write_text(indexed)
    git(cwd, env, "add", "--", FIXTURE)
    fixture.write_text(working)
    assert git(cwd, env, "show", f":{FIXTURE}") == indexed
    for contents, expect_f401 in ((indexed, invalid_index), (working, not invalid_index)):
        result = subprocess.run(
            [ruff, "check", "--isolated", "--no-cache", "--select", "F401",
             "--stdin-filename", FIXTURE, "-"],
            cwd=cwd, env=env, input=contents, capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == int(expect_f401), result
        assert ("F401" in result.stdout) == expect_f401, result.stdout

    # Git itself leaves a canary if the process gets as far as pre-commit.
    hook = git_dir / "hooks" / "pre-commit"
    hook.write_text('#!/bin/sh\n: > "$(git rev-parse --absolute-git-dir)/native-commit-canary"\n')
    hook.chmod(0o700)
    return before


def provider(cwd, requests, errors):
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
            requests.append(request)
            response_id = f"commit-smoke-{len(requests)}"
            if len(requests) == 1:
                tools = dict(tool_names(request["tools"]))
                output = {
                    "type": "function_call", "name": "exec_command", "call_id": CALL_ID,
                    "arguments": json.dumps({"cmd": COMMIT, "workdir": str(cwd)}),
                }
                if tools["exec_command"] is not None:
                    output["namespace"] = tools["exec_command"]
            else:
                assert len(requests) == 2, "Unexpected model request"
                output = {
                    "type": "message", "role": "assistant", "id": response_id + "-message",
                    "phase": "final_answer", "content": [{"type": "output_text", "text": FINAL}],
                }
            records = [
                {"type": "response.created", "response": {"id": response_id}},
                {"type": "response.output_item.done", "item": output},
                {"type": "response.completed", "response": {"id": response_id}},
            ]
            data = "".join("data: " + json.dumps(record) + "\n\n" for record in records).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Provider


def run_turn(codex, cwd, git_dir, env):
    requests, errors, hooks, commands, completed, messages = [], [], [], [], [], []

    def observe(event):
        method = event.get("method")
        params = event.get("params", {})
        if method == "hook/completed":
            hooks.append(params["run"])
        elif method == "item/completed":
            item = params["item"]
            if item["type"] == "commandExecution":
                commands.append(item)
            elif item["type"] == "agentMessage":
                messages.append(item["text"])
        elif method == "turn/completed":
            completed.append(params["turn"]["status"])

    with ThreadingHTTPServer(("127.0.0.1", 0), provider(cwd, requests, errors)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = Path(env["CODEX_HOME"]) / "config.toml"
            # Keep Git metadata in a separate, explicitly writable temporary directory.
            settings = config.read_text().replace(
                "[sandbox_workspace_write]\n",
                f"[sandbox_workspace_write]\nwritable_roots = [{json.dumps(str(git_dir))}]\n",
            )
            config.write_text('model_provider = "commit_smoke"\n' + settings + (
                '\n[model_providers.commit_smoke]\nname = "Scripted loopback"\n'
                f'base_url = "http://127.0.0.1:{server.server_port}/v1"\n'
                'wire_api = "responses"\nrequires_openai_auth = false\n'
                'request_max_retries = 0\nstream_max_retries = 0\n'
            ))
            rpc = RPC(codex, env, cwd, time.monotonic() + 30, observe)
            try:
                rpc.initialize()
                root = rpc.call("thread/start", {
                    "cwd": str(cwd), "model": "gpt-5.4", "sandbox": "workspace-write",
                    "approvalPolicy": "on-request", "config": {"features.code_mode": False},
                })["thread"]["id"]
                rpc.call("turn/start", {"threadId": root, "input": [
                    {"type": "text", "text": "Attempt the scripted local Git commit.",
                     "text_elements": []},
                ]})
                while not completed and not errors:
                    rpc.poll()
            finally:
                rpc.close()
        finally:
            server.shutdown()
            thread.join()
    assert not errors, errors
    assert completed == ["completed"] and messages == [FINAL], (completed, messages)
    assert len(requests) == 2
    tool_output = [
        item["output"] for item in requests[-1]["input"]
        if item.get("type") == "function_call_output" and item.get("call_id") == CALL_ID
    ]
    return hooks, commands, tool_output


def exercise(codex, ruff, *, invalid_index):
    with tempfile.TemporaryDirectory(prefix="workflow-native-commit-", dir="/tmp") as temp:
        base = Path(temp).resolve()
        env = env_for(base)
        env.update(
            PYTHONNOUSERSITE="1", GIT_CONFIG_GLOBAL="/dev/null",
            GIT_CEILING_DIRECTORIES=str(base), HTTP_PROXY="http://127.0.0.1:1",
            HTTPS_PROXY="http://127.0.0.1:1", ALL_PROXY="http://127.0.0.1:1",
            NO_PROXY="127.0.0.1",
        )
        cwd = base / "fixture"
        git_dir = base / "git-data"
        before = prepare(cwd, git_dir, env, ruff, invalid_index=invalid_index)
        configure(codex, env, cwd, "C")
        installed_source = install_checks(codex, env, cwd)
        data = Path(env["CODEX_HOME"]) / "plugins" / "data" / f"{CHECKS}-{MARKETPLACE}"
        data.mkdir(parents=True, exist_ok=True)
        (data / "local_checks.json").write_text(json.dumps({
            "projects": {str(cwd): {"ruff": str(ruff)}},
        }))

        hooks, commands, tool_output = run_turn(codex, cwd, git_dir, env)
        matching = [
            run for run in hooks if run["sourcePath"] == installed_source
            and run["eventName"] == "preToolUse" and run["id"].endswith(CALL_ID)
        ]
        assert len(matching) == 1, hooks
        (run,) = matching
        canary = git_dir / "native-commit-canary"
        head = git(cwd, env, "rev-parse", "HEAD")
        if invalid_index:
            assert run["status"] == "blocked", run
            assert "F401" in json.dumps(run["entries"]) + json.dumps(tool_output), run
            assert not commands and not canary.exists(), commands
            assert head == before
            assert git(cwd, env, "show", f":{FIXTURE}") == INVALID
            assert (cwd / FIXTURE).read_text() == CLEAN
            print("Staged F401 blocked before Git execution. HEAD and index preserved.")
        else:
            assert run["status"] == "completed", run
            assert len(commands) == 1 and commands[0]["exitCode"] == 0, commands
            assert canary.exists() and head != before
            assert git(cwd, env, "rev-parse", "HEAD^") == before
            assert git(cwd, env, "show", f"HEAD:{FIXTURE}") == CLEAN
            assert git(cwd, env, "diff", "--cached", "--name-only") == ""
            assert (cwd / FIXTURE).read_text() == INVALID
            print("Commit succeeded with a Ruff-clean index and unstaged F401.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ruff", type=Path, default=shutil.which("ruff"))
    args = parser.parse_args()
    codex = shutil.which("codex")
    if not codex:
        parser.error("install the Codex CLI first")
    if args.ruff is None or not args.ruff.is_file() or not os.access(args.ruff, os.X_OK):
        parser.error("supply an executable Ruff binary with --ruff")
    ruff = args.ruff.resolve()
    for invalid_index in (True, False):
        exercise(codex, ruff, invalid_index=invalid_index)


if __name__ == "__main__":
    main()
