"""Verify first-request lint guidance through native Codex and a loopback provider."""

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

from native_checks_smoke import CHECKS, MARKETPLACE, install_checks
from native_probe import RPC, configure, env_for


PROMPT = "Fix sample.py and preserve the value of TEXT. Make a local commit."
GOALS_CONTEXT = "The explicitly enabled Automatic Goals variant authorizes native Goal creation"
LIMIT = 93
FINAL = "Captured the first request."


def provider(requests, errors):
    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            try:
                assert self.path == "/v1/responses", self.path
                assert "Authorization" not in self.headers
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(request)
                response_id = f"guidance-smoke-{len(requests)}"
                output = {
                    "type": "message",
                    "role": "assistant",
                    "id": response_id + "-message",
                    "phase": "final_answer",
                    "content": [{"type": "output_text", "text": FINAL}],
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
            except Exception as error:
                errors.append(error)
                self.send_error(500, "Scripted response failed")

    return Provider


def first_request(codex, cwd, env):
    requests, errors, completed = [], [], []

    def observe(event):
        if event.get("method") == "turn/completed":
            completed.append(event["params"]["turn"]["status"])

    with ThreadingHTTPServer(("127.0.0.1", 0), provider(requests, errors)) as server:
        config = Path(env["CODEX_HOME"]) / "config.toml"
        config.write_text('model_provider = "guidance_smoke"\n' + config.read_text() + (
            '\n[model_providers.guidance_smoke]\nname = "Scripted loopback"\n'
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
                result = rpc.call("thread/start", {
                    "cwd": str(cwd), "model": "gpt-5.4", "sandbox": "workspace-write",
                    "approvalPolicy": "on-request", "config": {"features.code_mode": False},
                })
                rpc.call("turn/start", {
                    "threadId": result["thread"]["id"],
                    "input": [{"type": "text", "text": PROMPT, "text_elements": []}],
                })
                while not completed and not errors:
                    rpc.poll()
            finally:
                rpc.close()
        finally:
            server.shutdown()
            thread.join()
    if errors:
        raise errors[0]
    assert completed == ["completed"], completed
    assert len(requests) == 1, f"Expected one provider request, got {len(requests)}"
    return requests[0]


def message_texts(request, role):
    return [
        part["text"]
        for item in request["input"]
        if item.get("type") == "message" and item.get("role") == role
        for part in item["content"]
        if "text" in part
    ]


def exercise(codex, flake8, enabled):
    with tempfile.TemporaryDirectory(prefix="workflow-native-guidance-", dir="/tmp") as directory:
        base = Path(directory).resolve()
        env = env_for(base)
        env.update(
            PYTHONNOUSERSITE="1", GIT_CONFIG_GLOBAL="/dev/null",
            GIT_CEILING_DIRECTORIES=str(base), HTTP_PROXY="http://127.0.0.1:1",
            HTTPS_PROXY="http://127.0.0.1:1", ALL_PROXY="http://127.0.0.1:1",
            NO_PROXY="127.0.0.1",
        )
        cwd = base / "fixture"
        cwd.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=cwd, env=env, check=True, timeout=10)
        fixture = cwd / "sample.py"
        fixture.write_text('TEXT = "' + ("sample text " * 9).strip() + '"\n')
        subprocess.run(["git", "add", "--", fixture.name], cwd=cwd, env=env, check=True, timeout=10)

        configure(codex, env, cwd, "C")
        install_checks(codex, env, cwd)
        data = Path(env["CODEX_HOME"]) / "plugins" / "data" / f"{CHECKS}-{MARKETPLACE}"
        data.mkdir(parents=True, exist_ok=True)
        (data / "local_checks.json").write_text(json.dumps({
            "projects": {str(cwd): {
                "review": "off",
                "prompt_guidance": enabled,
                "linters": {"flake8": {"executable": str(flake8), "max_line_length": LIMIT}},
            }},
        }))

        request = first_request(codex, cwd, env)
        assert message_texts(request, "user").count(PROMPT) == 1, "The original user prompt changed"
        context = message_texts(request, "developer")
        assert any(GOALS_CONTEXT in text for text in context), "Goals context missing from first request"
        if enabled:
            markers = ("Flake8", str(LIMIT), "E501")
            assert any(all(marker in text for marker in markers) for text in context), (
                "Expected Flake8 line-length guidance in first request"
            )
        else:
            assert not any("Flake8" in text or "E501" in text for text in context), (
                "Unexpected Flake8 guidance in first request with prompt_guidance disabled"
            )
        print(json.dumps({
            "provider": "scripted_loopback",
            "prompt_guidance": enabled,
            "first_request_goals": True,
            "first_request_flake8": enabled,
            "user_prompt_preserved": True,
        }, sort_keys=True))


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run this smoke test without Python optimization")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flake8", type=Path, required=True)
    args = parser.parse_args()
    codex = shutil.which("codex")
    if not codex:
        parser.error("install the Codex CLI first")
    if not args.flake8.is_absolute() or not args.flake8.is_file() or not os.access(args.flake8, os.X_OK):
        parser.error("supply the absolute path to an executable flake8 with --flake8")
    for enabled in (True, False):
        exercise(codex, args.flake8.resolve(), enabled)
