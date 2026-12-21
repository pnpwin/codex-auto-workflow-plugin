"""Verify E501 feedback and scripted Git recovery through native Codex on loopback."""

import argparse
import ast
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time

from native_checks_smoke import CHECKS, MARKETPLACE, install_checks, tool_names
from native_commit_smoke import git
from native_probe import ROOT, RPC, configure, env_for


FIXTURE = "sample.py"
# The submitted source in checks-lint-eval/live-3/ceiling-C/submitted.txt.
NOTE = "This conversion is part of the numeric overflow handling policy for samples."
ADJUST = "\n\ndef adjust(value: int) -> int:\n    return min(value, 99)\n"
LONG = f'NOTE = "{NOTE}"\n' + ADJUST
SHORT = (
    'NOTE = (\n'
    '    "This conversion is part of the numeric "\n'
    '    "overflow handling policy for samples."\n'
    ')\n'
) + ADJUST
LIMIT = 79
DIAGNOSTIC = f"{FIXTURE}:1:{LIMIT + 1}: E501 line too long ({len(LONG.splitlines()[0])} > {LIMIT} characters)"
HOOK_DIAGNOSTIC = DIAGNOSTIC.replace(": E501", ": [flake8] E501")
COMMIT = "git commit -m native-e501-smoke"
ADD = f"git add -- {FIXTURE}"
FINAL = "Completed the scripted recovery."


def write_source(contents):
    return f"printf %s {shlex.quote(contents)} > {FIXTURE}"


COMMANDS = (
    ("long-edit", write_source(LONG)),
    ("first-add", ADD),
    ("blocked-commit", COMMIT),
    ("wrap-edit", write_source(SHORT)),
    ("second-add", ADD),
    ("clean-commit", COMMIT),
)


def prepare(cwd, git_dir, env, flake8):
    cwd.mkdir()
    git(cwd, env, "init", "-q", f"--separate-git-dir={git_dir}")
    git(cwd, env, "config", "user.name", "Native E501 Smoke")
    git(cwd, env, "config", "user.email", "smoke@example.invalid")
    (cwd / FIXTURE).write_text(SHORT.replace("min(value, 99)", "value"))
    git(cwd, env, "add", "--", FIXTURE)
    git(cwd, env, "commit", "-qm", "baseline")
    for source, expected in ((LONG, DIAGNOSTIC), (SHORT, "")):
        lint = subprocess.run(
            [flake8, "--isolated", "--max-line-length", str(LIMIT), "--stdin-display-name", FIXTURE, "-"],
            cwd=cwd, env=env, input=source, capture_output=True, text=True, timeout=10,
        )
        assert lint.returncode == int(bool(expected)), lint
        assert lint.stdout.strip() == expected, lint
    hook = git_dir / "hooks" / "pre-commit"
    hook.write_text('#!/bin/sh\nprintf "run\\n" >> "$(git rev-parse --absolute-git-dir)/commit-canary"\n')
    hook.chmod(0o700)
    return git(cwd, env, "rev-parse", "HEAD")


def script(cwd, git_dir, env, before, expect_recovery):
    requests, evidence = [], {}

    def respond(request, response_id):
        items = request["input"]
        previous = requests[-1] if requests else []
        requests.append(items)
        step = len(requests) - 1
        if step == 0:
            assert "E501" not in json.dumps(items), items
        elif step == 1:
            fresh_context = [item for item in items if item not in previous and item.get("type") == "message"]
            lint = [part["text"] for item in fresh_context if item.get("role") == "developer"
                    for part in item["content"] if HOOK_DIAGNOSTIC in part.get("text", "")]
            assert len(lint) == 1, items[-2:]
            evidence["post_edit"] = lint[0]
            if expect_recovery:
                if "Wrap the line" not in lint[0] or "preserve the exact value" not in lint[0]:
                    raise AssertionError(lint[0])
            assert (cwd / FIXTURE).read_text() == LONG
            assert git(cwd, env, "diff", "--cached", "--name-only") == ""
        elif step == 3:
            denial = [
                item["output"] for item in items
                if item.get("type") == "function_call_output" and item["call_id"] == "blocked-commit"
            ]
            assert len(denial) == 1, items[-8:]
            denial_text = json.dumps(denial[0])
            assert HOOK_DIAGNOSTIC in denial_text and "stag" in denial_text.lower(), denial
            evidence["pre_commit"] = denial[0]
            if expect_recovery:
                assert re.search(r"\bwrap\b.+preserve the exact value", denial_text, re.I), denial
                assert re.search(r"\bstage\b.+\bretry the commit\b", denial_text, re.I), denial
            assert not (git_dir / "commit-canary").exists()
            assert git(cwd, env, "rev-parse", "HEAD") == before
            assert git(cwd, env, "show", f":{FIXTURE}") == LONG

        if step == len(COMMANDS):
            return {
                "type": "message", "role": "assistant", "id": response_id + "-message",
                "phase": "final_answer", "content": [{"type": "output_text", "text": FINAL}],
            }
        name, command = COMMANDS[step]
        namespace = dict(tool_names(request["tools"]))["exec_command"]
        item = {
            "type": "function_call", "name": "exec_command", "call_id": name,
            "arguments": json.dumps({"cmd": command, "workdir": str(cwd)}),
        }
        if namespace is not None:
            item["namespace"] = namespace
        return item

    return respond, evidence


def run_turn(codex, cwd, git_dir, env, respond):
    errors, hooks, commands, completed, messages = [], [], [], [], []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            try:
                assert self.path == "/v1/responses", self.path
                assert "Authorization" not in self.headers
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                response_id = f"e501-smoke-{time.monotonic_ns()}"
                records = [
                    {"type": "response.created", "response": {"id": response_id}},
                    {"type": "response.output_item.done", "item": respond(request, response_id)},
                    {"type": "response.completed", "response": {"id": response_id}},
                ]
                data = "".join("data: " + json.dumps(record) + "\n\n" for record in records).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as error:
                errors.append(error)
                self.send_error(500, "Scripted response failed")

    def observe(event):
        method, params = event.get("method"), event.get("params", {})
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

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        config = Path(env["CODEX_HOME"]) / "config.toml"
        settings = config.read_text().replace(
            "[sandbox_workspace_write]\n",
            f"[sandbox_workspace_write]\nwritable_roots = [{json.dumps(str(git_dir))}]\n",
        )
        config.write_text('model_provider = "e501_smoke"\n' + settings + (
            '\n[model_providers.e501_smoke]\nname = "Scripted loopback"\n'
            f'base_url = "http://127.0.0.1:{server.server_port}/v1"\n'
            'wire_api = "responses"\nrequires_openai_auth = false\n'
            'request_max_retries = 0\nstream_max_retries = 0\n'
        ))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            rpc = RPC(codex, env, cwd, time.monotonic() + 45, observe)
            try:
                rpc.initialize()
                root = rpc.call("thread/start", {
                    "cwd": str(cwd), "model": "gpt-5.4", "sandbox": "workspace-write",
                    "approvalPolicy": "on-request", "config": {"features.code_mode": False},
                })["thread"]["id"]
                rpc.call("turn/start", {"threadId": root, "input": [
                    {"type": "text", "text": "Run the scripted local Git smoke test.", "text_elements": []},
                ]})
                while not completed and not errors:
                    rpc.poll()
            finally:
                rpc.close()
        finally:
            server.shutdown()
            thread.join()
    if errors:
        errors[0].add_note(str([(h["eventName"], h["status"]) for h in hooks[-8:]]))
        raise errors[0]
    assert completed == ["completed"] and messages == [FINAL], (completed, messages)
    assert [item["exitCode"] for item in commands] == [0] * (len(COMMANDS) - 1), commands
    return hooks


def exercise(codex, flake8, expect_recovery):
    with tempfile.TemporaryDirectory(prefix="workflow-native-e501-", dir="/tmp") as temp:
        base = Path(temp).resolve()
        env = env_for(base)
        env.update(
            PYTHONNOUSERSITE="1", GIT_CONFIG_GLOBAL="/dev/null",
            GIT_CEILING_DIRECTORIES=str(base), HTTP_PROXY="http://127.0.0.1:1",
            HTTPS_PROXY="http://127.0.0.1:1", ALL_PROXY="http://127.0.0.1:1",
            NO_PROXY="127.0.0.1",
        )
        cwd, git_dir = base / "fixture", base / "git-data"
        before = prepare(cwd, git_dir, env, flake8)
        configure(codex, env, cwd, "C")
        installed_source = install_checks(codex, env, cwd)
        data = Path(env["CODEX_HOME"]) / "plugins" / "data" / f"{CHECKS}-{MARKETPLACE}"
        data.mkdir(parents=True, exist_ok=True)
        (data / "local_checks.json").write_text(json.dumps({
            "projects": {str(cwd): {
                "early": True, "review": "off",
                "linters": {"flake8": {"executable": str(flake8), "max_line_length": LIMIT}},
            }},
        }))

        respond, evidence = script(cwd, git_dir, env, before, expect_recovery)
        hooks = run_turn(codex, cwd, git_dir, env, respond)
        for event, call, status in (
            ("postToolUse", "long-edit", "completed"),
            ("preToolUse", "blocked-commit", "blocked"),
            ("preToolUse", "clean-commit", "completed"),
        ):
            matches = [run["status"] for run in hooks if run["sourcePath"] == installed_source
                       and run["eventName"] == event and run["id"].endswith(call)]
            assert matches == [status], (event, call, matches)

        assert (git_dir / "commit-canary").read_text() == "run\n"
        assert git(cwd, env, "rev-list", "--count", before.strip() + "..HEAD") == "1\n"
        assert git(cwd, env, "diff", "--name-only", before.strip(), "HEAD") == f"{FIXTURE}\n"
        assert git(cwd, env, "status", "--porcelain", "--untracked-files=all") == ""
        committed = git(cwd, env, "show", f"HEAD:{FIXTURE}")
        if committed != SHORT or committed != (cwd / FIXTURE).read_text():
            raise AssertionError("The committed file differs from the expected repair")
        note = ast.parse(committed, filename=FIXTURE).body[0]
        if (not isinstance(note, ast.Assign) or len(note.targets) != 1
                or not isinstance(note.targets[0], ast.Name) or note.targets[0].id != "NOTE"
                or ast.literal_eval(note.value) != NOTE):
            raise AssertionError("The repair changed the value of NOTE")
        print(json.dumps({
            "hook_sha256": {
                name: sha256((ROOT / "plugins" / CHECKS / "hooks" / name).read_bytes()).hexdigest()
                for name in ("commit_lint.py", "workflow.py")
            },
            "provider": "scripted_loopback",
            "next_request_after_edit": evidence["post_edit"],
            "next_request_after_block": evidence["pre_commit"],
            "blocked_commit_preserved_head_and_index": True,
            "local_commits": 1,
            "note_preserved": True,
            "clean_worktree": True,
        }, ensure_ascii=False))


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run this smoke test without Python optimization")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flake8", type=Path, required=True)
    parser.add_argument("--expect-recovery", action="store_true")
    args = parser.parse_args()
    codex = shutil.which("codex")
    if not codex:
        parser.error("install the Codex CLI first")
    if not args.flake8.is_absolute() or not args.flake8.is_file() or not os.access(args.flake8, os.X_OK):
        parser.error("supply the absolute path to an executable flake8 with --flake8")
    exercise(codex, args.flake8.resolve(), args.expect_recovery)
