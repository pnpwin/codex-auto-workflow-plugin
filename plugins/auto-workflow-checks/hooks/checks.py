"""Local lint hooks. Never grant permissions or execute a command supplied by the model."""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time

# -I omits the script directory. Import only the installed sibling modules.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import commit_lint
import early_lint
import local_checks as local


def digest(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def git_scope(cwd):
    """Stop at the nearest worktree, including a linked one. Do not list HOME."""
    home = Path.home().resolve()
    for path in (cwd, *cwd.parents):
        if path == home or path == path.parent:
            break
        if os.path.lexists(path / ".git"):
            return path
    return None


def deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
            "permissionDecision": "deny", "permissionDecisionReason": reason}}


def feedback(message):
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": message}}


def _private_data(data, cwd):
    info = data.stat()
    if (not data.is_absolute() or data.is_symlink() or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or not stat.S_ISDIR(info.st_mode)):
        raise ValueError("untrusted data")
    location = data.resolve()
    tree = git_scope(cwd)
    if cwd.is_relative_to(location) or tree and location.is_relative_to(tree):
        raise ValueError("overlapping plugin data")
    settings = local.read_scope(data)
    if any(str(p) in settings["projects"] for p in (location, *location.parents)):
        raise ValueError("plugin data under project")
    return settings


@contextmanager
def journal(data):
    """No connection or write lock spans the execution of a linter."""
    file = data / "lint.sqlite3"
    fd = os.open(file, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise ValueError("unsafe journal")
    finally:
        os.close(fd)
    with closing(sqlite3.connect(file, timeout=1)) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS pending (
                stamp TEXT PRIMARY KEY, created INTEGER, hashes TEXT);
            CREATE TABLE IF NOT EXISTS events (
                stamp TEXT PRIMARY KEY, session TEXT, turn TEXT, kind TEXT, created INTEGER,
                model TEXT, input_tokens INTEGER, cached_tokens INTEGER, output_tokens INTEGER);
        """)
        with db:
            yield db


def _count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def record(data, event, kind):
    """Store only hashed identities, coarse outcomes and observed token counters."""
    if not all(isinstance(event.get(k), str) and event[k].strip() for k in ("session_id", "turn_id")):
        return
    session = hashlib.sha256(event["session_id"].encode()).hexdigest()
    turn = digest(session, event["turn_id"], event["cwd"])
    agent = event.get("agent_id") or event.get("thread_id") or event["session_id"]
    attempt = event.get("tool_use_id")
    counts = (None,) * 4
    if kind == "Usage":
        attempt = event.get("request_id") or event.get("response_id")
        usage = event.get("token_usage")
        usage = usage if isinstance(usage, dict) else {}
        inputs = _count(usage.get("input_tokens"))
        cached = _count(usage.get("cached_input_tokens"))
        if inputs is None or cached is not None and cached > inputs:
            cached = None
        model = event.get("model")
        if not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,80}", model):
            model = None
        if not attempt:
            kind = "UsageUnknown"
        else:
            counts = (model, inputs, cached, _count(usage.get("output_tokens")))
    elif not attempt:
        return
    stamp = digest(turn, agent, event["hook_event_name"], attempt, event.get("attempt_number"),
                   event.get("tool_input") if not kind.startswith("Usage") else None)
    try:
        with journal(data) as db:
            added = db.execute("INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?,?,?)",
                               (stamp, session, turn, kind, int(time.time()), *counts))
            if kind == "Usage" and not added.rowcount:
                # A replay is free. Contradictory observations cannot support a token total.
                prior = db.execute("SELECT model,input_tokens,cached_tokens,output_tokens "
                                   "FROM events WHERE stamp=?", (stamp,)).fetchone()
                if prior != counts:
                    db.execute("UPDATE events SET kind='UsageConflict', model=NULL, "
                               "input_tokens=NULL, cached_tokens=NULL, output_tokens=NULL WHERE stamp=?",
                               (stamp,))
    except (OSError, sqlite3.Error, ValueError):
        # A broken journal must never erase a refusal, or invent a lint finding.
        return


def edit_intent(event):
    tool = event.get("tool_name")
    if tool in {"apply_patch", "Edit", "Write", "MultiEdit"}:
        return True
    args = event.get("tool_input")
    if tool not in {"Bash", "exec_command"} or not isinstance(args, dict):
        return False
    command = args.get("command", args.get("cmd"))
    return isinstance(command, str) and bool(re.search(
        r"(?:^|[;&|]\s*)(?:touch|mkdir|mv|cp|tee|rm|apply_patch)\s"
        r"|(?:^|\s)sed\s+-i|\.(?:write_text|write_bytes)\s*\("
        r"|(?:^|\s)>{1,2}\s*(?![&/\s])[^\s]+", command))


def completed(event):
    response = event.get("tool_response")
    if isinstance(response, dict) and (response.get("session_id") is not None
                                      or response.get("status") in ("running", "pending", "queued", "started", "in_progress")
                                      or response.get("exit_code") not in (0, None)):
        return False
    return (event.get("success", True) is True and not event.get("interrupted")
            and event.get("status") in (None, "completed", "ok", "success", "succeeded"))


def edit(event, root, cwd, git, data, project, projects):
    if not all(event.get(k) for k in ("session_id", "turn_id", "tool_use_id")):
        return {}
    key = digest(str(root), str(cwd), event["session_id"], event["turn_id"],
                 event.get("agent_id"), event.get("thread_id"), event["tool_use_id"],
                 event["tool_name"], event.get("tool_input"))
    if event["hook_event_name"] == "PreToolUse":
        try:
            files = early_lint.capture(root, cwd, git, event, project, projects)
            hashes = early_lint.fingerprints(files)
        except (local.CheckError, local.SnapshotError, OSError, ValueError):
            # Report a failed baseline only if the corresponding edit completes.
            hashes = None
        with journal(data) as db:
            now = int(time.time())
            db.execute("DELETE FROM pending WHERE created < ?", (now - 86400,))
            db.execute("INSERT OR IGNORE INTO pending VALUES (?,?,?)", (key, now, json.dumps(hashes)))
        return {}
    with journal(data) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT hashes FROM pending WHERE stamp=? AND created>=?",
                         (key, int(time.time()) - 86400)).fetchone()
        if not row or row[0] is None:
            return {}
        # A tombstone prevents redelivery of the same pair within the expiry window.
        db.execute("UPDATE pending SET hashes=NULL WHERE stamp=?", (key,))
    if not completed(event):
        return {}
    previous = json.loads(row[0])
    if previous is None:
        raise local.CheckError("Early baseline unavailable")
    files = early_lint.capture(root, cwd, git, event, project, projects)
    findings = early_lint.check(root, project, data, files, previous)
    if findings is not None:
        record(data, event, "EarlyLintFinding" if findings else "EarlyLintClean")
    if findings:
        return feedback("Early lint on edited files. " + local.linters.diagnostic_hint(findings)
                        + "Recheck before committing.\n" + "\n".join(findings))
    return {}


def handle(event, data):
    name = event.get("hook_event_name")
    if name not in ("PreToolUse", "PostToolUse", "PostModelRequest"):
        return {}
    args = event.get("tool_input")
    shell = event.get("tool_name") in {"Bash", "exec_command"} and isinstance(args, dict)
    command = args.get("command", args.get("cmd")) if shell else None
    candidate = (name == "PreToolUse" and isinstance(command, str) and "commit" in command
                 and next(commit_lint._commands(command), None) is not None)
    if not candidate and name != "PostModelRequest" and not edit_intent(event):
        return {}
    if not os.path.lexists(data / "local_checks.json"):
        return {}
    try:
        cwd = Path(event["cwd"]).resolve(strict=True)
        settings = _private_data(data, cwd)
        if candidate:
            outcomes = []
            refusal = commit_lint.guard(dict(args, command=command), cwd, data, git_scope,
                                        observe=outcomes.append)
            if outcomes or refusal:
                record(data, event, outcomes[0] if outcomes else "CommitLintIncomplete")
            return deny(refusal) if refusal else {}
        if shell and name != "PostModelRequest":
            cwd = (cwd / (args.get("workdir") or args.get("cwd") or ".")).resolve(strict=True)
        git = git_scope(cwd)
        root = early_lint.scope(cwd, git, data, settings)
        if not root:
            return {}
        if name == "PostModelRequest":
            record(data, event, "Usage")
            return {}
        project = settings["projects"][str(root)]
        if not project.get("early", True):
            return {}
        try:
            return edit(event, root, cwd, git is not None, data, project, settings["projects"])
        except (local.CheckError, local.SnapshotError, OSError, sqlite3.Error, ValueError):
            if name == "PostToolUse":
                record(data, event, "EarlyLintIncomplete")
            raise
    except (local.CheckError, local.SnapshotError, OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        if candidate:
            return deny(commit_lint.ENVIRONMENT)
        if name == "PostToolUse":
            return feedback("Early lint incomplete. Check the local setup and changed files. "
                            "No code defect established. The commit check runs separately.")
        return {}


def main():
    os.umask(0o077)
    event = {}
    try:
        limit = 8 * 1024 * 1024
        raw = sys.stdin.buffer.read(limit + 1)
        if len(raw) > limit:
            raise ValueError
        event = json.loads(raw)
        if not isinstance(event, dict):
            raise ValueError
        return handle(event, Path(os.environ["PLUGIN_DATA"]))
    except Exception:
        # Never echo exception strings or user input into logs or agent context.
        message = "Checks unavailable. Check the hook input and local plugin setup."
        if isinstance(event, dict) and event.get("hook_event_name") == "PreToolUse":
            return deny(message)
        if not isinstance(event, dict) or not event.get("hook_event_name"):
            print(message, file=sys.stderr)
            raise SystemExit(2)
        return {"systemMessage": message}


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=True))
