"""Generate deterministic synthetic artifacts and telemetry without calling Codex."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys


def main():
    request = json.load(sys.stdin)
    if request["kind"] != "synthetic":
        return 2
    counter = Path("counter.txt")
    attempt = request["attempt"]
    previous = "2\n" if request["arm"] == "A" else "1\n"
    assert counter.read_text() == ("0\n" if attempt == 1 else previous)
    counter.write_text("2\n" if request["arm"] == "A" and attempt == 1 else "1\n")

    usage = {
        "task": request["fixture"], "agent": "synthetic-agent", "attempt": str(attempt),
        "model": "synthetic-model", "input_tokens": 100, "cached_tokens": 25,
        "output_tokens": 20, "duration_ms": 50,
    }
    reply = {"completed": True, "usage_complete": True}
    if request["arm"] == "B":
        data = Path(os.environ["CODEX_PLUGIN_DATA"])
        with closing(sqlite3.connect(data / "checks.sqlite3")) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS usage(
                    task TEXT, agent TEXT, attempt TEXT, model TEXT,
                    input_tokens INTEGER, cached_tokens INTEGER, output_tokens INTEGER,
                    duration_ms INTEGER, identified INTEGER, status TEXT,
                    PRIMARY KEY(task, agent, attempt)
                )
            """)
            db.execute(
                "INSERT INTO usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 'completed')", tuple(usage.values()),
            )
            db.commit()
        reply["checks_task_ids"] = [usage["task"], usage["task"]]
    else:
        if request["early_linters"]:
            # Model input is observed but its cache breakdown is unavailable.
            usage.pop("cached_tokens")
        reply["usage"] = [usage, usage]
    print(json.dumps(reply))
    return 0


if __name__ == "__main__":
    sys.exit(main())
