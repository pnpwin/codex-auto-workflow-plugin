"""Exercise native lint hooks with an isolated Codex profile and loopback provider."""

import argparse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time

from native_probe import RPC, cmd, configure, env_for


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ruff", default=shutil.which("ruff"), required=not bool(shutil.which("ruff")))
    args = parser.parse_args()
    ruff = str(Path(args.ruff).resolve(strict=True))
    codex = shutil.which("codex")
    assert codex
    with tempfile.TemporaryDirectory(prefix="lint-native-", dir="/tmp") as tmp:
        base = Path(tmp).resolve()
        env = env_for(base)
        env.update(
            PATH=str(Path(ruff).parent) + os.pathsep + env["PATH"],
            PYTHONNOUSERSITE="1",
            GIT_CONFIG_GLOBAL="/dev/null",
            # Match the scoped Git configuration supplied to hooks by Desktop.
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="credential.https://example.invalid.helper",
            GIT_CONFIG_VALUE_0="",
            GIT_CEILING_DIRECTORIES=str(base),
            HTTP_PROXY="http://127.0.0.1:1",
            HTTPS_PROXY="http://127.0.0.1:1",
            ALL_PROXY="http://127.0.0.1:1",
            NO_PROXY="127.0.0.1",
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
        plugin = "auto-workflow-checks@auto-workflow-local"
        assert json.loads(cmd(codex, env, cwd, ["plugin", "add", plugin, "--json"]))["pluginId"] == plugin
        home = Path(env["CODEX_HOME"])
        data = home / "plugins/data/auto-workflow-checks-auto-workflow-local"
        assert not (data / "local_checks.json").exists()
        rpc = RPC(codex, env, cwd, time.monotonic() + 30, lambda _: None)
        try:
            rpc.initialize()
            hooks = rpc.call("hooks/list", {"cwds": [str(cwd)]})["data"][0]["hooks"]
            selected = [h for h in hooks if h.get("pluginId") == plugin]
            assert {h["eventName"] for h in selected} == {"preToolUse", "postToolUse", "postModelRequest"}
            with (home / "config.toml").open("a") as out:
                for hook in selected:
                    declaration, content = hook["currentHash"].split("/")
                    out.write(
                        f"\n[hooks.state.{json.dumps(hook['key'])}]\ntrusted_hash = {json.dumps(declaration)}\ntrusted_content_hash = {json.dumps(content)}\n"
                    )
        finally:
            rpc.close()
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
            rpc = RPC(codex, env, cwd, time.monotonic() + 60, events.append)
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
        assert (data / "lint.sqlite3").is_file(), [
            (e["params"]["run"].get("eventName"), e["params"]["run"].get("status"),
             e["params"]["run"].get("entries"))
            for e in events if e.get("method") == "hook/completed"
        ]
        with closing(sqlite3.connect((data / "lint.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            stats = db.execute(
                "SELECT count(*),sum(input_tokens),sum(cached_tokens),sum(output_tokens) "
                "FROM events WHERE kind='Usage'"
            ).fetchone()
            assert stats == (6, 600, 180, 30), stats
            outcomes = dict(db.execute("SELECT kind, count(*) FROM events GROUP BY kind"))
            for kind in ("EarlyLintFinding", "CommitLintFinding", "CommitLintClean"):
                assert outcomes.get(kind) == 1, outcomes
        executed = {
            e["params"]["item"]["id"]: e["params"]["item"]
            for e in events
            if e.get("method") == "item/completed" and e["params"]["item"].get("type") == "commandExecution"
        }
        assert set(executed) == {"call-1", "call-2", "call-4", "call-5"} and all(
            item["exitCode"] == 0 for item in executed.values()
        ), executed
        assert "[Auto Workflow Checks]" not in json.dumps(requests[0]["input"])
        assert "F401" not in json.dumps(requests[0]["input"]) and "F401" in json.dumps(
            requests[1]["input"]
        ), [
            e["params"]["item"]
            for e in events
            if e.get("method") == "item/completed" and e["params"]["item"].get("type") == "commandExecution"
        ]
        runs = [e["params"]["run"] for e in events if e.get("method") == "hook/completed"]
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
        print("PASS: automatic early F401, no premature guidance, staged block and successful retry")


if __name__ == "__main__":
    main()
