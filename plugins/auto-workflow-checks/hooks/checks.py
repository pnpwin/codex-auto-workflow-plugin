"""Isolated entry point for the optional Checks command hooks."""
import json
import os
from pathlib import Path
import sys

# -I omits the script directory. Import only the installed sibling modules.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import workflow


def diagnostic(exc):
    # Never interpolate an exception message, type name, path or tool input.
    for kind, label in (
        (workflow.local_checks.NestedWorktree, "nested-worktree"),
        (workflow.local_checks.WorkspaceBusy, "workspace-changing"),
        (workflow.local_checks.SnapshotError, "snapshot-incomplete"),
        (workflow.local_checks.CheckError, "local-check"),
        (workflow.sqlite3.Error, "journal"),
        (OSError, "filesystem"),
        ((ValueError, KeyError, TypeError), "input-or-state"),
    ):
        if isinstance(exc, kind):
            return label
    return "internal"


def main():
    os.umask(0o077)
    event = {}
    try:
        # Never log input, errors, commands, transcripts or tool output.
        raw = sys.stdin.buffer.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError
        event = json.loads(raw)
        if not isinstance(event, dict):
            raise ValueError
        data = Path(os.environ["PLUGIN_DATA"])
        if not data.is_absolute() or data.is_symlink():
            raise ValueError
        data.mkdir(mode=0o700, parents=True, exist_ok=True)
        return workflow.handle(event, data)
    except Exception as exc:
        code = diagnostic(exc)
        reason = (f"Checks unavailable or incomplete [{code}]. Do not claim approval or push. "
                  "Check the project and plugin data.")
        if code in ("nested-worktree", "workspace-changing"):
            reason += " " + workflow.workspace_reason(code)
        if isinstance(event, dict) and event.get("hook_event_name") == "PreToolUse":
            return workflow.deny(reason)
        if isinstance(event, dict) and event.get("hook_event_name") == "Stop":
            return {"continue": False, "stopReason": reason, "systemMessage": reason}
        if not isinstance(event, dict) or not event.get("hook_event_name"):
            print(reason, file=sys.stderr)
            raise SystemExit(2)
        return {"systemMessage": reason}


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=True))
