"""Verify comparison behavior with synthetic data and separate grading."""

from decimal import Decimal
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import os
import shutil
import sqlite3
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "benchmark" / "run.py"
DEMO = ROOT / "benchmark" / "demo" / "spec.json"


class BenchmarkTests(unittest.TestCase):
    def invoke(self, spec, report, *flags, env=None):
        return subprocess.run(
            [sys.executable, str(RUNNER), str(spec), "--out", str(report), *flags],
            capture_output=True, text=True, env=env, timeout=20,
        )

    def test_synthetic_comparison_counts_retries_cache_and_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.json"
            result = self.invoke(DEMO, report)
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(report.read_text())
        self.assertEqual(data["kind"], "synthetic")
        a, b, c = (data["summary"][arm] for arm in "ABC")
        self.assertEqual((a["accepted"], a["attempts"], a["retries"]), (1, 2, 1))
        self.assertEqual(a["rejected_by_grader"], 1)
        self.assertEqual(a["defects"], 1)
        self.assertEqual(a["input_tokens"], 200)
        self.assertEqual(a["cached_tokens"], 50)
        self.assertEqual(a["uncached_input_tokens"], 150)
        self.assertEqual(Decimal(a["cost_per_accepted"]), Decimal("0.00073"))
        self.assertEqual(b["accepted"], 1)
        self.assertEqual(b["input_tokens"], 100)
        self.assertEqual(Decimal(b["cost"]), Decimal("0.000365"))
        self.assertEqual(c["input_tokens"], 100)
        self.assertIsNone(c["cached_tokens"])
        self.assertEqual(c["observed_tokens"]["input_tokens"], 100)
        self.assertIsNone(c["observed_tokens"]["cached_tokens"])
        self.assertIsNone(c["cost_per_accepted"])
        self.assertIsNone(c["known_cost_subtotal"])
        self.assertIsNone(a["human_ms"])
        self.assertEqual(
            [trial["usage"]["observed_events"] for trial in data["trials"]], [2, 1, 1],
        )

    def test_sqlite_snapshot_retries_deduplicate_prior_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            demo = Path(directory) / "demo"
            shutil.copytree(DEMO.parent, demo)
            (demo / "grader.py").write_text('print("{\\"accepted\\": false}")\n', encoding="utf-8")
            report = Path(directory) / "report.json"
            result = self.invoke(demo / "spec.json", report)
            self.assertEqual(result.returncode, 0, result.stderr)
            arm = json.loads(report.read_text())["summary"]["B"]
        self.assertEqual((arm["accepted"], arm["failed"], arm["attempts"]), (0, 1, 2))
        self.assertEqual(arm["input_tokens"], 200)
        self.assertEqual(Decimal(arm["cost"]), Decimal("0.00073"))
        self.assertIsNone(arm["cost_per_accepted"])

    def test_conflicting_usage_is_excluded_and_cannot_be_restored(self):
        from benchmark.run import known_sum, model_cost, observations, record_usage, strict_sum
        from test_checks import workflow

        clean = {"task": "t", "agent": "a", "attempt": "1", "model": "m",
                 "input_tokens": 100, "cached_tokens": 20, "output_tokens": 10,
                 "duration_ms": 4}
        other = {**clean, "attempt": "2", "input_tokens": 50}
        conflict = {**clean, "status": "conflict"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "data").mkdir()
            with closing(sqlite3.connect(root / "data/checks.sqlite3")) as db:
                db.executescript(workflow.SCHEMA)
                db.executemany(
                    "INSERT INTO usage (task, agent, attempt, model, input_tokens, cached_tokens, "
                    "output_tokens, duration_ms, identified, status) VALUES "
                    "(:task, :agent, :attempt, :model, :input_tokens, :cached_tokens, "
                    ":output_tokens, :duration_ms, 1, :status)",
                    (conflict, {**other, "status": "completed"}),
                )
                db.commit()
            imported = observations({"checks_task_ids": ["t"]}, root / "plugin")
        self.assertEqual(len(imported), 2)
        for rows in (imported, [conflict, other]):
            events = {}
            self.assertFalse(record_usage(events, rows, True))
            self.assertIsNone(strict_sum(e.get("input_tokens") for e in events.values()))
            self.assertEqual(known_sum(e.get("input_tokens") for e in events.values()), 50)
            prices = {"m": (Decimal(1), Decimal(1), Decimal(1))}
            costs = [model_cost(e, prices) for e in events.values()]
            self.assertIsNone(strict_sum(costs))
            self.assertEqual(sum(c for c in costs if c is not None), Decimal("0.00006"))
        events = {}
        self.assertTrue(record_usage(events, [clean, other], True))
        self.assertFalse(record_usage(events, [conflict], True))
        self.assertFalse(record_usage(events, [clean], True))
        self.assertEqual(events[("t", "a", "1")], {})
        self.assertEqual(known_sum(e.get("input_tokens") for e in events.values()), 50)

    def test_isolation_and_failed_trials_count_in_cost_per_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            spec_dir = Path(directory)
            fixture = spec_dir / "fixture"
            fixture.mkdir()
            (fixture / "initial.txt").write_text("unchanged", encoding="utf-8")
            (spec_dir / "adapter.py").write_text(
                """import json, os, sys
from pathlib import Path
req = json.load(sys.stdin)
assert 'OPENAI_API_KEY' not in os.environ
home = Path(os.environ['HOME'])
assert Path(os.environ['CODEX_HOME']).parent == home
assert list(home.iterdir()) == [home / '.codex']
assert Path('initial.txt').read_text() == 'unchanged'
Path('artifact.txt').write_text(str(home))
print(json.dumps({
    'completed': True, 'usage_complete': True,
    'usage': [{
        'task': 'secret-transcript-marker', 'agent': 'worker', 'attempt': '1',
        'model': 'sample', 'input_tokens': 10, 'cached_tokens': 5, 'output_tokens': 1
    }]
}))
""", encoding="utf-8",
            )
            (spec_dir / "grader.py").write_text(
                """import json, os, sys
from pathlib import Path
req = json.load(sys.stdin)
assert list(req) == ['fixture']
assert Path('artifact.txt').read_text() != os.environ['HOME']
print(json.dumps({'accepted': req['fixture'] == 'accept'}))
""", encoding="utf-8",
            )
            spec = spec_dir / "spec.json"
            spec.write_text(json.dumps({
                "kind": "synthetic", "adapter": ["python3", "{spec_dir}/adapter.py"],
                "grader": ["python3", "{spec_dir}/grader.py"], "repeats": 1,
                "attempts": 1, "timeout_seconds": 5, "currency": "demo",
                "fixtures": [{"id": name, "path": "fixture"} for name in ("accept", "reject")],
                "prices": {"sample": {
                    "input_tokens": 1, "cached_tokens": 1, "output_tokens": 1,
                }},
            }), encoding="utf-8")
            report = spec_dir / "report.json"
            result = self.invoke(
                spec, report, env={**os.environ, "OPENAI_API_KEY": "synthetic-secret-marker"},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            raw = report.read_text()
            self.assertNotIn("secret-transcript-marker", raw)
            self.assertNotIn("synthetic-secret-marker", raw)
            self.assertEqual(list(fixture.iterdir()), [fixture / "initial.txt"])
            data = json.loads(raw)
        for arm in data["summary"].values():
            self.assertEqual((arm["accepted"], arm["failed"], arm["rejected_by_grader"]), (1, 1, 1))
            self.assertEqual(Decimal(arm["cost_per_accepted"]), Decimal("0.000022"))
        self.assertEqual([trial["arm"] for trial in data["trials"]], list("ABCBCA"))

    def test_approval_is_bound_to_distinct_reviews_project_and_version(self):
        from src.checks.local_checks import snapshot

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project = root / "project"
            data = root / "data"
            profile = root / "home"
            project.mkdir()
            data.mkdir()
            profile.mkdir()
            env = {
                "PATH": os.defpath, "HOME": str(profile), "CODEX_PLUGIN_DATA": str(data),
                "GIT_CONFIG_NOSYSTEM": "1", "PYTHONDONTWRITEBYTECODE": "1",
            }
            subprocess.run(["git", "init", "-q"], cwd=project, env=env, check=True, timeout=5)
            artifact = project / "counter.txt"
            artifact.write_text("1\n", encoding="utf-8")
            version = snapshot(project).version
            state = {
                "phase": "approved", "critic": "critic-id", "verifier": "verifier-id",
                "version": version, "generation": 2,
                "agents": {
                    f"{role}-id": {
                        "role": role, "version": version, "generation": 2,
                        "confirmed": True, "done": True, "verdict": "approve",
                    }
                    for role in ("critic", "verifier")
                },
            }
            request = json.dumps({"task": "test-task", "db": "data/checks.sqlite3"})
            repo_id = hashlib.sha256(str(project).encode()).hexdigest()

            def approved():
                result = subprocess.run(
                    [sys.executable, str(RUNNER.with_name("approval.py"))],
                    input=request, capture_output=True, text=True, cwd=project, env=env, timeout=5,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)["approved"]

            with closing(sqlite3.connect(data / "checks.sqlite3")) as db:
                db.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, project TEXT, state TEXT)")
                db.execute("INSERT INTO tasks VALUES (?, ?, ?)", ("test-task", repo_id, json.dumps(state)))
                db.commit()
                self.assertTrue(approved())
                artifact.write_text("2\n", encoding="utf-8")
                self.assertFalse(approved())
                artifact.write_text("1\n", encoding="utf-8")
                db.execute("UPDATE tasks SET project = ?", ("another-project",))
                db.commit()
                self.assertFalse(approved())
                db.execute("UPDATE tasks SET project = ?", (repo_id,))
                for key, invalid in (
                    ("role", "critic"), ("version", "older"), ("generation", 1),
                    ("confirmed", False), ("done", 1), ("verdict", "reject"),
                ):
                    with self.subTest(key=key):
                        damaged = deepcopy(state)
                        damaged["agents"]["verifier-id"][key] = invalid
                        db.execute("UPDATE tasks SET state = ?", (json.dumps(damaged),))
                        db.commit()
                        self.assertFalse(approved())
                del state["agents"]["critic-id"]
                db.execute("UPDATE tasks SET state = ?", (json.dumps(state),))
                db.commit()
                self.assertFalse(approved())

    def test_live_retry_cannot_reuse_workflow_task_approval(self):
        from benchmark.run import run_trial

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture_dir = root / "fixture"
            fixture_dir.mkdir()
            config = {
                "kind": "live", "attempts": 2, "timeout_seconds": 5,
                "adapter": ["adapter"], "grader": ["grader"], "prices": {},
            }
            fixture = {"id": "test", "source": fixture_dir}
            for retry_task in ("same-task", "fresh-task"):
                with self.subTest(retry_task=retry_task):
                    reply = {"completed": True, "workflow_task_id": "same-task"}
                    second = {**reply, "workflow_task_id": retry_task}
                    calls = [
                        (reply, "ok", 1), ({"accepted": False}, "ok", 1),
                        ({"approved": True}, "ok", 1), (second, "ok", 1),
                        ({"accepted": True}, "ok", 1), ({"approved": True}, "ok", 1),
                    ]
                    with patch("benchmark.run.invoke", side_effect=calls) as invoke_mock:
                        trial = run_trial(config, root, fixture, "B", 1)
                    self.assertTrue(trial["attempts"][1]["grader_accepted"])
                    self.assertEqual(trial["accepted"], retry_task == "fresh-task")
                    self.assertEqual(invoke_mock.call_count, 5 if retry_task == "same-task" else 6)

    def test_native_adapter_requires_local_endpoint_and_explicit_configuration(self):
        from benchmark.native_adapter import configure_model, read_settings

        with tempfile.TemporaryDirectory() as directory:
            spec_dir = Path(directory).resolve()
            project = spec_dir / "project"
            project.mkdir()
            (project / "prompt.txt").write_text("Inspect the fixture.", encoding="utf-8")
            settings = spec_dir / "native.json"
            config = {
                "provider": "http://127.0.0.1:8080/v1", "model": "local-model",
                "effort": "low", "prompt": "prompt.txt", "turn_timeout_seconds": 30,
                "codex": sys.executable, "ruff": sys.executable,
            }
            settings.write_text(json.dumps(config), encoding="utf-8")
            resolved = read_settings(settings, project)
            self.assertEqual(resolved["prompt"], "Inspect the fixture.")
            toml = spec_dir / "config.toml"
            toml.write_text('model = "test-default"\nmodel_reasoning_effort = "high"\n', encoding="utf-8")
            configure_model(toml, resolved)
            text = toml.read_text()
            self.assertIn('model = "local-model"', text)
            self.assertIn('model_reasoning_effort = "low"', text)
            self.assertIn('base_url = "http://127.0.0.1:8080/v1"', text)
            self.assertIn('requires_openai_auth = false', text)
            self.assertNotIn("test-default", text)
            for updates in (
                {"provider": "https://api.example.com/v1"},
                {"provider": "http://127.0.0.1:8000@evil.example/v1"},
                {"provider": "http://127.0.0.1:65536/v1"},
                {"provider": "http://localhost:8000/v1"},
                {"model": ""},
                {"effort": ""},
                {"prompt": "../native.json"},
            ):
                with self.subTest(updates=updates):
                    settings.write_text(json.dumps({**config, **updates}), encoding="utf-8")
                    with self.assertRaises((ValueError, KeyError)):
                        read_settings(settings, project)

    def test_live_requires_explicit_opt_in(self):
        with tempfile.TemporaryDirectory() as directory:
            spec_dir = Path(directory)
            (spec_dir / "fixture").mkdir()
            spec = spec_dir / "spec.json"
            config = json.loads(DEMO.read_text())
            config["kind"] = "live"
            spec.write_text(json.dumps(config), encoding="utf-8")
            report = spec_dir / "report.json"
            result = self.invoke(spec, report)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("requires --allow-live", result.stderr)
            self.assertFalse(report.exists())

    def test_rejects_symlink_fixture(self):
        with tempfile.TemporaryDirectory() as directory:
            spec_dir = Path(directory)
            fixture = spec_dir / "fixture"
            fixture.mkdir()
            (fixture / "outside").symlink_to(ROOT)
            spec = spec_dir / "spec.json"
            spec.write_text(DEMO.read_text(), encoding="utf-8")
            report = spec_dir / "report.json"
            result = self.invoke(spec, report)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(report.exists())


if __name__ == "__main__":
    unittest.main()
