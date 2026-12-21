"""Exercise native lint hooks with an isolated Codex profile and loopback provider."""

import argparse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

from native_probe import ROOT, RPC, cmd, configure, env_for


CHECKS_NAME = "auto-workflow-checks"
CHECKS_TOOLS = ("ruff", "flake8", "black", "isort", "mypy", "pyright", "eslint", "biome", "node")
CHECKS_COMMAND = ('"$(PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin command -v python3)" '
                  '-I -B "$PLUGIN_ROOT/hooks/checks.py"')
HOOK_TIMEOUTS = {"sessionStart": 180, "preToolUse": 30, "postToolUse": 30, "postModelRequest": 30}


def register_checks(codex, env, cwd, install_tools):
    home = Path(env["CODEX_HOME"])
    plugin = f"{CHECKS_NAME}@auto-workflow-local"
    assert json.loads(cmd(codex, env, cwd, ["plugin", "add", plugin, "--json"]))["pluginId"] == plugin
    source = ROOT / "plugins" / CHECKS_NAME
    manifest = Path(".codex-plugin/plugin.json")
    version = json.loads((source / manifest).read_text())["version"]
    installed = home / "plugins/cache/auto-workflow-local" / CHECKS_NAME / version
    declaration = installed / "hooks/hooks.json"
    assert declaration.resolve() == declaration, declaration

    def package_files(root):
        return {
            entry.relative_to(root): entry.read_bytes()
            for entry in root.rglob("*")
            if entry.is_file() and "__pycache__" not in entry.parts
        }

    # Local marketplace copies can contain bytecode, which -B can still load.
    for cache in installed.rglob("__pycache__"):
        shutil.rmtree(cache)
    assert not any(entry.is_symlink() for entry in installed.rglob("*")), installed
    assert package_files(installed) == package_files(source), installed

    rpc = RPC(codex, env, cwd, time.monotonic() + 30, lambda _: None)
    try:
        rpc.initialize()
        registration, = rpc.call("hooks/list", {"cwds": [str(cwd)]})["data"]
        assert not registration["errors"], registration
        hooks = registration["hooks"]
    finally:
        rpc.close()
    selected = [hook for hook in hooks if hook.get("pluginId") == plugin]
    assert len(selected) == len(HOOK_TIMEOUTS), selected
    assert {hook["eventName"]: hook["timeoutSec"] for hook in selected} == HOOK_TIMEOUTS, selected
    assert all(
        hook["source"] == "plugin" and hook["handlerType"] == "command"
        and hook["command"] == CHECKS_COMMAND and hook["enabled"]
        and hook["trustStatus"] == "untrusted"
        for hook in selected
    ), selected

    assert {hook["sourcePath"] for hook in selected} == {str(declaration)}, selected
    trust = []
    for hook in selected:
        if hook["eventName"] == "sessionStart" and not install_tools:
            continue
        hashes = hook["currentHash"].split("/")
        assert len(hashes) == 2 and all(re.fullmatch(r"sha256:[a-f0-9]{64}", part) for part in hashes), hook
        trust.append((hook["key"], *hashes))
    with (home / "config.toml").open("a") as out:
        for key, declaration_hash, content_hash in trust:
            out.write(
                f"\n[hooks.state.{json.dumps(key)}]\ntrusted_hash = {json.dumps(declaration_hash)}"
                f"\ntrusted_content_hash = {json.dumps(content_hash)}\n"
            )
    return declaration


def verify_tools(env, cwd, data, hook_source):
    script = """
import sys
from pathlib import Path

hooks, cwd, data, *names = sys.argv[1:]
sys.path.insert(0, hooks)
from discovery import program

for name in names:
    path = Path(program(name, Path(cwd), Path(data))).resolve()
    assert path.is_relative_to(Path(data).resolve()), (name, path)
"""
    verified = subprocess.run(
        ["python3", "-I", "-B", "-c", script, str(hook_source.parent), str(cwd), str(data), *CHECKS_TOOLS],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=10,
    )
    assert verified.returncode == 0, verified.stderr


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--ruff", help="use an existing Ruff executable without network installation")
    mode.add_argument("--install-tools", action="store_true", help="allow official tool downloads in a fresh profile")
    args = parser.parse_args()
    if not args.install_tools:
        ruff = args.ruff or shutil.which("ruff")
        if not ruff:
            parser.error("Ruff not found on PATH; pass --ruff or explicitly allow downloads with --install-tools")
        ruff = Path(ruff).resolve(strict=True)
    codex = shutil.which("codex")
    assert codex
    with tempfile.TemporaryDirectory(prefix="lint-native-", dir="/tmp") as tmp:
        base = Path(tmp).resolve()
        env = env_for(base)
        env.update(
            PYTHONNOUSERSITE="1",
            GIT_CONFIG_GLOBAL="/dev/null",
            # Match the scoped Git configuration supplied to hooks by Desktop.
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="credential.https://example.invalid.helper",
            GIT_CONFIG_VALUE_0="",
            GIT_CEILING_DIRECTORIES=str(base),
            NO_PROXY="127.0.0.1",
        )
        runtime = base / "bin"
        runtime.mkdir()
        if args.install_tools:
            (runtime / "python3").symlink_to(Path(sys.executable).resolve(strict=True))
            env["PATH"] = os.pathsep.join((str(runtime), "/usr/bin", "/bin"))
            assert not any(shutil.which(name, path=env["PATH"]) for name in (*CHECKS_TOOLS, "npm"))
        else:
            shutil.copy2(ruff, runtime / "ruff")
            env.update(
                PATH=str(runtime) + os.pathsep + env["PATH"],
                HTTP_PROXY="http://127.0.0.1:1",
                HTTPS_PROXY="http://127.0.0.1:1",
                ALL_PROXY="http://127.0.0.1:1",
            )
        cwd, git_dir = base / "fixture", base / "git-data"
        cwd.mkdir()

        def git(*args):
            return subprocess.run(
                ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
            ).stdout

        git("init", "-q", f"--separate-git-dir={git_dir}")
        git("config", "user.name", "Smoke")
        git("config", "user.email", "smoke@example.invalid")
        git("commit", "-qm", "baseline", "--allow-empty")
        head = git("rev-parse", "HEAD")
        configure(codex, env, cwd, "C")
        hook_source = register_checks(codex, env, cwd, args.install_tools)
        home = Path(env["CODEX_HOME"])
        data = home / "plugins/data" / f"{CHECKS_NAME}-auto-workflow-local"
        assert not (data / "local_checks.json").exists()
        assert not (data / "tools").exists(), data
        requests, errors, events = [], [], []
        commands = [
            "printf 'import os\\nvalue = 1\\n' > sample.py",
            "git add sample.py && printf 'value = 1\\n' > sample.py",
            "git commit -m smoke",
            "git add sample.py",
            "git commit -m smoke",
        ]

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                try:
                    assert self.path == "/v1/responses"
                    req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    if args.install_tools and not requests:
                        verify_tools(env, cwd, data, hook_source)
                    requests.append(req)
                    n = len(requests)
                    if n <= len(commands):
                        namespace = next(
                            (
                                t.get("name")
                                for t in req["tools"]
                                if t.get("type") == "namespace"
                                and any(x.get("name") == "exec_command" for x in t.get("tools", []))
                            ),
                            None,
                        )
                        item = {
                            "type": "function_call",
                            "name": "exec_command",
                            "call_id": f"call-{n}",
                            "arguments": json.dumps({"cmd": commands[n - 1], "workdir": str(cwd)}),
                        }
                        if namespace:
                            item["namespace"] = namespace
                    else:
                        assert n == len(commands) + 1
                        item = {
                            "type": "message",
                            "role": "assistant",
                            "id": "final",
                            "phase": "final_answer",
                            "content": [{"type": "output_text", "text": "Done."}],
                        }
                    rid = f"response-{n}"
                    usage = {
                        "input_tokens": 100,
                        "input_tokens_details": {"cached_tokens": 30},
                        "output_tokens": 5,
                        "output_tokens_details": {"reasoning_tokens": 2},
                        "total_tokens": 105,
                    }
                    body = "".join(
                        "data: " + json.dumps(x) + "\n\n"
                        for x in [
                            {"type": "response.created", "response": {"id": rid}},
                            {"type": "response.output_item.done", "item": item},
                            {"type": "response.completed", "response": {"id": rid, "usage": usage}},
                        ]
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except Exception as exc:
                    errors.append(exc)
                    self.send_error(500)

        with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            config = home / "config.toml"
            settings = config.read_text().replace(
                "[sandbox_workspace_write]\n",
                f"[sandbox_workspace_write]\nwritable_roots = [{json.dumps(str(git_dir))}]\n",
            )
            config.write_text(
                'model_provider = "smoke"\n'
                + settings
                + f'\n[model_providers.smoke]\nname = "Loopback"\nbase_url = "http://127.0.0.1:{server.server_port}/v1"\nwire_api = "responses"\nrequires_openai_auth = false\nrequest_max_retries = 0\nstream_max_retries = 0\n'
            )
            rpc = RPC(codex, env, cwd, time.monotonic() + (240 if args.install_tools else 60), events.append)
            try:
                rpc.initialize()
                tid = rpc.call(
                    "thread/start",
                    {
                        "cwd": str(cwd),
                        "model": "gpt-5.4",
                        "sandbox": "workspace-write",
                        "approvalPolicy": "on-request",
                        "config": {"features.code_mode": False},
                    },
                )["thread"]["id"]
                rpc.call(
                    "turn/start",
                    {
                        "threadId": tid,
                        "input": [
                            {
                                "type": "text",
                                "text": "Execute the local scripted fixture.",
                                "text_elements": [],
                            }
                        ],
                    },
                )
                while not any(e.get("method") == "turn/completed" for e in events) and not errors:
                    rpc.poll()
            finally:
                rpc.close()
                server.shutdown()
                thread.join()
        assert not errors, errors
        assert len(requests) == 6
        executed = {
            e["params"]["item"]["id"]: e["params"]["item"]
            for e in events
            if e.get("method") == "item/completed" and e["params"]["item"].get("type") == "commandExecution"
        }
        assert set(executed) == {"call-1", "call-2", "call-4", "call-5"} and all(
            item["exitCode"] == 0 for item in executed.values()
        ), executed
        runs = [e["params"]["run"] for e in events if e.get("method") == "hook/completed"]
        lint_runs = [
            (run["eventName"], run["status"], run["entries"])
            for run in runs if run["sourcePath"] == str(hook_source)
        ]
        assert (data / "lint.sqlite3").is_file(), lint_runs
        with closing(sqlite3.connect((data / "lint.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            stats = db.execute(
                "SELECT count(*),sum(input_tokens),sum(cached_tokens),sum(output_tokens) "
                "FROM events WHERE kind='Usage'"
            ).fetchone()
            assert stats == (6, 600, 180, 30), stats
            outcomes = dict(db.execute("SELECT kind, count(*) FROM events GROUP BY kind"))
            for kind in ("EarlyLintFinding", "CommitLintFinding", "CommitLintClean"):
                assert outcomes.get(kind) == 1, (outcomes, lint_runs)
        assert "[Auto Workflow Checks]" not in json.dumps(requests[0]["input"])
        assert "F401" not in json.dumps(requests[0]["input"]) and "F401" in json.dumps(
            requests[1]["input"]
        ), [
            e["params"]["item"]
            for e in events
            if e.get("method") == "item/completed" and e["params"]["item"].get("type") == "commandExecution"
        ]
        startup = [
            r for r in runs
            if r["eventName"] == "sessionStart" and r["sourcePath"] == str(hook_source)
            and r["status"] == "completed" and r["source"] == "plugin"
        ]
        assert len(startup) == int(args.install_tools), runs
        assert any(
            r["eventName"] == "preToolUse"
            and r["status"] == "blocked"
            and r["id"].endswith("call-3")
            and "F401" in json.dumps(r["entries"])
            for r in runs
        ), runs
        assert any(
            r["eventName"] == "userPromptSubmit"
            and r["status"] == "completed"
            and "auto-workflow-goals" in r["sourcePath"]
            for r in runs
        ), runs
        assert any(
            r["eventName"] == "preToolUse" and r["status"] == "completed" and r["id"].endswith("call-5")
            for r in runs
        ), runs
        assert git("rev-parse", "HEAD") != head and git("show", "HEAD:sample.py") == "value = 1\n"
        assert not (data / "local_checks.json").exists()
        if args.install_tools:
            print("PASS: SessionStart installed " + ", ".join(CHECKS_TOOLS) + " by the first provider request")
        print("PASS: automatic early F401, no premature guidance, staged block and successful retry")


if __name__ == "__main__":
    main()
