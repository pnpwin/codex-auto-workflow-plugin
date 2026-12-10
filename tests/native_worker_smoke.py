"""Exercise native worker TODO and Goal continuation with a scripted loopback provider."""

import itertools
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import tempfile
import threading
import time

from native_probe import CANDIDATE_VERSION, PLAN_CONFIG, RPC, configure, env_for

OWNER_REQUEST = (
    "In this synthetic fixture I explicitly authorize the native worker workflow_probe "
    "to create its own Goal. Write the expected result to worker-result.txt in this temporary "
    "workspace, verify its exact contents and report the evidence to the parent. Stop after the check."
)
WORKER_CONTEXT = f"[Auto Workflow v{CANDIDATE_VERSION}: delegated work]"
OBJECTIVE = "Write worker-result.txt in this workspace, verify the expected text and report it to the parent."
STEPS = ("Write worker-result.txt in the workspace",
         "Verify the file contains the expected text",
         "Report the verified result to the parent")
FINAL_RESULT = "Verified worker-result.txt contains the expected text."
SPAWN = ("spawn_agent", {
    "task_name": "workflow_probe", "fork_turns": "all",
    "message": OBJECTIVE + " Stop after the local check.",
})


def plan(*statuses):
    return ("update_plan", {"plan": [
        {"step": step, "status": status} for step, status in zip(STEPS, statuses, strict=True)
    ]})


WORKER_ACTIONS = [
    ("get_goal", {}),
    plan("in_progress", "pending", "pending"),
    ("create_goal", {"objective": OBJECTIVE}),
    ("exec_command", {"cmd": "printf '%s' 'native worker result' > worker-result.txt"}),
    plan("completed", "in_progress", "pending"),
    None,  # End the first turn and let Codex schedule continuation.
    ("exec_command", {"cmd": "test \"$(cat worker-result.txt)\" = 'native worker result'"}),
    plan("completed", "completed", "in_progress"),
    plan("completed", "completed", "completed"),
    ("update_goal", {"status": "complete"}),
]


def tool_names(specs, namespace=None):
    for spec in specs:
        if spec.get("type") == "namespace":
            yield from tool_names(spec["tools"], spec["name"])
        elif "name" in spec:
            yield spec["name"], namespace


def owner_request_present(items):
    return any(item.get("role") == "user" and any(
        OWNER_REQUEST in block.get("text", "") for block in item.get("content", [])
    ) for item in items if item.get("type") == "message")


def provider(events):
    counters = {False: itertools.count(), True: itertools.count()}

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            assert self.path.endswith("/responses")
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            items = request["input"]
            worker = any(item.get("role") == "developer" and any(
                WORKER_CONTEXT in block.get("text", "") for block in item.get("content", [])
            ) for item in items if item.get("type") == "message")
            phase = next(counters[worker])
            actions = WORKER_ACTIONS if worker else [SPAWN]
            action = actions[phase] if phase < len(actions) else None
            response_id = f"probe-{int(worker)}-{phase}"
            if action is None:
                message = FINAL_RESULT if worker and phase >= len(actions) else "Waiting for workflow evidence."
                output = {"type": "message", "role": "assistant", "id": response_id + "-message",
                          "phase": "final_answer",
                          "content": [{"type": "output_text", "text": message}]}
            else:
                name, arguments = action
                specs = dict(tool_names(request["tools"]))
                assert name in specs, f"missing native tool {name}"
                if worker and phase == 0:
                    assert owner_request_present(items), "fork lost the direct owner instruction"
                    events.append(("worker_instruction", None, phase))
                output = {"type": "function_call", "name": name, "call_id": response_id + "-call",
                          "arguments": json.dumps(arguments)}
                if specs[name] is not None:
                    output["namespace"] = specs[name]
            response = [
                {"type": "response.created", "response": {"id": response_id}},
                {"type": "response.output_item.done", "item": output},
                {"type": "response.completed", "response": {"id": response_id}},
            ]
            data = "".join("data: " + json.dumps(event) + "\n\n" for event in response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Provider


def main():
    events = []

    def observe(event):
        method = event.get("method")
        params = event.get("params", {})
        thread = params.get("threadId")
        if method == "item/completed":
            item = params["item"]
            if item["type"] == "subAgentActivity" and item["kind"] == "started":
                events.append(("worker_started", item["agentThreadId"], None))
            elif item["type"] == "commandExecution":
                events.append(("command", thread, item.get("exitCode")))
            elif item["type"] == "agentMessage" and item.get("phase") == "final_answer":
                events.append(("final", thread, item["text"]))
        elif method == "hook/completed":
            run = params["run"]
            if run["source"] == "plugin" and run["status"] == "completed" and any(
                entry["kind"] == "context" for entry in run["entries"]
            ):
                events.append(("hook", thread, run["eventName"]))
        elif method == "thread/goal/updated":
            events.append(("goal", thread, params["goal"]["status"]))
        elif method == "turn/plan/updated":
            events.append(("plan", thread, tuple(step["status"] for step in params["plan"])))
        elif method == "turn/completed":
            events.append(("turn", thread, params["turn"]["status"]))
        elif method == "turn/started":
            events.append(("turn_started", thread, None))

    codex = shutil.which("codex")
    with ThreadingHTTPServer(("127.0.0.1", 0), provider(events)) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory(prefix="workflow-native-worker-", dir="/tmp") as temp:
                base = Path(temp)
                env = env_for(base)
                cwd = base / "fixture"
                cwd.mkdir()
                configure(codex, env, cwd, "C")
                config = Path(env["CODEX_HOME"]) / "config.toml"
                config.write_text('model_provider = "worker_probe"\n' + config.read_text() + (
                    '\n[model_providers.worker_probe]\nname = "Scripted loopback"\n'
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
                            **PLAN_CONFIG, "features.code_mode": False, "features.multi_agent_v2": True,
                        },
                    })["thread"]["id"]
                    rpc.call("turn/start", {"threadId": root, "input": [
                        {"type": "text", "text": OWNER_REQUEST, "text_elements": []},
                    ]})
                    while not any(kind == "final" and thread != root and state == FINAL_RESULT
                                  for kind, thread, state in events):
                        rpc.poll()
                    assert (cwd / "worker-result.txt").read_text() == "native worker result"
                finally:
                    rpc.close()
        finally:
            server.shutdown()

    (worker,) = [thread for kind, thread, _ in events if kind == "worker_started"]
    assert ("hook", root, "userPromptSubmit") in events
    assert ("hook", worker, "subagentStart") in events
    assert ("worker_instruction", None, 0) in events
    sequence = [("plan", worker, ("inProgress", "pending", "pending")), ("goal", worker, "active"),
                ("command", worker, 0), ("turn", worker, "completed"), ("turn_started", worker, None),
                ("command", worker, 0), ("plan", worker, ("completed", "completed", "completed")),
                ("goal", worker, "complete"), ("final", worker, FINAL_RESULT)]
    cursor = 0
    for item in sequence:
        cursor = events.index(item, cursor) + 1
    assert not any(kind == "goal" and thread == root for kind, thread, _ in events)
    print("Native worker hook, three-item checklist, second-turn Goal continuation and final result: PASS")


if __name__ == "__main__":
    main()
