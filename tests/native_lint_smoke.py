"""Verify edit feedback delivered to the next Codex request, without a model bill."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import shutil
import tempfile
from unittest.mock import patch

import native_commit_smoke as smoke
from native_checks_smoke import CHECKS, MARKETPLACE, install_checks
from native_probe import configure, env_for, ROOT


def exercise(codex, ruff, arm):
    with tempfile.TemporaryDirectory(prefix="checks-edit-") as directory:
        base = Path(directory).resolve()
        env = env_for(base)
        env.update(
            PYTHONNOUSERSITE="1", GIT_CONFIG_GLOBAL="/dev/null",
            GIT_CEILING_DIRECTORIES=str(base), HTTP_PROXY="http://127.0.0.1:1",
            HTTPS_PROXY="http://127.0.0.1:1", ALL_PROXY="http://127.0.0.1:1",
            NO_PROXY="127.0.0.1",
        )
        cwd, git_dir = base / "fixture", base / "git-data"
        head = smoke.prepare(cwd, git_dir, env, ruff, invalid_index=False)
        fixture = cwd / smoke.FIXTURE
        fixture.write_text(smoke.CLEAN)
        configure(codex, env, cwd, "C")  # Always install the same Goals edition.
        installed = None
        if arm != "A":
            installed = install_checks(codex, env, cwd)
            data = Path(env["CODEX_HOME"]) / "plugins" / "data" / f"{CHECKS}-{MARKETPLACE}"
            data.mkdir(parents=True, exist_ok=True)
            (data / "local_checks.json").write_text(json.dumps({
                "projects": {str(cwd): {"ruff": str(ruff), "review": "off", "early": arm == "C"}},
            }))
        records = []
        original = smoke.provider

        def observe(work, requests, errors):
            records.append(requests)
            return original(work, requests, errors)

        command = r"printf 'import os\nvalue = 1\n' > sample.py"
        with patch.object(smoke, "COMMIT", command), patch.object(smoke, "provider", observe):
            hooks, commands, _ = smoke.run_turn(codex, cwd, git_dir, env)
        assert len(commands) == 1 and commands[0]["exitCode"] == 0, [
            (c.get("status"), c.get("exitCode")) for c in commands
        ]
        assert fixture.read_text() == smoke.INVALID
        assert smoke.git(cwd, env, "rev-parse", "HEAD") == head
        assert smoke.git(cwd, env, "show", ":sample.py") == smoke.CLEAN
        assert not (git_dir / "native-commit-canary").exists()
        goals = [h for h in hooks if h["eventName"] == "userPromptSubmit"
                 and "auto-workflow-goals" in h["sourcePath"]]
        assert len(goals) == 1 and goals[0]["status"] == "completed", [
            (h["eventName"], h["status"]) for h in hooks
        ]
        post = [h for h in hooks if h["eventName"] == "postToolUse" and h["sourcePath"] == installed]
        assert len(post) == int(arm != "A")
        assert all(h["status"] == "completed" for h in post)
        assert len(records) == 1 and len(records[0]) == 2
        initial, following = [json.dumps(req["input"]) for req in records[0]]
        delivered = "F401" in following
        proof = {
            "arm": arm, "goals": len(goals), "checks_post": len(post), "shell_exit": commands[0]["exitCode"],
            "hook_f401": "F401" in json.dumps(post), "next_request_f401": delivered,
            "changed_disk": True, "head_and_index_unchanged": True, "provider": "scripted_loopback",
            "hook_digest": sha256((ROOT / "plugins" / CHECKS / "hooks/early_lint.py").read_bytes()).hexdigest(),
        }
        print(json.dumps(proof, sort_keys=True), flush=True)
        assert "F401" not in initial and delivered == (arm == "C"), proof
        assert "[Auto Workflow Checks]" not in initial, proof


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ruff", type=Path, required=True)
    args = parser.parse_args()
    client = shutil.which("codex")
    assert client
    for name in "ABC":
        exercise(client, args.ruff.resolve(strict=True), name)
