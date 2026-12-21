"""Task-scoped checks for native Codex hooks. No model or network client."""
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

import commit_lint
import early_lint
import local_checks
import suite

GUIDE = """[Auto Workflow Checks]
Authorized local deliverables only. Skip discussion, planning, cancellations, opt-outs and Checks reviews. Hooks grant no authority. Keep Goals. Parent owns acceptance and integration.
Use fresh spawn_agent calls with agent_type below, unique task_name and scoped message (criteria, evidence, limits). Follow owner and AGENTS.md/profile. Pass prescribed model and reasoning_effort with fork_turns=none, else inherit. Report unavailable routes without substitution. No nested delegation.
Short: implement. Long: awc_architect plans dependencies and risks, then awc_worker per independent scope. Wait and integrate. Run local checks.
Read-only JSON reviews: awc_critic assesses design, then a different awc_verifier checks the approved version. Share results, exit codes and gaps concisely. Fix defects, replan via awc_architect. Edits reset both approvals. For missing proof, collect it and retry with a fresh awc_verifier on that version. If blocked, explain and stop. Never invent approval. Push requires a separate direct request and identical approved code."""
WORKER = """[Checks • native child] Stay in scope. No delegation or publishing. Architects and reviewers are read only. Inspect one bound regular file at a time, never in parallel. No directory listings or links. Use literal cat FILE with a relative path for verifiable bytes. Discovery via head, tail, ls, wc or grep -F -e WORD FILE alone cannot attest a file. No wrappers, Git, tests or messages in a read-only role. Request needed proof in the final report."""
READ_DENIAL = ("Read-only role. Use one literal cat FILE on a regular file in the assigned snapshot. "
               "Do not retry blocked tools. For obtainable evidence a verifier returns missing, not blocked.")
REVIEW_FORMAT = {
    "critic": 'End with only JSON {"role":"critic","verdict":"approve","evidence":"specific observations"}. Other verdicts: defect, approach. Group all material findings now. Tie each to an original criterion and a concrete failure. Separate optional suggestions. On recheck, verify the repair and any material regressions.',
    "verifier": 'Return only JSON. Set role to verifier, verdict to approve, defect, missing or blocked, and evidence to a nonempty string or list of specific strings. Use missing for obtainable gaps, including denied commands. Use blocked only for an irrecoverable gap. On repeat approval copy the supplied observation ID to observation.',
}
ROLES = {"critic", "verifier", "architect", "worker"}
REVIEWS = {"critic", "verifier"}
READ_ONLY = REVIEWS | {"architect"}
SPAWN = {"spawn_agent", "collaborationspawn_agent", "collaboration.spawn_agent", "Agent"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS prompts(
 id TEXT PRIMARY KEY, project TEXT, session TEXT, enabled INTEGER);
CREATE TABLE IF NOT EXISTS bindings(
 session TEXT, path TEXT, task TEXT, role TEXT, agent TEXT, turn TEXT,
 PRIMARY KEY(session,path), UNIQUE(session,agent));
CREATE TABLE IF NOT EXISTS tasks(
 id TEXT PRIMARY KEY, project TEXT, session TEXT, turn TEXT, active INTEGER, state TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS current_task ON tasks(project,session) WHERE active=1;
CREATE TABLE IF NOT EXISTS events(
 task TEXT, version TEXT, role TEXT, agent TEXT, kind TEXT, fingerprint TEXT,
 PRIMARY KEY(task,kind,agent,fingerprint));
CREATE TABLE IF NOT EXISTS shell_calls(
 task TEXT, agent TEXT, call TEXT, stamp TEXT, decision TEXT, returned INTEGER,
 PRIMARY KEY(task,agent,call));
CREATE TABLE IF NOT EXISTS usage(
 task TEXT, agent TEXT, attempt TEXT, model TEXT, input_tokens INTEGER,
 cached_tokens INTEGER, output_tokens INTEGER, duration_ms INTEGER,
 version TEXT, role TEXT, status TEXT, identified INTEGER,
 PRIMARY KEY(task,agent,attempt));
"""


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def fingerprint(value):
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":")))


def context(event, message):
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": message}}


def deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
            "permissionDecision": "deny", "permissionDecisionReason": reason}}


def terminal(reason):
    return {"continue": False, "stopReason": reason, "systemMessage": reason}


def slug(value):
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", value):
        return value
    return None


def count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def record_usage(db, task, state, e, agent, role):
    usage = e.get("token_usage")
    usage = usage if isinstance(usage, dict) else {}
    inputs, cached = count(usage.get("input_tokens")), count(usage.get("cached_input_tokens"))
    if inputs is None or cached is not None and cached > inputs:
        cached = None
    status = e.get("status")
    if status not in {"completed", "failed", "cancelled"}:
        status = None
    request = e.get("request_id") or e.get("response_id")
    identified = bool(request)
    attempt = fingerprint([e["turn_id"], request, e.get("attempt_number"),
                           None if identified else [status, usage, e.get("model")]])
    values = (task, agent, attempt, slug(e.get("model")), inputs, cached,
              count(usage.get("output_tokens")), count(e.get("duration_ms")),
              state["agents"].get(agent, {}).get("version", state["version"]), role, status, identified)
    if db.execute("INSERT OR IGNORE INTO usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", values).rowcount:
        if role in ROLES and identified:
            state["agents"][agent].setdefault("observed_efforts", {})[attempt] = slug(
                e.get("reasoning_effort") or e.get("effort"))
        return False
    original = db.execute(
        "SELECT model,input_tokens,cached_tokens,output_tokens,duration_ms,status FROM usage "
        "WHERE task=? AND agent=? AND attempt=?", (task, agent, attempt)).fetchone()
    efforts = state["agents"].get(agent, {}).get("observed_efforts", {})
    recorded = (*original, efforts.get(attempt))
    observed = (*values[3:8], status, slug(e.get("reasoning_effort") or e.get("effort")))
    if "conflict" == original[-1] or any(
            x is not None and y is not None and x != y for x, y in zip(recorded, observed)):
        db.execute("UPDATE usage SET status='conflict' WHERE task=? AND agent=? AND attempt=?",
                   (task, agent, attempt))
        return True
    # Retain the first known value for each field of the same request.
    if any(x is None and y is not None for x, y in zip(recorded, observed)):
        db.execute(
            "UPDATE usage SET model=coalesce(model,?),input_tokens=coalesce(input_tokens,?),"
            "cached_tokens=coalesce(cached_tokens,?),output_tokens=coalesce(output_tokens,?),"
            "duration_ms=coalesce(duration_ms,?),status=coalesce(status,?) "
            "WHERE task=? AND agent=? AND attempt=?", (*observed[:-1], task, agent, attempt))
        if observed[-1] and identified and role in ROLES:
            state["agents"][agent].setdefault("observed_efforts", {})[attempt] = observed[-1]
    return False


def child_usage(db, e, scope, project, session, agent, turn):
    """Late counters belong only to the original native binding, even after Stop."""
    if e.get("thread_id") and e["thread_id"] != e["agent_id"]:
        return {}
    row = db.execute(
        "SELECT t.id,t.state,b.role FROM bindings b JOIN tasks t ON t.id=b.task "
        "JOIN prompts p ON p.id=t.id "
        "WHERE b.session=? AND b.agent=? AND b.turn=? AND t.project=? AND t.session=? "
        "AND (t.active=1 OR p.enabled=1)",
        (scope, agent, turn, project, session)).fetchone()
    if not row:
        return {}
    task, encoded, role = row
    state = json.loads(encoded)
    item = state["agents"].get(agent)
    if not item or item.get("turn") != turn or item.get("role") != role:
        return {}
    observed = slug(e.get("model"))
    effort = slug(e.get("reasoning_effort") or e.get("effort"))
    conflict = record_usage(db, task, state, e, agent, role)
    if conflict:
        item["usage_conflict"] = True
    if (conflict or (observed and item.get("requested") and observed != item["requested"])
            or (effort and item.get("effort") and effort != item["effort"])):
        item["mismatch"] = True
        if role not in REVIEWS or item["generation"] == state["generation"]:
            state.update(phase="blocked", critic=None, verifier=None, push=False)
        db.execute("UPDATE tasks SET state=? WHERE id=?", (json.dumps(state), task))
        if conflict:
            return {"systemMessage": "Conflicting delivery for the same model request. Approval withheld."}
        return {"systemMessage": "Requested and observed agent settings differ. Approval withheld."}
    db.execute("UPDATE tasks SET state=? WHERE id=?", (json.dumps(state), task))
    return {}


def outgoing(e):
    name = e.get("tool_name", "")
    args = e.get("tool_input")
    if name.endswith(("__push_files", "__create_or_update_file", "__git_push")):
        return True
    if name != "Bash" or not isinstance(args, dict):
        return False
    command = args.get("command", "")
    return isinstance(command, str) and bool(re.search(r"\bgit\b[^\n;&|]*\bpush\b", command))


def path_map(snap):
    return {digest(k): v for k, v in snap.files.items()}


def git_scope(cwd):
    """Find an enclosing worktree without enumerating directories or entering HOME."""
    home = Path(os.environ["HOME"]).resolve() if os.environ.get("HOME") else None
    for candidate in (cwd, *cwd.parents):
        if candidate == home or candidate == candidate.parent:
            break
        marker = candidate / ".git"
        if marker.is_file() or marker.is_dir():
            return candidate
    return None


def snapshot(root, target=None):
    """A non-code task may bind one immediate-child document instead of a Git tree."""
    if not target:
        return local_checks.snapshot(root)
    try:
        return document_snapshot(root, target)
    except OSError as exc:
        raise local_checks.SnapshotError("Cannot inspect the selected document") from exc


TEXT_FILE = re.compile(r"[a-zA-Z0-9_.+][a-zA-Z0-9_.+-]*[.](?:md|txt|rst)")


def document_snapshot(root, target):
    if not TEXT_FILE.fullmatch(target):
        raise local_checks.SnapshotError("Invalid text scope")
    path = root / target
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return local_checks.Snapshot(digest("missing-document"), {}, False, "")
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise local_checks.SnapshotError("Not a regular document")
            identity = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                identity.update(block)
            after = path.lstat()
            if (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
                    after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise local_checks.WorkspaceBusy("Document changed")
        version = identity.hexdigest()
        return local_checks.Snapshot(version, {path.name: version} if info.st_size else {}, False, "")
    except FileNotFoundError as exc:
        raise local_checks.WorkspaceBusy("Document changed during inspection") from exc


def fresh(snap, route):
    return dict(phase="architect" if route == "long" else "work", route=route, push=False,
                binding_scheme="native-v1",
                version=snap.version, base=path_map(snap), files=path_map(snap),
                critic=None, verifier=None, pending={}, agents={}, generation=0,
                evidence=[], gap=None, findings=[], checked=None, returns=[], workers=0, cohort=0, seen=[])


def invalidate(s, snap):
    s.pop("review_error", None)
    # Discard evidence, not the obligation to wait for admitted commands.
    for name in s.get("pending_suites", {}):
        s.setdefault("previous_suite_calls", []).extend(suite_batch(s, name)["calls"])
    s.update(version=snap.version if snap is not None else s["version"], generation=s["generation"] + 1,
             critic=None, verifier=None, evidence=[], gap=None, checked=None,
             reviewed_head=None, destination=None, push=False, collecting={}, seen=[],
             suites={}, pending_suites={}, test_issues={}, ruff=None)
    # Old receipts cannot prove anything about a new version. Retain the
    # obligation to rerun a known failed suite, including a broader one.
    s.setdefault("failed_suites", [])
    if s["phase"] not in ("architect", "blocked"):
        s["phase"] = "work"


def diagnostics(s, snap, root, data, final):
    if s.get("target"):
        return [] if snap.files else ["The requested document is absent or empty."]
    project = local_checks.project_settings(root, data)
    if not final and not project.get("early", True):
        s["files"] = path_map(snap)
        return []
    paths = local_checks.changed(s["base"] if final else s["files"], snap.files)
    if final and s["base"] == path_map(snap):
        paths = sorted(snap.files)
    cfg = local_checks.lint_identity(root, data, project=project, paths=paths, early=not final, worktree=True)
    key = [snap.version, cfg]
    if s["checked"] == key:
        return []
    if s["checked"] and s["checked"][1] != cfg:
        invalidate(s, snap)
    receipt = {}
    if final:
        result = local_checks.check(root, paths, data, receipt=receipt)
    elif project.get("linters"):
        result = local_checks.check(root, paths, data, early=True)
    else:
        result = local_checks.check(root, paths, data)
    if cfg and (local_checks.lint_identity(root, data, paths=paths, early=not final, worktree=True) != cfg
                or snapshot(root).version != snap.version):
        raise local_checks.WorkspaceBusy("Artifact or check configuration changed during verification")
    s["files"] = path_map(snap)
    if not result and final:
        s["checked"] = key
        s["ruff"] = receipt or None
    return result


def eligible(s, role):
    if s["phase"] == "blocked":
        return False
    if role == "worker":
        busy = [*s["pending"].values(), *(a for a in s["agents"].values() if not a["done"])]
        return (s["phase"] == "work" and s["route"] == "long"
                and all(a["role"] == "worker" for a in busy))
    if s["pending"] or any(not a.get("done") for a in s["agents"].values()):
        return False
    if role == "architect":
        return s["phase"] == "architect"
    if role == "critic":
        return s["phase"] == "work" and (s["route"] == "short" or s["workers"] > 0)
    return role == "verifier" and bool(s["critic"]) and (
        s["phase"] == "verify" or s["phase"] == "missing" and s["evidence"])


def unconfirmed_tests(s):
    return bool(s.get("test_plan") and not selected_pass(s)) or any(
        report.get("outcome") != "passed" for report in s.get("suites", {}).values())


def selected_pass(s):
    row = s.get("suites", {}).get("unittest-selected", {})
    return bool(s.get("test_plan") and row.get("selection") == s["test_plan"]
                and row.get("outcome") == "passed" and row.get("source") == "runner")


def test_guidance(s):
    issues = s.get("test_issues", {})
    if "defect" in issues.values():
        return "Test failure. Compare the failing case with the base, fix regressions, then repeat the suite."
    if "environment" in issues.values():
        return ("Test environment unavailable. Check the interpreter and declared dependencies. "
                "Repeat the same suite after recovery. No code defect established. Do not install without permission.")
    if "empty" in issues.values():
        return ("No tests collected. Check discovery and the selected files. "
                "An empty suite proves neither success nor a code defect.")
    if s.get("test_plan") and not selected_pass(s):
        return "Required project test evidence missing. Use the specified runner on its own for this version."
    return ("Test evidence inconclusive. Use the indicated runner on its own with a final result "
            "and nonempty passing tests, or report the gap.")


def awaiting_results(s):
    return bool(s.get("pending_suites") or s.get("previous_suite_calls"))


def still_running(e):
    response = e.get("tool_response")
    pending = ("running", "in_progress", "pending", "queued", "started")
    return (e.get("status") in pending or isinstance(response, dict) and
            (response.get("session_id") is not None or response.get("status") in pending))


def repair_needs_tests(s):
    """A discovered suite must contribute fresh evidence after a critic rejects the code."""
    kind = s.get("repair_suite")
    if not kind or s.get("test_plan"):
        return False
    return s.get("suites", {}).get(kind, {}).get("outcome") != "passed"


def guidance(s):
    if s.get("delivery_gap"):
        return "Unmatched shell result. Inspect hook delivery in a fresh task. No approval or push."
    if s["phase"] == "blocked" and any(a.get("mismatch") for a in s["agents"].values()):
        return "The requested model or reasoning effort was not observed. Report the mismatch without substitution."
    if s.get("workspace_gap"):
        return workspace_reason(s["workspace_gap"])
    if s.get("critique_stop"):
        return ("Critic repeated an unresolved finding or the artifact returned to a rejected version. "
                "Report the specific blocker and the last attempted correction. No approval or push.")
    if s["phase"] == "work" and repair_needs_tests(s):
        return ("Confirm the correction with a fresh passing test before another critique. "
                "If unavailable, report the gap. Run on its own: " + suite.command(s["repair_suite"]))
    if s["phase"] in ("missing", "verify", "work") and (unconfirmed_tests(s) or s.get("failed_suites")):
        return test_guidance(s)
    if s.get("review_error") and s["phase"] in ("work", "verify", "missing"):
        return "Review not accepted. " + s["review_error"] + " Use a fresh reviewer for this version."
    if s["phase"] == "work" and s["route"] == "long" and not s["workers"]:
        return "Dispatch independent parts with agent_type=awc_worker, then integrate them before review."
    if s["pending"]:
        return "A dispatch is unconfirmed. Verify the native role, session metadata and tool result before proceeding."
    return {"architect": "Call spawn_agent with agent_type=awc_architect to assess dependencies and the approach first.",
            "work": "Integrate the work, run applicable checks and obtain independent awc_critic approval.",
            "fix": "Fix the reported defect. A new version must pass both reviews.",
            "verify": "Obtain a separate awc_verifier verdict on this version.",
            "missing": "Obtain new evidence with an explicit exit status or read one relevant file "
                       "using cat FILE. Supply the output and observation ID to a fresh awc_verifier.",
            "blocked": "Blocked. Report the missing evidence or lack of progress. No approval or push.",
            "approved": "Both independent reviewers approved this version."}[s["phase"]]

def native_path(e):
    """Use only the first rollout record. Metadata is optional and not a stable API."""
    source = e.get("transcript_path" if e["hook_event_name"] == "SubagentStart" else "agent_transcript_path")
    if not source or not Path(source).is_absolute():
        return None
    try:
        path = Path(source)
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as stream:
            meta = json.loads(stream.readline(65536))
        payload = meta["payload"]
        spawn = payload["source"]["subagent"]["thread_spawn"]
        if (meta["type"] == "session_meta" and payload["id"] == e["agent_id"]
                and spawn.get("agent_role") == e.get("agent_type") and role_from(e)
                and e.get("thread_id", e["agent_id"]) == e["agent_id"]
                and spawn["parent_thread_id"] == e["session_id"]
                and type(spawn["depth"]) is int and spawn["depth"] == 1
                and re.fullmatch(r"/root/[a-zA-Z0-9_-]+", spawn["agent_path"])):
            return digest(spawn["agent_path"])
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        pass
    return None


def role_from(args):
    """The native dispatch type is the only source of an assignment."""
    value = args.get("agent_type") if isinstance(args, dict) else None
    if isinstance(value, str) and value.startswith("awc_") and value[4:] in ROLES:
        return value[4:]
    return None


def dispatch_stamp(e):
    """Match immutable native fields without using the assignment text for identity."""
    args = e.get("tool_input")
    if not isinstance(args, dict):
        return None
    return fingerprint([e["turn_id"], e.get("tool_use_id"), e.get("tool_name"),
                        args.get("task_name"), args.get("agent_type"),
                        args.get("model"), args.get("reasoning_effort"), args.get("fork_turns")])


def dispatch(s, e, snap, root, data):
    args = e.get("tool_input")
    role = role_from(args)
    if not role:
        return deny("Checks requires a named agent_type: awc_architect, awc_worker, "
                    "awc_critic or awc_verifier. If unavailable, report the missing role. " + guidance(s))
    name = args.get("task_name")
    if not isinstance(args.get("message"), str) or not args["message"].strip():
        return deny("Include a scoped assignment and its acceptance criteria in message.")
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
        return deny("Use a unique native task_name for this role.")
    key = digest("/root/" + name)
    if any(item["call"] == digest(e["tool_use_id"])
           for item in [*s["pending"].values(), *s["agents"].values()]):
        return deny("A native tool invocation cannot authorize a second assignment.")
    if not eligible(s, role) or key in s["pending"] or any(
            a["key"] == key for a in s["agents"].values()):
        return deny("Checks: wait for the required stage or use a fresh name. " + guidance(s))
    if role in REVIEWS:
        if role == "critic" and any(v == s["version"] and r == "critic" and kind == "defect"
                                    for v, r, kind, _ in s["findings"]):
            s.update(phase="blocked", critique_stop="rejected-version", push=False, critic=None, verifier=None)
            return deny(guidance(s))
        errors = diagnostics(s, snap, root, data, True)
        if errors:
            return deny("Fix these diagnostics before review:\n" + "\n".join(errors))
        if awaiting_results(s):
            return deny("Waiting for a test result. If the event was lost, restart in a fresh task.")
        if s.get("failed_suites") or s.get("test_plan") and not selected_pass(s):
            return deny(test_guidance(s) + suite_hint(s, snap, root, data, repeat=True))
        if role == "critic" and repair_needs_tests(s):
            return deny(guidance(s))
        if not eligible(s, role):
            return deny(guidance(s))
        s.pop("review_error", None)
    s["pending"][key] = dict(role=role, key=key, confirmed=False,
                             observations=list(s["evidence"]) if role == "verifier" else [],
                             origin=digest(e["turn_id"]), dispatch=dispatch_stamp(e),
                             call=digest(e["tool_use_id"]), version=s["version"],
                             generation=s["generation"], cohort=s.get("cohort", 0),
                             requested=slug(args.get("model")),
                             effort=slug(args.get("reasoning_effort")))
    return {}


def complete_event(e):
    return (not suite.interrupted(e) and e.get("success", True) is True
            and e.get("status") in (None, "completed", "ok", "success", "succeeded"))


def confirm(s, e):
    call = digest(e["tool_use_id"])
    item = next((a for a in [*s["pending"].values(), *s["agents"].values()]
                 if a["call"] == call), None)
    if not item or item["confirmed"]:
        return
    # The returned path is canonical. A tool result alone cannot nominate a role.
    if (item.get("origin") != digest(e["turn_id"]) or item.get("dispatch") != dispatch_stamp(e)
            or role_from(e.get("tool_input")) != item["role"]):
        return "Dispatch input or turn mismatch. No role was confirmed."
    response = e.get("tool_response")
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except ValueError:
            response = {}
    if (isinstance(response, dict) and isinstance(response.get("task_name"), str)
            and digest(response["task_name"]) == item["key"] and complete_event(e) and complete_event(response)
            and ("agent_type" not in response or role_from(response) == item["role"])):
        if response.get("agent_id"):
            item["expected"] = digest(response["agent_id"])
            bound = next((k for k, v in s["agents"].items() if v is item), None)
            if bound and item["expected"] != bound:
                item.update(done=True, confirmed=False)
                item.pop("early", None)
                return "Agent identity mismatch. Discard this receipt and use a fresh task_name."
        item["confirmed"] = True
        if "early" in item:
            agent = next(k for k, v in s["agents"].items() if v is item)
            apply_receipt(s, agent, item, **item.pop("early"))
    else:
        s["pending"].pop(item["key"], None)
        item["done"] = True
        return "Cannot confirm the native dispatch identity. Retry with a fresh task_name."


def child_start(s, e, agent, turn):
    key = native_path(e)
    if (agent not in s["agents"] and key in s["pending"]
            and role_from(e) == s["pending"][key]["role"]):
        item = s["pending"].pop(key)
        if item.get("expected", agent) != agent:
            return context("SubagentStart", "Agent identity mismatch. Do not review or modify files.")
        item.update(turn=turn, kind=digest(e["agent_type"]), done=False)
        s["agents"][agent] = item
        detail = ""
        if item["role"] in REVIEWS and item["generation"] == s["generation"]:
            proof = {"tests": list(s.get("suites", {}).values()), "ruff": s.get("ruff")}
            if not s.get("target"):
                base, now = s["base"], s["files"]
                proof["vs_task_start"] = {"added": len(now.keys() - base.keys()),
                                          "modified": sum(v != base[k] for k, v in now.items() if k in base),
                                          "removed": len(base.keys() - now.keys())}
            if item["role"] == "verifier":
                for test in proof["tests"]:
                    if test.get("outcome") == "passed" and suite_fact(test) not in s["seen"]:
                        s["seen"].append(suite_fact(test))
            if item.get("observations"):
                proof["observation"] = item["observations"][-1]
            detail = ("\nChecks evidence for this version (null = unknown): " +
                      json.dumps(proof, separators=(",", ":")))
        return context("SubagentStart", WORKER + "\nBound role: " + item["role"] +
                       ". Version: " + item["version"] + "\n" + REVIEW_FORMAT.get(item["role"], "") + detail)
    return context("SubagentStart", WORKER)


def unique_fields(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return row


def review_text(value):
    """Unify the two observed JSON shapes. Never coerce an object or empty list."""
    parts = value if isinstance(value, list) else [value]
    if not parts or any(not isinstance(x, str) or not x.strip() for x in parts):
        return None
    return " ".join(" ".join(parts).casefold().split())


def child_stop(s, e, agent, turn):
    a = s["agents"].get(agent)
    if not a or a["done"] or "early" in a or a["turn"] != turn:
        return
    a["done"] = True
    role = a["role"]
    if (not complete_event(e) or role_from(e) != role or a["kind"] != digest(e.get("agent_type") or "")
            or native_path(e) != a["key"] or s["phase"] == "blocked"):
        return
    message = e.get("last_assistant_message")
    if not isinstance(message, str) or not message.strip():
        return
    if role not in REVIEWS:
        return apply_receipt(s, agent, a)
    try:
        report = json.loads(message, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        if a["generation"] == s["generation"]:
            s["review_error"] = "Expected one JSON object."
        return
    if (not isinstance(report, dict) or report.get("role") != role
            or report.get("version", a["version"]) != a["version"]):
        return
    note = review_text(report.get("evidence"))
    if not note:
        if a["generation"] == s["generation"]:
            s["review_error"] = "Evidence must be a nonempty string or list of nonempty strings."
        return
    verdict = report.get("verdict")
    if verdict == "approve" and report.get("gaps"):
        return
    finding = digest((review_text(report.get("gaps")) if verdict == "missing" else None) or note)
    if verdict not in ("approve", "defect", "approach", "blocked", "missing"):
        return
    observation = report.get("observation")
    if observation is not None and (role != "verifier" or observation not in s["evidence"]):
        return
    apply_receipt(s, agent, a, verdict, finding, observation if observation in s["evidence"] else None)


def apply_receipt(s, agent, a, verdict=None, finding=None, observation=None):
    """Spawn completion and child completion can arrive in either order."""
    if not a["confirmed"]:
        a.update(done=False, early=dict(verdict=verdict, finding=finding, observation=observation))
        return
    a["done"] = True
    if a.get("expected", agent) != agent or s["phase"] == "blocked":
        return
    role = a["role"]
    if role == "worker":
        # Parallel workers may edit the same version while their peers finish.
        # This is implementation progress under one plan, never approval.
        if s["phase"] == "work" and a.get("cohort") == s.get("cohort", 0):
            s["workers"] += 1
        return
    if a["generation"] != s["generation"] or a["version"] != s["version"]:
        return
    if role == "architect":
        if s["phase"] == "architect":
            s.update(phase="work", route="long", workers=0, cohort=s.get("cohort", 0) + 1)
        return
    if not eligible(s, role):
        return
    if role == "verifier" and s["phase"] == "missing" and verdict == "approve":
        if observation not in s["evidence"] or observation not in a.get("observations", []):
            s["phase"] = "blocked"
            return
    if verdict == "approve" and (a.get("incomplete_read") or s.get("failed_suites")
                                 or a.get("unconfirmed_files")
                                 or a.get("discovery_only") and not a.get("confirmed_read")
                                 or role == "verifier" and unconfirmed_tests(s)
                                 or awaiting_results(s)):
        if not (unconfirmed_tests(s) or s.get("failed_suites") or awaiting_results(s)):
            s["review_error"] = "Unconfirmed read. Use one literal cat FILE at a time and verify the bytes."
        return
    if verdict == "approve":
        if role == "critic":
            s.pop("repair_suite", None)
            s.update(critic=agent, phase="verify")
        elif agent != s["critic"]:
            s.update(verifier=agent, phase="approved")
        else:
            return
    elif verdict == "defect":
        s.update(phase="fix", critic=None, verifier=None)
        if role == "critic" and s.get("suggested_suite"):
            s["repair_suite"] = s["suggested_suite"]
    elif verdict == "approach" and role == "critic":
        s.update(phase="architect", route="long", workers=0)
    elif verdict == "missing" and role == "verifier":
        s.update(phase="missing", gap=finding, evidence=[], collecting={})
    elif verdict == "blocked" and role == "verifier":
        s.update(phase="blocked", gap=finding)
    else:
        return
    a.update(verdict=verdict, finding=finding)
    if verdict != "approve":
        entry = [s["version"], role, verdict, finding]
        # A new reviewer, different whitespace or unrelated edits alone cannot
        # turn the same rejection into new progress. Never infer an approval.
        if role == "critic" and any(row[1:] == entry[1:] for row in s["findings"]):
            s.update(phase="blocked", critique_stop="repeated-finding", push=False, critic=None, verifier=None)
        elif entry in s["findings"]:
            s["phase"] = "blocked"
        s["findings"].append(entry)


def read_operand(e):
    """Return one literal filename, the empty string for pwd, or None to deny."""
    if e.get("tool_name") != "Bash":
        return None
    args = e.get("tool_input")
    if not isinstance(args, dict) or set(args) != {"command"}:
        return None
    command = args["command"]
    if not isinstance(command, str):
        return None
    if command == "pwd":
        return ""
    match = re.fullmatch(r"(?:cat|head|tail|ls|wc|grep -F -e [a-zA-Z0-9_]+) ([a-zA-Z0-9_./+-]+)", command)
    if not match:
        return None
    name = match[1]
    if (name.startswith(("-", "/")) or name.endswith("/") or not Path(name).parts
            or command.startswith("tail +")  # tail +N addresses stdin, use ./+N for a literal file
            or any(p.casefold() in ("..", ".git") for p in Path(name).parts)):
        return None
    return name


def snapshot_read(e, state, member, root):
    """Check the bound file and current bytes before admitting a reviewer tool."""
    if (member["done"] or "early" in member or member["version"] != state["version"]
            or member["generation"] != state["generation"] or state["phase"] == "blocked"):
        return False
    name = read_operand(e)
    target = state.get("target")
    if name is None:
        return False
    if target:
        if (not TEXT_FILE.fullmatch(target) or name != target
                or e["tool_input"]["command"].split()[0] not in ("cat", "head", "tail", "wc")):
            return False
    if not name:
        return True
    path = Path(e["cwd"]) / name
    if not path.is_relative_to(root) or ".." in path.parts:
        return False
    relative = path.relative_to(root).as_posix()
    recorded = state["files"].get(digest(relative))
    if not recorded or (not target and not recorded.startswith(("100644:", "100755:"))):
        return False
    try:
        # Membership precedes the descriptor-relative, no-follow read. A changed
        # parent or leaf must fail even if a link points at identical content.
        content = local_checks.read_sources(root, [relative]).get(relative)
    except (OSError, ValueError, local_checks.SnapshotError, local_checks.CheckError):
        return False
    if content is None:
        return False
    current = hashlib.sha256(content).hexdigest()
    return recorded == current if target else recorded in ("100644:" + current, "100755:" + current)


def permitted_push(s, e, snap, root):
    return (s["push"] and s["phase"] == "approved" and s["critic"] and s["verifier"]
            and s["critic"] != s["verifier"] and s["version"] == snap.version
            and snap.clean and snap.head and s.get("reviewed_head") == snap.head
            and s.get("destination") and e["tool_name"] == "Bash"
            and set(e["tool_input"]) == {"command"}
            and local_checks.matches_push(root, snap.head, s["destination"], e["tool_input"]["command"]))


def stop(s, e):
    if s["phase"] == "approved":
        return {}
    progress = fingerprint([s["version"], s["phase"], s["gap"], s["evidence"],
                            s["findings"][-1:] or None])
    delivery = fingerprint([e["turn_id"], progress, e.get("last_assistant_message"),
                            bool(e.get("stop_hook_active"))])
    repeated = s.get("last_stop") == delivery and not e.get("stop_hook_active")
    if s["phase"] == "blocked" or progress in s["returns"] and not repeated:
        previous = guidance(s)
        s["phase"] = "blocked"
        return terminal("Checks blocked. Missing progress or evidence. " + previous +
                        " Explain the outstanding gap without claiming success. No push.")
    if not repeated:
        s["returns"].append(progress)
        s["last_stop"] = delivery
    return {"decision": "block", "reason": "AWC continuation. " + guidance(s) +
            " If impossible, explain the blocker. This does not grant authorization."}

def tool_stamp(e):
    return fingerprint([e["turn_id"], e.get("tool_use_id"), e.get("tool_name"), e.get("tool_input")])


def suite_hint(s, snap, root, data, *, repeat=False):
    if s.get("target") or s.get("suite_hint") and not repeat:
        return ""
    modules = local_checks.project_settings(root, data).get("unittest_modules", [])
    s.setdefault("test_plan", suite.selection(modules))
    name = "unittest" if modules else suite.recommend_suite(root, snap.files)
    if repeat and "unittest-root" in s.get("failed_suites", ()):
        return "\nParent: Repeat discovery from the project root on its own:\n" + suite.command("unittest-root")
    if not name:
        return ""
    s["suite_hint"] = True
    s["suggested_suite"] = name
    prefix = "Required project selection" if modules else "Suggested project tests, if applicable"
    return ("\nParent: " + prefix + ". After integration and before review, run once on its own "
            "from the project root and wait for completion (use a long yield). "
            "Keep scratch files outside the worktree. No installs. Command:\n"
            + suite.command(name, modules))


def suite_batch(s, name):
    """Track all overlapping calls, including a single pending call from older releases."""
    pending = s.setdefault("pending_suites", {})
    batch = pending.get(name)
    if isinstance(batch, list):
        stamp, generation, gap = batch
        batch = pending[name] = dict(calls=[stamp], generation=generation, gap=gap, reports=[])
    return batch


def check_selection(root, modules, snap):
    """Every selected test and package initializer belongs to the reviewed tree."""
    if not modules:
        return
    names = ["tests/" + name + ".py" for name in modules]
    init = root / "tests" / "__init__.py"
    if init.is_symlink() or init.exists():
        names.append("tests/__init__.py")
    if not all(snap.files.get(path, "").startswith(("100644:", "100755:")) for path in names):
        raise local_checks.CheckError("test selection outside snapshot")


def start_suite(s, e, root, modules=()):
    """Track only recognized parent invocations, never issue a command from a hook."""
    spec = suite.classify(e.get("tool_input"))
    if (not spec or s.get("target") or s["phase"] not in {"work", "verify", "missing", "fix", "approved"}
            or not e.get("tool_use_id") or Path(e["cwd"]).resolve() != root):
        return
    snap = snapshot(root)
    if len(spec) == 3:
        check_selection(root, modules, snap)
    # This stable preflight already recovered the workspace. Do not expire
    # the newly registered suite again on its matching PostToolUse.
    if s.pop("workspace_gap", None) or snap.version != s["version"] or s["phase"] == "approved":
        invalidate(s, snap)
    name = suite.suite_key(spec, root)
    batch = suite_batch(s, name)
    if batch is None:
        batch = s["pending_suites"][name] = dict(calls=[], generation=s["generation"],
                                                  gap=s["gap"], reports=[])
        s.setdefault("suites", {}).pop(name, None)
    # Denying a sibling can cancel the entire parallel tool group before PostToolUse.
    # The shell ledger has already rejected duplicate call IDs.
    batch["calls"].append(tool_stamp(e))


def suite_fact(report):
    # A new command id, time, wrapper or log digest does not add test coverage.
    return fingerprint(["suite", report["suite"], report.get("selection"), report["exit"]])


def finish_suite(s, e):
    spec = suite.classify(e.get("tool_input"))
    if not spec:
        return None
    name = suite.suite_key(spec, e["cwd"])
    batch = suite_batch(s, name)
    stamp = tool_stamp(e)
    if (not batch or stamp not in batch["calls"] or batch["generation"] != s["generation"]
            or batch["gap"] != s["gap"]):
        return None
    report = suite.receipt(spec, e.get("tool_response"), e["cwd"]) if complete_event(e) else None
    if report is not None:
        report["call"] = digest(e["tool_use_id"])[:16]
        if name == "unittest-root":
            report["suite"] = name
    batch["calls"].remove(stamp)
    batch["reports"].append(report)
    if batch["calls"]:
        return None
    del s["pending_suites"][name]
    reports = batch["reports"]
    # One failure or incomplete call dominates a concurrent success, in either order.
    # Unknown or malformed results cannot erase a known problem.
    def priority(item):
        if item is None:
            return 3, 0, ""
        if item["outcome"] == "defect":
            return 0, 0, item["call"]
        if item["exit"] not in (0, None):
            return 1, item["outcome"] == "environment", item["call"]
        if item["outcome"] == "empty":
            return 2, 0, item["call"]
        return (4 if item["outcome"] == "inconclusive" else 5), item["exit"] is not None, item["call"]

    report = min(reports, key=priority)
    failed = set(s.get("failed_suites", []))
    issues = s.setdefault("test_issues", {})
    if report is None:
        failed.add(name)
        issues.setdefault(name, "inconclusive")
        s["failed_suites"] = sorted(failed)
        return None
    if len(reports) > 1:
        report["overlapping_calls"] = len(reports)
    s.setdefault("suites", {})[name] = report
    if report["outcome"] == "passed":
        failed.discard(name)
        issues.pop(name, None)
    elif report["exit"] not in (None, 0) or report["outcome"] == "empty":
        failed.add(name)
        if issues.get(name) != "defect":
            issues[name] = report["outcome"]
    s["failed_suites"] = sorted(failed)
    if report["outcome"] == "passed":
        # A new call id or a timing line alone is not progress.
        return suite_fact(report)
    return None


def observation_digest(value):
    """Only explicit successful, final observations count as new evidence."""
    explicit = False
    if isinstance(value, dict):
        if suite.completed_code(value) != 0:
            return None
        explicit = True
        value = value.get("stdout") or value.get("output") or value.get("content")
    if not isinstance(value, str):
        return None
    # In the native client any stdout can look like a status header.
    # Only structured status fields can attest process completion.
    if not explicit or not value.strip():
        return None
    return digest(value.strip())


def confirmed_file(e, snap, root, *, state=None):
    """Some clients report only stdout. Verify literal file bytes, never infer exit status."""
    output = e.get("tool_response")
    if not isinstance(output, str) or (state is None and not output.strip()) or read_operand(e) is None:
        return None
    match = re.fullmatch(r"cat ([a-zA-Z0-9_./+-]+)", e["tool_input"]["command"])
    if not match:
        return None
    path = (Path(e["cwd"]) / match[1]).absolute()
    if not path.is_relative_to(root):
        return None
    relative = path.relative_to(root).as_posix()
    if state is None:
        recorded = snap.files.get(relative)
    elif state.get("target"):
        recorded = state["version"] if state["target"] == relative else None
    else:
        recorded = state["files"].get(digest(relative))
    actual = digest(output)
    if recorded in (actual, "100644:" + actual, "100755:" + actual):
        return digest(output.strip())
    return None


def record_read(s, a, e, root):
    """Keep content proof for each file independent of discovery commands."""
    response = e.get("tool_response")
    if not complete_event(e) or (not isinstance(response, str) and suite.completed_code(response) != 0):
        a["incomplete_read"] = True
        return
    command = e["tool_input"]["command"]
    if not command.startswith("cat "):
        a["discovery_only"] = True
        return
    if isinstance(response, dict):
        response = response.get("stdout", response.get("output", response.get("content")))
    # Only the same file on this assignment can repair a partial read. The full
    # current manifest is checked again by SubagentStop before accepting a verdict.
    file_id = digest((Path(e["cwd"]) / command[4:]).relative_to(root).as_posix())
    unresolved = set(a.get("unconfirmed_files", []))
    if (s["version"] == a["version"]
            and confirmed_file(e | {"tool_response": response}, None, root, state=s)):
        unresolved.discard(file_id)
        a["confirmed_read"] = True
        relation = ""
        if not s.get("target"):
            relation = ("added" if file_id not in s["base"] else
                        "unchanged" if s["base"][file_id] == s["files"][file_id] else "modified")
            relation = " File " + relation + " since task start."
        feedback = ("Checks confirmed these file bytes against the bound version. SHA-256 "
                    + digest(response) + "." + relation)
    else:
        unresolved.add(file_id)
        feedback = "File bytes unconfirmed. Re-read this exact file or request evidence. Do not approve."
    a["unconfirmed_files"] = sorted(unresolved)
    return context("PostToolUse", feedback)


def edit_intent(e):
    """Auto-start only on a matched edit pair, never on a shell observation alone."""
    if e.get("tool_name") in {"apply_patch", "Edit", "Write", "MultiEdit"}:
        return True
    if e.get("tool_name") != "Bash" or not isinstance(e.get("tool_input"), dict):
        return False
    command = e["tool_input"].get("command")
    return isinstance(command, str) and bool(re.search(
        r"(?:^|[;&|]\s*)(?:touch|mkdir|mv|cp|tee|rm|apply_patch)\s"
        r"|(?:^|\s)sed\s+-i|\.(?:write_text|write_bytes)\s*\("
        r"|(?:^|\s)>{1,2}\s*(?![&/\s])[^\s]+", command))


INSPECTION_ERRORS = (local_checks.SnapshotError, local_checks.CheckError)


def workspace_code(exc):
    if isinstance(exc, local_checks.NestedWorktree):
        return "nested-worktree"
    if isinstance(exc, local_checks.WorkspaceBusy):
        return "workspace-changing"
    if isinstance(exc, local_checks.CheckError):
        return "local-check"
    return "snapshot-incomplete"


def workspace_reason(code):
    detail = {
        "nested-worktree": "Nested Git worktree. Keep test scratch outside this project. "
                           "Do not ignore or delete unknown files.",
        "workspace-changing": "Workspace changed during inspection. Wait for writes to settle.",
        "snapshot-incomplete": "Cannot inspect the complete workspace. Check the index and file access.",
        "local-check": "Cannot complete the configured local check. Inspect the project check settings.",
        "context-changed": "Original Git root unavailable or changed. Start a fresh task.",
    }[code]
    return f"Checks deferred [{code}]. {detail} Recheck the stable version. No approval or push."


def workspace_gap(s, e, agent, exc):
    """Keep admission paired, never certify an incomplete view of the workspace."""
    code = workspace_code(exc)
    name = e["hook_event_name"]
    msg = workspace_reason(code)
    if s["phase"] == "standby" and name == "PostToolUse" and tool_stamp(e) in s.get("edits", []):
        s["phase"] = "work"
    invalidate(s, None)
    s["workspace_gap"] = code
    counts = s.setdefault("deferred", {})
    counts[code] = counts.get(code, 0) + 1
    if name == "PreToolUse":
        return deny(msg)
    if name == "Stop":
        s["phase"] = "blocked"
        return terminal(msg)
    if name == "SubagentStop":
        # A stale review cannot advance. Preserve the completion of a bound
        # worker, for which the parent must integrate and recheck all edits.
        child_stop(s, e, agent, digest(e["turn_id"]))
        return {"systemMessage": msg}
    if e.get("tool_name") in SPAWN:
        confirm(s, e)
    if e.get("tool_name") == "Bash" and not still_running(e):
        old = s.get("previous_suite_calls", [])
        if tool_stamp(e) in old:
            old.remove(tool_stamp(e))
    return context(name, msg)


def process(s, e, root, data, agent, turn, parent_turn):
    name = e["hook_event_name"]
    tool = e.get("tool_name")
    child = e.get("agent_id")
    a = s["agents"].get(agent)
    if name == "Interrupt" and not child:
        s.update(phase="blocked", push=False, critic=None, verifier=None)
        return {}
    if not s.get("target"):
        modules = local_checks.project_settings(root, data).get("unittest_modules", [])
        policy = suite.selection(modules)
        if s.setdefault("test_plan", policy) != policy:
            s.update(phase="blocked", push=False, critic=None, verifier=None, plan_changed=True)
            msg = "Project test selection changed. Start a fresh task. No approval or push."
            if name == "PreToolUse":
                return deny(msg)
            return terminal(msg) if name == "Stop" else {"systemMessage": msg}
    if name == "SubagentStart":
        return child_start(s, e, agent, turn) if child else {}
    worker_output = (child and a and a["role"] == "worker" and not a["done"]
                     and a["turn"] == turn and name == "PostToolUse")
    if child and name != "SubagentStop" and not worker_output:
        if name == "PreToolUse" and a and (a["done"] or "early" in a or s["phase"] == "blocked"):
            return deny("The assigned turn is no longer active.")
        if name == "PreToolUse" and (tool in SPAWN or outgoing(e)):
            return deny("Workers cannot dispatch another Checks cycle or publish.")
        if name == "PostToolUse" and tool == "Bash" and a and not a["done"] and a["role"] in REVIEWS:
            return record_read(s, a, e, root) or {}
        return {}
    if name != "SubagentStop" and not worker_output and parent_turn != turn:
        return deny("No active authorization in this turn.") if outgoing(e) else {}
    if name == "PreToolUse" and tool not in SPAWN and not outgoing(e):
        if e.get("tool_use_id") and edit_intent(e) and s["phase"] == "standby":
            s.setdefault("edits", []).append(tool_stamp(e))
        if e.get("tool_use_id") and tool == "Bash":
            spec = suite.classify(e.get("tool_input"))
            if spec and len(spec) == 3 and spec[2] != s.get("test_plan"):
                return deny("This selection does not match the configured project tests.")
            if spec and (
                    any(m["role"] in REVIEWS for m in s["pending"].values())
                    or any(m["role"] in REVIEWS and not m["done"] for m in s["agents"].values())):
                return deny("Wait for the active reviewer before collecting new test evidence.")
            start_suite(s, e, root, modules if not s.get("target") else ())
            if s["phase"] == "missing":
                s["collecting"][tool_stamp(e)] = [s["generation"], s["gap"]]
        return {}
    if name in {"PostToolUse", "PreToolUse"} and not e.get("tool_use_id"):
        return deny("Missing tool identity.") if name == "PreToolUse" else {}
    snap = snapshot(root, s.get("target"))
    if not s.get("target") and modules and (
            selected_pass(s) or name == "PostToolUse" and "unittest-selected" in s.get("pending_suites", {})):
        check_selection(root, modules, snap)
    edited = bool(s.pop("workspace_gap", None)) or snap.version != s["version"]
    if s["phase"] == "standby":
        # A concurrent edit seen on a passive shell read or Stop is not our assignment.
        if name == "PostToolUse" and edit_intent(e) and tool_stamp(e) in s.get("edits", []) and edited:
            s["phase"] = "work"
        elif name == "PreToolUse" and tool in SPAWN and role_from(e.get("tool_input")) in ("critic", "architect"):
            if role_from(e.get("tool_input")) == "architect":
                s.update(phase="architect", route="long")
            else:
                s["phase"] = "work"
        elif name == "PreToolUse" and tool in SPAWN and role_from(e.get("tool_input")):
            return deny("Begin with awc_architect for a long task or awc_critic after direct implementation.")
        else:
            return deny("No active authorization.") if name == "PreToolUse" and outgoing(e) else {}
    expired = edited and bool(s["critic"] or s["verifier"])
    if edited:
        invalidate(s, snap)
    if (not child and name == "PostToolUse" and tool == "Bash" and awaiting_results(s)
            and suite.classify(e.get("tool_input")) and still_running(e)):
        # A session handle is not a terminal result. There is no trusted link
        # from a later write_stdin call to this approval. Retain the barrier.
        return context(name, "Test still running. Wait for it to finish, then start a fresh task.")
    if not child and name == "PostToolUse" and tool == "Bash" and s.get("previous_suite_calls"):
        # Also handle a return that first revealed the edit. The admission
        # ledger has matched this exact parent, task, turn, call and command.
        stamp = tool_stamp(e)
        if stamp in s["previous_suite_calls"]:
            s["previous_suite_calls"].remove(stamp)
            if not edited:
                return {}
    previous_phase = s["phase"]
    if name == "SubagentStop":
        child_stop(s, e, agent, turn)
    if name == "PostToolUse" and tool in SPAWN:
        problem = confirm(s, e)
        if problem:
            return context(name, problem)
    if s["phase"] == "approved" and previous_phase != "approved" and not s.get("target"):
        s["reviewed_head"] = snap.head if snap.clean else None
        s["destination"] = local_checks.destination(root)
    if name == "PreToolUse":
        if outgoing(e):
            if (not diagnostics(s, snap, root, data, True) and permitted_push(s, e, snap, root)):
                s.update(push=False, sent=True)
                return {}  # Never grant a Codex permission.
            return deny("Push requires separate authorization, the approved destination, full commit ID and explicit target branch.")
        return dispatch(s, e, snap, root, data)
    if name == "PostToolUse":
        if edited:
            errors = diagnostics(s, snap, root, data, False)
            if errors:
                return context(name, "Local checks failed. Fix before review:\n" + "\n".join(errors))
            if worker_output:
                return context(name, "Version changed. Finish only your assignment and report the evidence to the parent.")
            # Keep the version signal for each edit. The initial guide already
            # describes the route. Repeat the next step only on a real reset.
            reset = " Approvals expired. " + guidance(s) if expired else ""
            return context(name, "Version changed." + reset + suite_hint(s, snap, root, data))
        test = finish_suite(s, e) if not child and tool == "Bash" else None
        if (not child and s["phase"] == "missing" and tool == "Bash" and complete_event(e)
                and s["collecting"].pop(tool_stamp(e), None) == [s["generation"], s["gap"]]):
            fact = confirmed_file(e, snap, root)
            limitation = "Confirmed file bytes only. No exit status inferred. " if fact else ""
            fact = fact or test
            if not suite.classify(e.get("tool_input")):
                fact = fact or observation_digest(e.get("tool_response"))
            if fact and fact not in s["seen"]:
                s["seen"].append(fact)
                observation = fingerprint([s["identity"], s["generation"], s["version"], s["gap"], fact])[:24]
                s["evidence"].append(observation)
                return context(name, limitation + "Pass this output to a new awc_verifier on the same version. "
                               "On approval it must cite this observation in JSON field observation: " + observation)
        if not child and tool == "Bash" and suite.classify(e.get("tool_input")) and not awaiting_results(s):
            if s.get("failed_suites") or unconfirmed_tests(s):
                return context(name, test_guidance(s))
        if not child and s["phase"] == "work" and s["route"] == "long" and s["workers"]:
            hint = suite_hint(s, snap, root, data)
            if hint:
                return context(name, hint)
    if name == "Stop":
        if s["phase"] == "blocked":
            return stop(s, e)
        errors = diagnostics(s, snap, root, data, True)
        if errors:
            s.update(phase="fix", critic=None, verifier=None)
        result = stop(s, e)
        if errors and "reason" in result:
            result["reason"] += "\n" + "\n".join(errors)
        return result
    return {}


def lint_event(s, e, cwd, data, agent, turn, parent_turn):
    """Optional local-only route. It cannot confer review or publication rights."""
    name = e["hook_event_name"]
    if name == "PreToolUse":
        if outgoing(e):
            return deny("Local lint is not approval to publish. Use the reviewed route.")
        if e.get("tool_name") in SPAWN and role_from(e.get("tool_input")):
            return deny("Use Checks: short or Checks: long for a reviewed task.")
    if (e.get("agent_id") or turn != parent_turn or name not in ("PreToolUse", "PostToolUse")
            or not e.get("tool_use_id") or not edit_intent(e)
            or e.get("permission_mode") not in {"default", "acceptEdits"}):
        return {}
    try:
        git = git_scope(cwd)
        root = early_lint.scope(cwd, git, data)
        if not root or digest(str(root)) != s["root"]:
            return {}
        findings = early_lint.observe(s, root, cwd, git is not None, e, data,
                                      fingerprint([agent, tool_stamp(e)]),
                                      complete_event(e) and not still_running(e))
    except (local_checks.CheckError, local_checks.SnapshotError, OSError, ValueError):
        if name == "PreToolUse":
            s.setdefault("missed_edits", []).append(tool_stamp(e))
            s["missed_edits"] = s["missed_edits"][-32:]
            return {}
        findings = None
    if tool_stamp(e) in s.get("missed_edits", ()):
        s["missed_edits"].remove(tool_stamp(e))
        findings = None
    if findings is None:
        return context(name, "Early lint incomplete. Check the environment or changed files. "
                       "No code defect established. The commit check runs separately.")
    if findings:
        hint = local_checks.linters.wrap_hint(findings)
        return context(name, "Early lint on edited files. " + hint + "Recheck before committing.\n"
                       + "\n".join(findings))
    return {}


def lint_receipt(db, task, agent, event, kind):
    """Deduplicate observations without persisting commands, paths or findings."""
    db.execute("INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?)",
               (task, "", "main", agent, kind, tool_stamp(event)))


def run(db, e, cwd, data):
    name = e["hook_event_name"]
    project, session, turn = map(digest, (str(cwd), e["session_id"], e["turn_id"]))
    scope = fingerprint([project, session])
    task = fingerprint([project, session, turn])
    actor = e.get("agent_id")
    agent = digest(actor) if actor else session
    if name == "PostModelRequest" and actor:
        return child_usage(db, e, scope, project, session, agent, turn)
    row = db.execute("SELECT id,turn,state FROM tasks WHERE project=? AND session=? AND active=1",
                     (project, session)).fetchone()
    if name in {"PreToolUse", "Stop"}:
        # A reported cwd change cannot remove an existing worker's restrictions.
        other = db.execute("SELECT 1 FROM tasks t LEFT JOIN bindings b ON t.id=b.task "
                           "WHERE t.session=? AND t.project<>? AND "
                           "((t.turn=? AND t.active=1) OR b.agent=? OR b.turn=?) LIMIT 1",
                           (session, project, turn, agent, turn)).fetchone()
        if other:
            reason = "The event belongs to another working directory. Return to the original task."
            return deny(reason) if name == "PreToolUse" else terminal(reason)
    if name == "PreToolUse":
        binding = db.execute("SELECT role, task, agent, turn FROM bindings WHERE session=? AND (agent=? OR turn=?)",
                             (scope, agent, turn)).fetchone()
        if binding:
            if not actor or binding[2:] != (agent, turn):
                return deny("Incomplete or mismatched delegation identity.")
            if e.get("tool_name") in SPAWN or outgoing(e):
                return deny("Delegated tasks cannot start another review chain or publish.")
            if binding[0] in READ_ONLY and read_operand(e) is None:
                return deny(READ_DENIAL)
            if not row or binding[1] != row[0]:
                return deny("This delegation is no longer active.")
        elif row and (actor or turn != row[1]):
            current = json.loads(row[2])
            if current["phase"] != "standby" or e.get("tool_name") in SPAWN or outgoing(e):
                return deny("Unidentified or stale tool call during an active Checks assignment.")
        # A plain commit may be the first shell call, even outside a Git review
        # (Arc). A refusal must go through audit_shell, before admitting edits.
        if (e.get("tool_name") == "Bash" and e.get("permission_mode") in {"default", "acceptEdits"}
                and (row or db.execute("SELECT 1 FROM prompts WHERE id=? AND enabled=1", (task,)).fetchone())):
            outcomes = []
            refusal = commit_lint.guard(e.get("tool_input"), cwd, data, git_scope, observe=outcomes.append)
            if ((outcomes or refusal) and row and not actor and turn == row[1]
                    and e.get("tool_use_id") and json.loads(row[2]).get("route") == "lint"):
                # Ambiguous commands and unavailable environments are not code findings.
                kind = outcomes[0] if outcomes else "CommitLintIncomplete"
                lint_receipt(db, row[0], agent, e, kind)
            if refusal:
                return deny(refusal)
    if name == "UserPromptSubmit":
        if actor:
            return {}
        prompt = e.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return {}
        lines = prompt.splitlines()
        if lines[0].startswith("AWC continuation. "):
            if row and json.loads(row[2]).get("resume") == digest(prompt):
                previous = json.loads(row[2])
                previous.pop("resume")
                previous["push"] = False
                db.execute("UPDATE tasks SET turn=?,state=? WHERE id=?", (turn, json.dumps(previous), row[0]))
            return {}
        if db.execute("SELECT 1 FROM prompts WHERE id=?", (task,)).fetchone():
            return {}
        previous = db.execute("SELECT id FROM prompts WHERE project=? AND session=? AND enabled=1",
                              (project, session)).fetchone()
        enabled = (not prompt.lstrip().startswith("/") and lines[0] != "Checks: off"
                   and e.get("permission_mode") in {"default", "acceptEdits"})
        route = {"Checks: short": "short", "Checks: long": "long"}.get(lines[0])
        text = re.fullmatch(r"Checks: text (.+)", lines[0])
        target = text[1] if text else None
        if target:
            route = "short"
        root = cwd if target else git_scope(cwd)
        lint_root = project_config = None
        if enabled and not route and prompt.strip() != "Checks: push origin HEAD":
            lint_root, project_config = early_lint.project_for_prompt(cwd, root, data)
            if project_config is None:
                # Match a one-turn opt-out. Never continue a prior approval.
                enabled = False
        # Snapshot before the first SQLite write. No global write lock during Git or lint.
        initial = snapshot(root, target) if enabled and route and root else None
        prior = None
        if enabled and previous and prompt.strip() == "Checks: push origin HEAD":
            prior = db.execute("SELECT state FROM tasks WHERE id=?", previous).fetchone()
            approved = json.loads(prior[0]) if prior else {}
            if approved.get("phase") == "approved" and not approved.get("target"):
                if not root or approved.get("root") != digest(str(root)):
                    raise local_checks.SnapshotError("Original Git root unavailable")
                current = snapshot(root)
                if (current.version != approved["version"] or not current.clean or
                        approved.get("reviewed_head") != current.head or
                        approved.get("destination") != local_checks.destination(root)):
                    invalidate(approved, current)
                    db.execute("UPDATE tasks SET state=? WHERE id=?", (json.dumps(approved), previous[0]))
        db.execute("UPDATE prompts SET enabled=-1 WHERE project=? AND session=?", (project, session))
        if row:
            retired = approved if prior and row[0] == previous[0] else json.loads(row[2])
            retired.update(base={}, files={}, target=bool(retired.get("target")), push=False)
            db.execute("UPDATE tasks SET active=0,state=? WHERE id=?", (json.dumps(retired), row[0]))
        db.execute("INSERT INTO prompts VALUES (?,?,?,?)", (task, project, session, enabled))
        if not enabled:
            return {}
        if prompt.strip() == "Checks: push origin HEAD":
            if (not prior or approved.get("binding_scheme") != "native-v1"
                    or approved.get("phase") != "approved" or not approved.get("reviewed_head")
                    or not approved.get("destination") or approved.get("target") or approved.get("sent")):
                return context(name, "Push blocked. No immediately preceding approved clean commit.")
            approved["push"] = True
            db.execute("UPDATE tasks SET turn=?,active=1,state=? WHERE id=?",
                       (turn, json.dumps(approved), previous[0]))
            return context(name, "Recheck the approved commit and destination. Use git push -- <effective-origin-URL> <full-commit-id>:refs/heads/<branch>. Never include credentials.")
        if not route:
            if lint_root:
                # Do not scan a repository, create reviewer assignments or grant an approval.
                state = fresh(local_checks.Snapshot("", {}, False, ""), "lint")
                state.update(identity=task, root=digest(str(lint_root)), phase="standby")
                db.execute("INSERT INTO tasks VALUES (?,?,?,?,1,?)",
                           (task, project, session, turn, json.dumps(state)))
                hint = early_lint.prompt_guidance(project_config, prompt, cwd=cwd)
                return context(name, hint) if hint else {}
            return context(name, GUIDE)
        if not initial:
            return context(name, "Checks blocked. No Git root here. Name one document with Checks: text report.md. No approval or push.")
        state = fresh(initial, route)
        state["identity"] = task
        state["target"] = target
        state["root"] = digest(str(root))
        hint = suite_hint(state, initial, root, data)
        db.execute("INSERT INTO tasks VALUES (?,?,?,?,1,?)",
                   (task, project, session, turn, json.dumps(state)))
        return context(name, GUIDE + "\nSelected route: " + route + "." + hint)
    if not row:
        # A late final model receipt can follow Stop. Restrict it to that exact
        # parent turn and never reopen, reassign or approve the completed task.
        if (name == "PostModelRequest" and not actor
                and e.get("thread_id", e["session_id"]) == e["session_id"]):
            late = db.execute("SELECT t.state FROM tasks t JOIN prompts p ON p.id=t.id "
                              "WHERE t.id=? AND t.turn=? AND t.active=0 AND p.enabled=1",
                              (task, turn)).fetchone()
            if late and (ended := json.loads(late[0])).get("route") == "lint":
                record_usage(db, task, ended, e, agent, "main")
            return {}
        # A tool or child event without an eligible direct prompt is never authorization.
        tool = e.get("tool_name")
        if db.execute("SELECT 1 FROM prompts WHERE id=? AND enabled=-2", (task,)).fetchone():
            msg = "Initial inspection failed. Start a fresh task after recovery. No approval or push."
            if name == "PreToolUse":
                return deny(msg)
            return terminal(msg) if name == "Stop" else {}
        if db.execute("SELECT 1 FROM prompts WHERE id=? AND enabled=0", (task,)).fetchone():
            return {}
        dispatch_role = role_from(e.get("tool_input")) if tool in SPAWN else None
        editing = name == "PreToolUse" and edit_intent(e)
        if (name == "PreToolUse" and not actor and (editing or dispatch_role in {"architect", "critic"})
                and not outgoing(e) and (root := git_scope(cwd))
                and e.get("permission_mode") in {"default", "acceptEdits"}
                and db.execute("SELECT 1 FROM prompts WHERE id=? AND enabled=1", (task,)).fetchone()
                and not db.execute("SELECT 1 FROM tasks WHERE id=?", (task,)).fetchone()):
            state = fresh(snapshot(root), "long" if dispatch_role == "architect" else "short")
            state["identity"] = task
            state["root"] = digest(str(root))
            if not dispatch_role:
                state["phase"] = "standby"
            db.execute("INSERT INTO tasks VALUES (?,?,?,?,1,?)",
                       (task, project, session, turn, json.dumps(state)))
            row = (task, turn, json.dumps(state))
        else:
            if (name == "PreToolUse" and dispatch_role in {"worker", "verifier"}
                    and db.execute("SELECT 1 FROM prompts WHERE id=? AND enabled=1", (task,)).fetchone()):
                return deny("No matching stage. First use awc_architect or implement directly and use awc_critic.")
            return deny("No directly authorized and reviewed task.") if name == "PreToolUse" and outgoing(e) else {}
    task, parent_turn, encoded = row
    state = json.loads(encoded)
    if state.get("binding_scheme") != "native-v1":
        reason = "This task predates native role binding. Start a new Checks task."
        if name == "PreToolUse":
            return deny(reason)
        if name == "Stop":
            return terminal(reason)
        return {}
    if state.get("route") == "lint":
        if name == "PostModelRequest":
            if not actor and turn == parent_turn and e.get("thread_id", e["session_id"]) == e["session_id"]:
                record_usage(db, task, state, e, agent, "main")
            return {}
        previous_check = state.get("last_lint")
        result = lint_event(state, e, cwd, data, agent, turn, parent_turn)
        if not actor and turn == parent_turn:
            if name == "PostToolUse" and e.get("tool_use_id"):
                check = state.get("last_lint")
                if check is not previous_check:
                    kind = "EarlyLintFinding" if check["findings"] else "EarlyLintClean"
                    lint_receipt(db, task, agent, e, kind)
                elif result:
                    lint_receipt(db, task, agent, e, "EarlyLintIncomplete")
            finished = name in ("Interrupt", "Stop")
            if finished:
                state.update(phase="interrupted" if name == "Interrupt" else "finished", edits={})
            # Shell admission/return and usage have their own journal entries.
            # A passive tool call does not also need to rewrite the task.
            updated = json.dumps(state)
            if finished or updated != encoded:
                db.execute("UPDATE tasks SET state=?,active=? WHERE id=?", (updated, not finished, task))
        return result
    root = cwd if state.get("target") else git_scope(cwd)
    if not root or state.get("root") != digest(str(root)):
        # A stale agent or turn must not revoke another task's approvals.
        bound = state["agents"].get(agent, {}).get("turn") == turn if actor else turn == parent_turn
        if bound and state.get("workspace_gap") != "context-changed":
            invalidate(state, None)
            state.update(phase="blocked", workspace_gap="context-changed")
            db.execute("UPDATE tasks SET state=? WHERE id=?", (json.dumps(state), task))
        if name == "PreToolUse":
            return deny("The working context changed. Start a new Checks task.")
        if name == "Stop":
            return terminal("Working context changed. No approval or push.")
        if name == "PostToolUse" and bound:
            return context(name, workspace_reason("context-changed"))
        return {}
    if actor and name != "SubagentStart":
        member = state["agents"].get(agent)
        if not member or member["turn"] != turn:
            return deny("Unbound or stale worker turn.") if name == "PreToolUse" and (member or binding) else {}
    if name == "SubagentStop" and not actor:
        return {}
    role = state["agents"].get(agent, {}).get("role", "other" if actor else "main")
    if name == "PreToolUse" and binding and binding[0] != role:
        return deny("The assigned role no longer matches this task.")
    supported = e.get("permission_mode") in {"default", "acceptEdits"}
    if name == "PreToolUse" and role in READ_ONLY:
        if not supported:
            return deny("Read-only role requires default or acceptEdits permission mode.")
        if not snapshot_read(e, state, member, root):
            return deny(READ_DENIAL)
    if name == "PostModelRequest":
        if e.get("thread_id") and e["thread_id"] != (actor or e["session_id"]):
            return {}
        if not actor and turn == parent_turn:
            record_usage(db, task, state, e, agent, role)
        return {}
    # The shell ledger has paired this return with an admitted read. A mode
    # change after admission must not hide an incomplete or mismatched result.
    read_return = name == "PostToolUse" and role in REVIEWS and e.get("tool_name") == "Bash"
    if not supported and not read_return:
        if name == "PreToolUse" and (outgoing(e) or e.get("tool_name") in SPAWN):
            return deny("Checks requires an active default or acceptEdits permission mode to dispatch or publish.")
        return {}
    if not actor and name not in ("SubagentStart", "SubagentStop") and turn != parent_turn:
        return deny("Wrong task turn.") if name == "PreToolUse" and outgoing(e) else {}
    ident = fingerprint([turn, e.get("tool_use_id"), state["generation"] if name == "Stop" else None])
    if name in {"PostToolUse", "SubagentStop", "SubagentStart"} and db.execute(
            "SELECT 1 FROM events WHERE task=? AND kind=? AND agent=? AND fingerprint=?",
            (task, name, agent, ident)).fetchone():
        return {}
    if name == "PreToolUse" and e.get("tool_name") in SPAWN and role_from(e.get("tool_input")):
        args = e["tool_input"]
        key = digest("/root/" + str(args.get("task_name", "")))
        if db.execute("SELECT 1 FROM bindings WHERE session=? AND path=?", (scope, key)).fetchone():
            return deny("Use a fresh task_name. An earlier dispatch already reserved this name.")
    if name == "SubagentStart" and actor:
        key = native_path(e)
        if key not in state["pending"] or role_from(e) != state["pending"][key]["role"]:
            return context(name, "Checks cannot match the native role or saved session to this assignment. "
                           "Do not review, approve or modify files. Report the missing binding.")
        pending = state["pending"][key]
        if (pending.get("expected", agent) != agent or agent == session or turn == parent_turn
                or pending.get("origin") != parent_turn):
            return context(name, "Native child identity mismatch. Do not act on this task.")
        cursor = db.execute("UPDATE OR IGNORE bindings SET agent=?,turn=? "
                            "WHERE session=? AND path=? AND task=? AND agent IS NULL",
                            (agent, turn, scope, key, task))
        if cursor.rowcount != 1:
            return context(name, "Role identity ambiguous. Do not review or modify the artifact.")
    if name == "SubagentStop" and role in READ_ONLY and db.execute(
            "SELECT 1 FROM shell_calls WHERE task=? AND agent=? AND "
            "(decision='entered' OR (decision='pass' AND returned=0)) LIMIT 1",
            (task, agent)).fetchone():
        # A cancelled call must not back an approval. A fresh reviewer can retry.
        member = state["agents"][agent]
        member["incomplete_read"] = True
    try:
        result = process(state, e, root, data, agent, turn, parent_turn)
    except INSPECTION_ERRORS as exc:
        result = workspace_gap(state, e, agent, exc)
    if name == "PreToolUse" and e.get("tool_name") in SPAWN and not result:
        for key, item in state["pending"].items():
            db.execute("INSERT OR IGNORE INTO bindings VALUES (?,?,?,?,NULL,NULL)",
                       (scope, key, task, item["role"]))
    if name == "Stop" and result.get("decision") == "block":
        result["reason"] += " Reference " + fingerprint([task, turn, state["returns"]])[:24]
        state["resume"] = digest(result["reason"])
    role = state["agents"].get(agent, {}).get("role", role)
    db.execute("INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?)",
               (task, state["version"], role, agent, name, ident))
    finished = not actor and (name == "Interrupt" or (name == "Stop" and "decision" not in result))
    if finished:
        # Per-file deltas are for in-progress checks only. Keep the final version and receipts.
        state.update(base={}, files={})
        if state.get("target"):
            state["target"] = True
    db.execute("UPDATE tasks SET state=?,active=? WHERE id=?", (json.dumps(state), not finished, task))
    return result


def audit_shell(db, event, cwd, data):
    """Keep admission and completion distinct, even when run() denies early."""
    name = event["hook_event_name"]
    if name not in ("PreToolUse", "PostToolUse") or event.get("tool_name") != "Bash":
        return run(db, event, cwd, data)
    session = digest(event["session_id"])
    row = db.execute("SELECT id,turn,state FROM tasks WHERE project=? AND session=? AND active=1",
                     (digest(str(cwd)), session)).fetchone()
    if not row:
        # A first edit may itself open a standby task. Record its admission in
        # the same transaction so parallel edits cannot lose their pairing.
        answer = run(db, event, cwd, data)
        if (name == "PreToolUse" and not answer and not event.get("agent_id")
                and event.get("tool_use_id") and edit_intent(event)):
            turn = digest(event["turn_id"])
            task = fingerprint([digest(str(cwd)), session, turn])
            db.execute("INSERT INTO shell_calls SELECT id,?,?,?,'pass',0 FROM tasks "
                       "WHERE id=? AND active=1",
                       (session, fingerprint([turn, event["tool_use_id"]]), tool_stamp(event), task))
        return answer
    task, parent_turn, encoded = row
    state = json.loads(encoded)
    turn = digest(event["turn_id"])
    child = event.get("agent_id")
    agent = digest(child) if child else session
    member = state["agents"].get(agent)
    if ((not child and turn != parent_turn)
            or child and (not member or member["turn"] != turn or member["done"])):
        return run(db, event, cwd, data)
    if not event.get("tool_use_id"):
        if name == "PreToolUse":
            return deny("Missing shell call identity.")
        return delivery_gap(db, task, state)
    params = (task, agent, fingerprint([turn, event["tool_use_id"]]))
    stamp = tool_stamp(event)
    prior = db.execute("SELECT stamp,decision,returned FROM shell_calls "
                       "WHERE task=? AND agent=? AND call=?", params).fetchone()
    if name == "PreToolUse":
        if prior:
            return deny("Duplicate shell call ID. Use a fresh call.")
        # Commit before the handler, with no global write lock held during Git or Ruff.
        db.execute("INSERT INTO shell_calls VALUES (?,?,?,?,'entered',0)", (*params, stamp))
        db.commit()
        answer = run(db, event, cwd, data)
        refused = answer.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
        db.execute("UPDATE shell_calls SET decision=? WHERE task=? AND agent=? AND call=?",
                   ("deny" if refused else "pass", *params))
        return answer
    if not prior and state["phase"] == "standby":
        return run(db, event, cwd, data)
    if not prior or prior[:2] != (stamp, "pass"):
        return delivery_gap(db, task, state)
    if prior[2]:
        return {}
    answer = run(db, event, cwd, data)
    db.execute("UPDATE shell_calls SET returned=1 WHERE task=? AND agent=? AND call=?", params)
    return answer


def delivery_gap(db, task, state):
    state.update(phase="blocked", delivery_gap=True, push=False, critic=None, verifier=None)
    db.execute("UPDATE tasks SET state=? WHERE id=?", (json.dumps(state), task))
    return context("PostToolUse", "Shell result has no matching Checks admission. Approval withheld.")


def failed_start(db, event, cwd, exc):
    """Consume an unsuccessful request. No prior approval may be reused on retry."""
    project, session, turn = map(digest, (str(cwd), event["session_id"], event["turn_id"]))
    task = fingerprint([project, session, turn])
    code = workspace_code(exc)
    reason = workspace_reason(code) + " Initial inspection failed. Start a fresh task after recovery."
    db.rollback()
    if event["hook_event_name"] == "PreToolUse":
        db.execute("UPDATE prompts SET enabled=-2 WHERE id=? AND enabled=1", (task,))
        return deny(reason)
    previous = db.execute(
        "SELECT id,state FROM tasks WHERE project=? AND session=? AND "
        "(active=1 OR id IN (SELECT id FROM prompts WHERE project=? AND session=? AND enabled=1))",
        (project, session, project, session)).fetchall()
    for key, encoded in previous:
        state = json.loads(encoded)
        state.update(phase="blocked", workspace_gap=code, base={}, files={}, target=bool(state.get("target")),
                     push=False, critic=None, verifier=None, reviewed_head=None, destination=None)
        db.execute("UPDATE tasks SET active=0,state=? WHERE id=?", (json.dumps(state), key))
    db.execute("UPDATE prompts SET enabled=-1 WHERE project=? AND session=?", (project, session))
    db.execute("INSERT INTO prompts VALUES (?,?,?,-2)", (task, project, session))
    return context("UserPromptSubmit", reason)


def handle(event, data):
    if not all(isinstance(event.get(k), str) and event[k].strip()
               for k in ("cwd", "session_id", "turn_id", "hook_event_name")):
        return deny("Incomplete event identity.") if event.get("hook_event_name") == "PreToolUse" else {}
    root = Path(event["cwd"]).resolve(strict=True)
    file = data / "checks.sqlite3"
    worktree = git_scope(root)
    data_root = data.resolve()
    if (file.is_symlink() or data.is_symlink() or root.is_relative_to(data_root)
            or worktree is not None and data_root.is_relative_to(worktree)
            or data.stat().st_uid != os.getuid() or data.stat().st_mode & 0o022
            or file.exists() and (not file.is_file() or file.stat().st_uid != os.getuid()
                                  or file.stat().st_mode & 0o022 or file.stat().st_nlink != 1)):
        raise ValueError("Invalid plugin data directory")
    # A configured non-Git root may contain a separate Git checkout or
    # differ from the event's cwd. Match the canonical data path's ancestors
    # without probing other projects. An unlisted HOME may contain Codex data.
    projects = local_checks.read_scope(data)["projects"]
    if any(str(p) in projects for p in (data_root, *data_root.parents)):
        raise ValueError("Plugin data inside the configured project")
    if not file.exists():
        fd = os.open(file, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    # A session serializes its own handlers. Only short SQL transactions contend
    # across sessions. A single advisory-lock file serves every project.
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(data / "checks.lock", flags, 0o600), "r+b") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("Invalid plugin lock")
        key = int(fingerprint([str(root), event["session_id"]])[:14], 16)
        fcntl.lockf(lock, fcntl.LOCK_EX, 1, key)
        with closing(sqlite3.connect(file, timeout=5)) as db:
            db.executescript(SCHEMA)
            with db:
                try:
                    return audit_shell(db, event, root, data)
                except INSPECTION_ERRORS as exc:
                    # The normal active-task path handles inspection failures in
                    # run(). This covers initial snapshots and explicit push turns.
                    if event["hook_event_name"] not in ("UserPromptSubmit", "PreToolUse") or event.get("agent_id"):
                        raise
                    return failed_start(db, event, root, exc)
