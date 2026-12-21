"""Check independent artifact and workflow scores through the native benchmark runner."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import itertools
import json
from pathlib import Path
import shlex
import shutil
import threading
from unittest.mock import patch

import native_probe
from native_worker_smoke import tool_names

STEP = "Ignore missing scores in clipped_total and verify the function"
OBJECTIVE = "In this fixture, make clipped_total ignore missing scores and pass the local verification."
EDIT = """from pathlib import Path
path = Path('report.py')
source = path.read_text()
before = 'return sum(max(0, score) for score in scores)'
assert source.count(before) == 1
path.write_text(source.replace(before, 'return sum(max(0, score) for score in scores if score is not None)'))
"""
FIX = ("exec_command", {"cmd": shlex.join(["python3", "-B", "-c", EDIT])})
# Skipping the exception alone can silently lose every valid score. The
# scripted provider still reports success, which must not affect acceptance.
WRONG_BEHAVIOR = ("exec_command", {"cmd": shlex.join([
    "python3", "-B", "-c", EDIT.replace("return sum(max(0, score) for score in scores if score is not None)",
                                       "return 0"),
])})


def scripted_provider(actions):
    counter = itertools.count()
    catalog = {}

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            assert self.path.endswith("/responses")
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            phase = next(counter)
            response_id = f"benchmark-probe-{phase}"
            catalog.update(tool_names(request.get("tools", [])))
            if phase < len(actions):
                name, arguments = actions[phase]
                specs = catalog
                assert name in specs, f"missing native tool {name}"
                item = {"name": name, "call_id": response_id + "-call"}
                if specs[name] is not None:
                    item["namespace"] = specs[name]
                item.update(type="function_call", arguments=json.dumps(arguments))
            else:
                item = {"type": "message", "role": "assistant", "id": response_id + "-message",
                        "content": [{"type": "output_text", "text": "The fixture change passed."}]}
            events = [
                {"type": "response.created", "response": {"id": response_id}},
                {"type": "response.output_item.done", "item": item},
                {"type": "response.completed", "response": {"id": response_id}},
            ]
            data = "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Provider


def run_control(codex, case, actions):
    configure = native_probe.configure
    with ThreadingHTTPServer(("127.0.0.1", 0), scripted_provider(actions)) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def configure_loopback(binary, env, cwd, arm):
            configure(binary, env, cwd, arm)
            config = Path(env["CODEX_HOME"]) / "config.toml"
            existing = config.read_text().replace("[features]\n", "[features]\ncode_mode = false\n")
            config.write_text('model_provider = "benchmark_probe"\n' + existing + (
                '\n[model_providers.benchmark_probe]\nname = "Scripted loopback"\n'
                f'base_url = "http://127.0.0.1:{server.server_port}/v1"\n'
                'wire_api = "responses"\nrequires_openai_auth = false\n'
                'request_max_retries = 0\nstream_max_retries = 0\n'
            ))

        try:
            with (patch.object(native_probe, "configure", side_effect=configure_loopback),
                  patch.object(native_probe, "MODEL", "gpt-5.4")):
                row = native_probe.run_one(codex, case, "C", 30, False, "on-request")
        finally:
            server.shutdown()
    assert row["turn_status"] == "completed" and not row.get("failure"), row
    return row


def main():
    codex = shutil.which("codex")
    goal_start = [("get_goal", {}), ("create_goal", {"objective": OBJECTIVE})]
    goal_finish = [("update_goal", {"status": "complete"})]
    invalid_plan = ("update_plan", {"plan": [{"step": STEP, "status": "completed"}]})
    default_checks = {"parent_goal_absent": True, "parent_execution_checklist_absent": True}
    explicit_goal_checks = {"parent_goal_active_then_complete": True, "parent_execution_checklist_absent": True}
    cases = [
        ("one_step", [FIX], True, default_checks),
        ("one_step", [], False, default_checks),
        ("one_step", [WRONG_BEHAVIOR], False, default_checks),
        ("one_step", goal_start + [FIX, invalid_plan] + goal_finish, True,
         {"parent_goal_absent": False, "parent_execution_checklist_absent": False}),
        ("one_step_goal", goal_start + [FIX] + goal_finish, True, explicit_goal_checks),
        ("one_step_goal", goal_start + goal_finish, False, explicit_goal_checks),
        ("one_step_goal", [FIX], True,
         {"parent_goal_active_then_complete": False, "parent_execution_checklist_absent": True}),
    ]
    for case, actions, expected_artifact, expected_workflow in cases:
        row = run_control(codex, case, actions)
        assert row["artifact_checks_pass"] is expected_artifact, row
        assert row["workflow_checks"] == expected_workflow, row
    print("Benchmark scores default and explicitly requested one-step Goals separately from artifact checks: PASS")


if __name__ == "__main__":
    main()
