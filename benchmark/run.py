"""Run paired Auto Workflow comparisons in disposable profiles and workspaces."""

import argparse
from contextlib import closing
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time


ARMS = {
    "A": {"checks": False, "early_linters": False},
    "B": {"checks": True, "early_linters": False},
    "C": {"checks": True, "early_linters": True},
}
TOKEN_FIELDS = ("input_tokens", "cached_tokens", "output_tokens")
GRADE_FIELDS = ("defects", "false_returns", "fixes", "human_ms")
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}\Z")
FIXTURE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")


def count(value):
    return value if type(value) is int and value >= 0 else None


def strict_sum(values):
    values = list(values)
    return sum(values) if all(value is not None for value in values) else None


def known_sum(values):
    observed = [value for value in values if value is not None]
    return sum(observed) if observed else None


def read_config(path):
    config = json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)
    if config["kind"] not in ("live", "synthetic"):
        raise ValueError("kind must be live or synthetic")
    for option in ("attempts", "repeats", "timeout_seconds"):
        if not count(config[option]):
            raise ValueError(f"{option} must be a positive integer")
    for role in ("adapter", "grader"):
        command = config[role]
        if not isinstance(command, list) or not command or not all(
            isinstance(part, str) and part for part in command
        ):
            raise ValueError(f"{role} must be an executable argument list")
        config[role] = [part.replace("{spec_dir}", str(path.parent)) for part in command]
    fixtures = config["fixtures"]
    if not isinstance(fixtures, list) or not fixtures:
        raise ValueError("at least one fixture is required")
    names = set()
    for fixture in fixtures:
        name = fixture["id"]
        if not FIXTURE_NAME.fullmatch(name) or name in names:
            raise ValueError("fixture IDs must be unique slugs")
        names.add(name)
        relative = Path(fixture["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("fixture paths must be relative to the specification")
        source = path.parent / relative
        if not source.resolve().is_relative_to(path.parent) or (
            not source.is_dir() or source.is_symlink()
        ):
            raise ValueError("fixture must be a local directory")
        for entry in source.rglob("*"):
            if entry.is_symlink() or not (entry.is_file() or entry.is_dir()):
                raise ValueError("fixture must contain only regular files and directories")
            if entry.name in {".git", ".codex", ".env", "auth.json"}:
                raise ValueError("fixture must contain task material only")
        fixture["source"] = source
    config["prices"] = {
        model: tuple(Decimal(str(prices[field])) for field in TOKEN_FIELDS)
        for model, prices in config.get("prices", {}).items()
    }
    for model, prices in config["prices"].items():
        if not MODEL_NAME.fullmatch(model) or any(
            not price.is_finite() or price < 0 for price in prices
        ):
            raise ValueError("model prices must be finite nonnegative numbers")
    currency = config.get("currency")
    if config["prices"] and (not isinstance(currency, str) or not FIXTURE_NAME.fullmatch(currency)):
        raise ValueError("prices require a currency label")
    return config


def isolated_environment(root, config_dir, executables):
    home = root / "home"
    for directory in (
        home / ".codex", root / "data", root / "tmp", root / "cache",
        root / "state", root / "config",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    return {
        "PATH": os.pathsep.join(executables),
        "HOME": str(home),
        "CODEX_HOME": str(home / ".codex"),
        "CODEX_PLUGIN_DATA": str(root / "data"),
        "TMPDIR": str(root / "tmp"),
        "XDG_DATA_HOME": str(root / "data"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "XDG_STATE_HOME": str(root / "state"),
        "XDG_CONFIG_HOME": str(root / "config"),
        "BENCHMARK_SPEC_DIR": str(config_dir),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def invoke(command, request, project, env, timeout):
    started = time.monotonic()
    with tempfile.TemporaryFile(dir=env["TMPDIR"]) as output:
        try:
            process = subprocess.Popen(
                command, cwd=project, env=env, start_new_session=True,
                stdin=subprocess.PIPE, stdout=output, stderr=subprocess.DEVNULL,
            )
        except OSError:
            return {}, "launch_error", round((time.monotonic() - started) * 1000)
        try:
            process.communicate(json.dumps(request).encode(), timeout=timeout)
            status = "ok" if process.returncode == 0 else "nonzero_exit"
        except subprocess.TimeoutExpired:
            status = "timeout"
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=6)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                pass
        finally:
            # Descendants in the process group must not survive the attempt.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        elapsed = round((time.monotonic() - started) * 1000)
        output.seek(0)
        raw = output.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        return {}, "invalid_reply" if status == "ok" else status, elapsed
    try:
        reply = json.loads(raw)
    except (ValueError, UnicodeError):
        reply = None
    if not isinstance(reply, dict):
        return {}, "invalid_reply" if status == "ok" else status, elapsed
    return reply, status, elapsed


def checks_database(location, plugin_data):
    if not isinstance(location, str) or Path(location).is_absolute():
        return None
    db = (plugin_data.parent / location).resolve()
    if not db.is_relative_to(plugin_data.parent) or not db.is_file():
        return None
    return db


def observations(reply, plugin_data):
    task_ids = reply.get("checks_task_ids")
    rows = reply.get("usage")
    if task_ids is None:
        return rows if isinstance(rows, list) else []
    if rows is not None or not isinstance(task_ids, list) or not task_ids or not all(
        isinstance(task_id, str) and task_id for task_id in task_ids
    ):
        return []
    db = checks_database(reply.get("checks_db", "data/checks.sqlite3"), plugin_data)
    if db is None:
        return []
    result = []
    try:
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            for task_id in sorted(set(task_ids)):
                received = conn.execute(
                    "SELECT task, agent, attempt, model, input_tokens, cached_tokens, "
                    "output_tokens, duration_ms, identified, status FROM usage WHERE task = ?", (task_id,),
                ).fetchall()
                if not received:
                    return []
                result.extend(dict(row) for row in received)
    except sqlite3.Error:
        return []
    return result


def normalized_usage(row):
    fields = ("task", "agent", "attempt")
    if not isinstance(row, dict) or not all(
        isinstance(row.get(field), str) and row[field] for field in fields
    ):
        return None
    if row.get("status") == "conflict":
        return tuple(row[field] for field in fields), None
    if row.get("identified", 1) != 1:
        return None
    model = row.get("model")
    tokens = {field: count(row.get(field)) for field in TOKEN_FIELDS}
    if tokens["input_tokens"] is not None and tokens["cached_tokens"] is not None:
        if tokens["cached_tokens"] > tokens["input_tokens"]:
            tokens["cached_tokens"] = None
    return tuple(row[field] for field in fields), {
        **tokens, "duration_ms": count(row.get("duration_ms")),
        "model": model if isinstance(model, str) and MODEL_NAME.fullmatch(model) else None,
    }


def record_usage(events, observations_, declared_complete):
    before = len(events)
    valid = True
    for row in observations_:
        event = normalized_usage(row)
        if event is None:
            valid = False
            continue
        key, value = event
        # A late conflict invalidates any earlier counters. Keep the key
        # empty so replaying a stale, clean snapshot cannot restore them.
        if value is None or (key in events and events[key] != value):
            events[key] = {}
            valid = False
        else:
            events[key] = value
    return declared_complete and valid and len(events) > before


def model_cost(event, prices):
    values = [event.get(field) for field in TOKEN_FIELDS]
    if any(value is None for value in values):
        return None
    model_prices = prices.get(event.get("model"))
    if model_prices is None:
        return None
    input_tokens, cached_tokens, output_tokens = values
    return sum(
        tokens * price for tokens, price in
        zip((input_tokens - cached_tokens, cached_tokens, output_tokens), model_prices)
    ) / 1_000_000


def run_trial(config, spec_dir, fixture, arm, repeat):
    with tempfile.TemporaryDirectory(prefix="awc-bench-", dir="/tmp") as directory:
        root = Path(directory).resolve()
        project = root / "project"
        shutil.copytree(fixture["source"], project)
        executables = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
        env = isolated_environment(root / "adapter", spec_dir, executables)
        grader_env = isolated_environment(root / "grader", spec_dir, executables)
        events = {}
        attempts = []
        complete = True
        accepted = False
        workflow_tasks = set()
        for number in range(1, config["attempts"] + 1):
            request = {
                "fixture": fixture["id"], "repeat": repeat, "attempt": number,
                "arm": arm, "kind": config["kind"], **ARMS[arm],
            }
            reply, status, elapsed = invoke(
                config["adapter"], request, project, env, config["timeout_seconds"],
            )
            # With persistent Checks snapshots, earlier keys may appear on every retry.
            observed = record_usage(
                events, observations(reply, Path(env["CODEX_PLUGIN_DATA"])),
                reply.get("usage_complete") is True,
            )
            complete = complete and observed
            completed = status == "ok" and reply.get("completed") is True
            # The grader only receives the fixture ID and reads the artifact in cwd.
            grade, grade_status, grader_ms = invoke(
                config["grader"], {"fixture": fixture["id"]}, project, grader_env,
                config["timeout_seconds"],
            )
            if grade_status == "ok" and type(grade.get("accepted")) is not bool:
                grade_status = "invalid_reply"
            if grade_status != "ok":
                grade = {}
            approval = "not_required"
            task = reply.get("workflow_task_id")
            if ARMS[arm]["checks"] and (config["kind"] == "live" or task is not None):
                approval = "unverified"
                if isinstance(task, str) and task:
                    new_task = task not in workflow_tasks
                    workflow_tasks.add(task)
                    if completed and new_task:
                        verified, status_, _ = invoke(
                            [sys.executable, str(Path(__file__).resolve().with_name("approval.py"))],
                            {"task": task, "db": reply.get("checks_db", "data/checks.sqlite3")},
                            project, env, config["timeout_seconds"],
                        )
                        if status_ == "ok" and verified.get("approved") is True:
                            approval = "verified"
            accepted = completed and approval != "unverified" and grade.get("accepted") is True
            attempts.append({
                "attempt": number, "adapter_status": status,
                "completed": completed,
                "grader_status": grade_status, "grader_accepted": grade.get("accepted"),
                "checks_approval": approval, "accepted": accepted,
                "elapsed_ms": elapsed, "grader_ms": grader_ms,
                **{field: count(grade.get(field)) for field in GRADE_FIELDS},
            })
            if accepted:
                break
    usage = {
        field: strict_sum(event.get(field) for event in events.values()) if complete else None
        for field in (*TOKEN_FIELDS, "duration_ms")
    }
    usage["observed_events"] = len(events)
    usage["observed_tokens"] = {
        field: known_sum(event.get(field) for event in events.values())
        for field in TOKEN_FIELDS
    }
    costs = [model_cost(event, config["prices"]) for event in events.values()]
    known_costs = [cost for cost in costs if cost is not None]
    known_cost = str(sum(known_costs)) if known_costs else None
    total_cost = strict_sum(costs) if complete else None
    return {
        "fixture": fixture["id"], "repeat": repeat, "arm": arm,
        "accepted": accepted, "attempts": attempts, "usage": usage,
        "cost": str(total_cost) if total_cost is not None else None,
        "known_cost_subtotal": known_cost,
    }


def summarize(trials):
    result = {}
    for arm in ARMS:
        group = [trial for trial in trials if trial["arm"] == arm]
        accepted = sum(trial["accepted"] for trial in group)
        attempts = [attempt for trial in group for attempt in trial["attempts"]]
        cost = strict_sum(
            None if trial["cost"] is None else Decimal(trial["cost"]) for trial in group
        )
        tokens = {
            field: strict_sum(trial["usage"][field] for trial in group)
            for field in TOKEN_FIELDS
        }
        uncached = None
        if tokens["input_tokens"] is not None and tokens["cached_tokens"] is not None:
            uncached = tokens["input_tokens"] - tokens["cached_tokens"]
        known_costs = [
            Decimal(trial["known_cost_subtotal"]) for trial in group
            if trial["known_cost_subtotal"] is not None
        ]
        result[arm] = {
            "trials": len(group), "accepted": accepted, "failed": len(group) - accepted,
            "attempts": len(attempts), "retries": len(attempts) - len(group),
            "rejected_by_grader": sum(
                attempt["completed"] and attempt["grader_accepted"] is False
                for attempt in attempts
            ),
            "unverified_checks": sum(attempt["checks_approval"] == "unverified" for attempt in attempts),
            "elapsed_ms": sum(attempt["elapsed_ms"] for attempt in attempts),
            "grader_ms": sum(attempt["grader_ms"] for attempt in attempts),
            **{
                field: strict_sum(attempt[field] for attempt in attempts)
                for field in GRADE_FIELDS
            },
            **tokens, "uncached_input_tokens": uncached,
            "observed_tokens": {
                field: known_sum(trial["usage"]["observed_tokens"][field] for trial in group)
                for field in TOKEN_FIELDS
            },
            "model_duration_ms": strict_sum(trial["usage"]["duration_ms"] for trial in group),
            "cost": str(cost) if cost is not None else None,
            "cost_per_accepted": str(cost / accepted) if cost is not None and accepted else None,
            "known_cost_subtotal": str(sum(known_costs)) if known_costs else None,
        }
    return result


def run(config, spec_dir):
    trials = []
    arms = tuple(ARMS)
    for repeat in range(1, config["repeats"] + 1):
        for index, fixture in enumerate(config["fixtures"]):
            first = (index + repeat - 1) % len(arms)
            for arm in (*arms[first:], *arms[:first]):
                trials.append(run_trial(config, spec_dir, fixture, arm, repeat))
    return {
        "schema": 1, "kind": config["kind"], "currency": config.get("currency"),
        "trials": trials, "summary": summarize(trials),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--allow-live", action="store_true", help="permit execution of a live spec")
    args = parser.parse_args()
    try:
        spec = args.spec.resolve(strict=True)
        config = read_config(spec)
        if config["kind"] == "live" and not args.allow_live:
            parser.error("live execution requires --allow-live")
        if args.out.exists():
            parser.error("report path already exists")
        report = run(config, spec.parent)
        with args.out.open("x", encoding="utf-8") as output:
            json.dump(report, output, indent=2)
            output.write("\n")
    except (KeyError, OSError, TypeError, ValueError, ArithmeticError):
        parser.error("could not read benchmark specification, run trials, or write new report")


if __name__ == "__main__":
    main()
