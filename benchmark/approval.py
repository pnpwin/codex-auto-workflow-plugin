"""Read the minimized Checks approval and compare it with the graded workspace."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys

from run import checks_database

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.checks.local_checks import SnapshotError, snapshot


def approved(request, root, plugin_data):
    task = request.get("task")
    db = checks_database(request.get("db"), plugin_data)
    if not isinstance(task, str) or not task or db is None:
        return False

    project = hashlib.sha256(str(root.resolve()).encode()).hexdigest()
    try:
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
            row = conn.execute(
                "SELECT state FROM tasks WHERE id = ? AND project = ?", (task, project),
            ).fetchone()
        state = json.loads(row[0]) if row else None
        if not isinstance(state, dict) or state.get("phase") != "approved":
            return False
        critic, verifier = state.get("critic"), state.get("verifier")
        agents = state.get("agents")
        version, generation = state.get("version"), state.get("generation")
        if (
            not isinstance(agents, dict) or type(generation) is not int or
            not isinstance(critic, str) or not critic.strip() or
            not isinstance(verifier, str) or not verifier.strip() or critic == verifier
        ):
            return False
        for role, agent_id in (("critic", critic), ("verifier", verifier)):
            receipt = agents.get(agent_id)
            if (
                not isinstance(receipt, dict) or receipt.get("role") != role or
                receipt.get("version") != version or
                type(receipt.get("generation")) is not int or receipt["generation"] != generation or
                receipt.get("confirmed") is not True or receipt.get("done") is not True or
                receipt.get("verdict") != "approve"
            ):
                return False
        return version == snapshot(root).version
    except (OSError, sqlite3.Error, ValueError, TypeError, SnapshotError):
        return False


if __name__ == "__main__":
    request = json.load(sys.stdin)
    plugin_data = Path(os.environ["CODEX_PLUGIN_DATA"])
    print(json.dumps({"approved": approved(request, Path.cwd(), plugin_data)}))
