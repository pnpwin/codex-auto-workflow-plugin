"""Run one native Codex trial attempt against an explicit local Responses provider."""

import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from native_checks_smoke import CHECKS, MARKETPLACE, install_checks
import native_probe


def read_settings(path, project):
    settings = json.loads(path.read_text(encoding="utf-8"))
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1", settings["provider"])
    if match is None or int(match[1]) > 65535:
        raise ValueError("provider must be a literal IPv4 loopback Responses URL")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}", settings["model"]):
        raise ValueError("an explicit model identifier is required")
    if settings["effort"] not in ("none", "minimal", "low", "medium", "high", "xhigh"):
        raise ValueError("an explicit reasoning effort is required")
    timeout = settings["turn_timeout_seconds"]
    if type(timeout) is not int or timeout < 1:
        raise ValueError("turn timeout must be a positive integer")
    for option in ("codex", "ruff", "ruff_config"):
        if option == "ruff_config" and option not in settings:
            continue
        executable = Path(settings[option])
        if not executable.is_absolute() or not executable.is_file():
            raise ValueError("tool and configuration paths must be existing absolute files")
        if option != "ruff_config" and not os.access(executable, os.X_OK):
            raise ValueError("tool must be executable")
    prompt = (project / settings["prompt"]).resolve(strict=True)
    if Path(settings["prompt"]).is_absolute() or not prompt.is_relative_to(project):
        raise ValueError("prompt must be relative to the fixture and inside it")
    settings["prompt"] = prompt.read_text(encoding="utf-8")
    return settings


def runner_envelope(project):
    base = project.parent
    profile = Path(os.environ["CODEX_HOME"])
    data = Path(os.environ["CODEX_PLUGIN_DATA"])
    if (
        not base.name.startswith("awc-bench-") or
        project != base / "project" or profile.resolve() != base / "adapter" / "home" / ".codex" or
        data.resolve() != base / "adapter" / "data"
    ):
        raise ValueError("native adapter requires the runner's disposable workspace and profile")
    return profile


def configure_model(config, settings):
    first, second, *prior_config = config.read_text(encoding="utf-8").splitlines(keepends=True)
    if not first.startswith("model = ") or not second.startswith("model_reasoning_effort = "):
        raise ValueError("unexpected disposable config layout")
    model = json.dumps(settings["model"])
    effort = json.dumps(settings["effort"])
    provider = json.dumps(settings["provider"])
    config.write_text(
        f'model = {model}\nmodel_reasoning_effort = {effort}\n'
        'model_provider = "benchmark_loopback"\n' + "".join(prior_config) +
        '\n[model_providers.benchmark_loopback]\nname = "Benchmark loopback"\n'
        f'base_url = {provider}\nwire_api = "responses"\nrequires_openai_auth = false\n'
        'request_max_retries = 0\nstream_max_retries = 0\n',
        encoding="utf-8",
    )


def run_attempt(request, settings, project):
    profile = runner_envelope(project)
    arm, attempt = request["arm"], request["attempt"]
    if arm not in ("A", "B", "C") or type(attempt) is not int or attempt < 1:
        raise ValueError("invalid arm or attempt")
    attempt_root = profile.parent.parent / f"native-attempt-{attempt}"
    attempt_root.mkdir(mode=0o700)
    env = native_probe.env_for(attempt_root)
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    codex = settings["codex"]
    subprocess.run(
        ["git", "init", "-q", "--template="], cwd=project, env=env, check=True, timeout=5,
    )
    native_probe.configure(codex, env, project, "C")
    native_home = Path(env["CODEX_HOME"])
    configure_model(native_home / "config.toml", settings)

    plugin_data = native_home / "plugins" / "data" / f"{CHECKS}-{MARKETPLACE}"
    if arm != "A":
        install_checks(codex, env, project)
    if arm == "C":
        plugin_data.mkdir(parents=True, exist_ok=True)
        project_settings = {"ruff": settings["ruff"]}
        if "ruff_config" in settings:
            project_settings["config"] = settings["ruff_config"]
        (plugin_data / "local_checks.json").write_text(
            json.dumps({"projects": {str(project): project_settings}}), encoding="utf-8",
        )

    root, turn, completed = None, None, {}
    usage = {}

    def observe(event):
        params = event.get("params", {})
        thread = params.get("threadId")
        if event.get("method") == "thread/tokenUsage/updated" and thread:
            totals = params.get("tokenUsage", {}).get("total")
            if isinstance(totals, dict):
                usage[thread] = totals
        if event.get("method") == "turn/completed" and thread == root:
            outcome = params["turn"]
            completed[outcome["id"]] = outcome["status"]

    rpc = native_probe.RPC(codex, env, project, time.monotonic() + settings["turn_timeout_seconds"], observe)
    try:
        rpc.initialize()
        root = rpc.call("thread/start", {
            "cwd": str(project), "model": settings["model"], "sandbox": "workspace-write",
            "approvalPolicy": "on-request", "config": {
                "features.code_mode": False, "features.multi_agent_v2": True,
            },
        })["thread"]["id"]
        turn = rpc.call("turn/start", {"threadId": root, "input": [
            {"type": "text", "text": settings["prompt"], "text_elements": []},
        ]})["turn"]["id"]
        while turn not in completed:
            rpc.poll()
    finally:
        rpc.close()

    # These are observed per-thread totals. The local provider's model and the
    # completeness of native notifications cannot be inferred from the request.
    reply = {
        "completed": completed.get(turn) == "completed", "usage_complete": False,
        "usage": [
            {
                "task": root, "agent": thread, "attempt": str(attempt),
                "input_tokens": metrics.get("inputTokens"),
                "cached_tokens": metrics.get("cachedInputTokens"),
                "output_tokens": metrics.get("outputTokens"),
            }
            for thread, metrics in usage.items()
        ],
    }
    db = plugin_data / "checks.sqlite3"
    if arm != "A" and db.is_file():
        project_id = sha256(str(project).encode()).hexdigest()
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
            tasks = [row[0] for row in conn.execute(
                "SELECT id FROM tasks WHERE project = ?", (project_id,),
            )]
        reply["checks_db"] = str(db.relative_to(profile.parent.parent))
        if len(tasks) == 1:
            reply["workflow_task_id"] = tasks[0]
    return reply


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("settings", type=Path)
    args = parser.parse_args()
    project = Path.cwd().resolve()
    try:
        runner_envelope(project)
        settings = read_settings(args.settings, project)
        request = json.load(sys.stdin)

        def stop(_signal, _frame):
            raise SystemExit(2)

        signal.signal(signal.SIGTERM, stop)
        print(json.dumps(run_attempt(request, settings, project)))
    except (
        native_probe.Refused, OSError, AssertionError, KeyError, TypeError, ValueError,
        sqlite3.Error, subprocess.SubprocessError,
    ):
        parser.exit(2, "native loopback attempt could not complete\n")


if __name__ == "__main__":
    main()
