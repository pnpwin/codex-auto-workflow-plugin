"""Local lint hooks. Never grant permissions or execute a command supplied by the model."""
import json
import os
import sys


def _read_event():
    limit = 8 * 1024 * 1024
    raw = sys.stdin.buffer.read(limit + 1)
    if len(raw) <= limit:
        try:
            event = json.loads(raw)
            if isinstance(event, dict):
                return event
        except (ValueError, RecursionError):
            pass
    print("Checks unavailable. Check the hook input and local plugin setup.", file=sys.stderr)
    raise SystemExit(2)


def _unrelated(request):
    # Most shell calls cannot be a commit or one of the supported redirect edits.
    if (request.get("hook_event_name") in ("PreToolUse", "PostToolUse")
            and request.get("tool_name") in ("Bash", "exec_command")
            and isinstance(request.get("tool_input"), dict)):
        fields = request["tool_input"]
        command = fields.get("command", fields.get("cmd"))
        return isinstance(command, str) and ">" not in command and "commit" not in command
    return False


if __name__ == "__main__" and _unrelated(request := _read_event()):
    print("{}")
    raise SystemExit(0)
else:
    from contextlib import closing, contextmanager
    import hashlib
    from pathlib import Path
    import re
    import sqlite3
    import stat
    import time

    # -I omits the script directory. Import only the installed sibling modules.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import commit_lint
    import discovery
    import early_lint
    import local_checks as local


def digest(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def git_scope(cwd):
    root, vcs = local.boundary(cwd)
    return root if vcs == "git" else None


def deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
            "permissionDecision": "deny", "permissionDecisionReason": reason}}


def feedback(message):
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": message}}


class DataOverlap(ValueError):
    """Events from this directory must not consume profile state."""


def _private_data(data):
    info = data.stat()
    if (not data.is_absolute() or data.is_symlink() or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or not stat.S_ISDIR(info.st_mode)):
        raise ValueError("untrusted data")
    location = data.resolve()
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


def completed(event):
    response = event.get("tool_response")
    if isinstance(response, dict) and (response.get("session_id") is not None
                                      or response.get("status") in ("running", "pending", "queued", "started", "in_progress")
                                      or response.get("exit_code") not in (0, None)):
        return False
    return (event.get("success", True) is True and not event.get("interrupted")
            and event.get("status") in (None, "completed", "ok", "success", "succeeded"))


def edit(event, root, cwd, names, data, project, projects, deadline):
    if not all(event.get(k) for k in ("session_id", "turn_id", "tool_use_id")):
        return {}
    key = digest(str(root), str(cwd), event["session_id"], event["turn_id"],
                 event.get("agent_id"), event.get("thread_id"), event["tool_use_id"],
                 event["tool_name"], event.get("tool_input"))
    if event["hook_event_name"] == "PreToolUse":
        try:
            files = early_lint.capture(root, cwd, names, project, projects)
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
    files = early_lint.capture(root, cwd, names, project, projects)
    findings = early_lint.check(root, project, data, files, previous, deadline=deadline)
    if findings is not None:
        record(data, event, "EarlyLintFinding" if findings else "EarlyLintClean")
    if findings:
        return feedback("Early lint on edited files. " + local.linters.diagnostic_hint(findings)
                        + "Recheck before committing.\n" + "\n".join(findings))
    return {}


def named_edits(event, root, cwd, names, data, settings):
    """Keep distinct baselines, tool selections and receipts for nested worktrees."""
    groups = early_lint.worktrees(root, cwd, names)
    deadline = time.monotonic() + 15
    messages = []
    for owner, paths in groups.items():
        if data.resolve().is_relative_to(owner) or owner.is_relative_to(data.resolve()):
            continue
        target = event if owner == root else event | {"cwd": str(owner)}
        try:
            policy = local.project_settings(owner, data, settings=settings, early=True)
            if not policy.get("early", True):
                continue
            result = edit(target, owner, cwd, paths, data, policy, settings["projects"], deadline)
            if not result:
                continue
            message = result["hookSpecificOutput"]["additionalContext"]
        except (local.CheckError, local.SnapshotError, OSError, sqlite3.Error, ValueError) as exc:
            if event["hook_event_name"] != "PostToolUse":
                continue
            record(data, target, "EarlyLintIncomplete")
            detail = str(exc) if isinstance(exc, discovery.Incomplete) else "Check the local setup and changed files."
            message = f"Early lint incomplete. {detail} No code defect established. The commit check runs separately."
        if owner != root:
            label = os.path.relpath(owner, root or cwd)
            message = local._single_line(label, 160) + "/\n" + message
        messages.append(message)
    return feedback("\n".join(messages)[:12000]) if messages else {}


def prepare_data(data, cwd):
    location = data.resolve()
    workspace = discovery.workspace(cwd)
    if (not data.is_absolute() or cwd.is_relative_to(location)
            or workspace and location.is_relative_to(workspace)):
        raise DataOverlap("overlapping plugin data")
    if not data.exists():
        profile = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
        if (cwd == Path.home().resolve() and location.is_relative_to(cwd)
                and not location.is_relative_to(profile / "plugins/data")):
            raise ValueError("unexpected data location at home")
        # A new Codex profile need not have a plugins/data directory yet.
        data.mkdir(mode=0o700, parents=True, exist_ok=True)
    return _private_data(data)


def handle(event, data):
    name = event.get("hook_event_name")
    if name == "SessionStart":
        if event.get("source") in ("compact", "fork", "clear"):
            return {}
        import provision
        cwd = Path(event["cwd"]).resolve(strict=True)
        prepare_data(data, cwd)
        failed = provision.ensure(data, cwd)
        if failed:
            return {"systemMessage": "Checks could not prepare " + ", ".join(failed)
                    + " tools. Check network and runtime availability, then start a new session."
                    + " A missing required tool stops the commit."}
        return {}
    if name not in ("PreToolUse", "PostToolUse", "PostModelRequest"):
        return {}
    args = event.get("tool_input")
    shell = event.get("tool_name") in {"Bash", "exec_command"} and isinstance(args, dict)
    command = args.get("command", args.get("cmd")) if shell else None
    candidate = list(commit_lint.commands(command)) if name == "PreToolUse" else []
    names = early_lint.targets(event) if not candidate and name != "PostModelRequest" else []
    if not candidate and name != "PostModelRequest" and not names:
        return {}
    try:
        cwd = Path(event["cwd"]).resolve(strict=True)
        settings = prepare_data(data, cwd)
        if candidate:
            work = args.get("workdir") or args.get("cwd") or "."
            refusal, outcome = commit_lint.guard(candidate, work, cwd, data, git_scope)
            if outcome:
                target = (cwd / work / candidate[0][1]).resolve()
                record(data, event | {"cwd": str(target)}, outcome)
            return deny(refusal) if refusal else {}
        if shell and name != "PostModelRequest":
            cwd = (cwd / (args.get("workdir") or args.get("cwd") or ".")).resolve(strict=True)
            event = event | {"cwd": str(cwd)}
        git = git_scope(cwd)
        root = early_lint.scope(cwd, git, data, settings)
        if root and data.resolve().is_relative_to(root):
            return {}
        if name == "PostModelRequest":
            if root and (str(root) in settings["projects"] or git or (root / ".arcadia.root").is_file()
                    or any((root / key).is_file() for key in discovery.MARKERS)):
                record(data, event, "Usage")
            return {}
        return named_edits(event, root, cwd, names, data, settings)
    except DataOverlap:
        # An unrelated post-event has no eligible baseline in this directory.
        return deny(commit_lint.ENVIRONMENT) if candidate else {}
    except discovery.Incomplete as exc:
        if name == "PostToolUse":
            return feedback(f"Early lint incomplete. {exc} No code defect established.")
        return deny(str(exc)) if candidate else {}
    except (local.CheckError, local.SnapshotError, OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        if candidate:
            return deny(commit_lint.ENVIRONMENT)
        if name == "PostToolUse":
            return feedback("Early lint incomplete. Check the local setup and changed files. "
                            "No code defect established. The commit check runs separately.")
        return {}


def main(event):
    try:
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
    os.umask(0o077)
    print(json.dumps(main(request), ensure_ascii=True))
