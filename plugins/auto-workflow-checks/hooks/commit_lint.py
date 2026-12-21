"""Read-only lint of plain Git and Arc index commits reported by Codex."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import selectors
import shlex
import subprocess
import time

import discovery
import local_checks as local


CANDIDATE = "Commit candidate is ambiguous. "
INDEX = "Commit index unavailable or incomplete. Check the repository and staged files, then retry."
CHANGED = "Commit index or lint configuration changed during lint. Retry on a stable candidate."
ENVIRONMENT = "Commit lint environment unavailable. Check the selected tools and config, then retry."
INCOMPLETE = "CommitLintIncomplete"
MAX_ARC_BYTES = 16 * 1024 * 1024


def _plain(args):
    """Only flags known to leave selection up to the current index."""
    words = iter(args)
    for word in words:
        if word in ("-m", "--message", "-F", "--file", "-qm", "-qF"):
            if next(words, None) is None:
                return False
        elif word in ("-q", "--quiet", "-s", "--signoff", "--no-edit", "--allow-empty",
                      "--allow-empty-message", "--no-gpg-sign", "-n", "--no-verify", "-v", "--verbose"):
            continue
        elif not word.startswith(("-m", "-F", "--message=", "--file=")):
            return False
    return True


# Preserve quoted operators in messages. shlex alone discards this distinction.
SHELL_PART = re.compile(r"""'[^']*'|"(?:[^"\\]|\\.)*"|\\.|([;&|()<>\n]+)|[$`]""", re.DOTALL)


def commands(command):
    """Yield the VCS, directory and an optional fixed reason. Never echo the command."""
    if not isinstance(command, str) or "commit" not in command:
        return
    command = command.strip()
    segments = []
    start = 0
    literal = True
    for part in SHELL_PART.finditer(command):
        if part[1]:
            segments.append(command[start:part.start()])
            start = part.end()
        elif not part[0].startswith("'") and re.search(r"[$`]|\\\n", part[0]):
            literal = False
    segments.append(command[start:])
    cwd = Path(".")
    for segment in segments:
        issue = None
        if len(segments) != 1:
            issue = "Separate the commit from other commands and redirections."
        elif not literal:
            issue = "The shell input contains an expansion or line continuation."
        try:
            args = shlex.split(segment)
        except ValueError:
            match = re.search(r"\b(git|arc)\s+commit\b", segment)
            if match:
                yield match[1], cwd, "Check the shell quoting."
            continue
        while args and (args[0] in ("command", "env", "rtk") or re.match(r"^\w+=", args[0])):
            if "=" in args[0]:
                issue = "An inline environment override can change the candidate."
            args.pop(0)
        if not args:
            continue
        if args[0] == "cd" and len(args) >= 2:
            cwd /= args[-1]
            continue
        executable = args.pop(0)
        vcs = Path(executable).name
        if vcs not in ("git", "arc"):
            continue
        directory = cwd
        while vcs == "git" and len(args) >= 2 and args[0] in ("-C", "-c"):
            if args[0] == "-C":
                directory /= args[1]
            else:
                issue = "A Git configuration override can change the candidate."
            args = args[2:]
        if not args or args[0] != "commit":
            if args and args[0].startswith("-") and "commit" in args:
                yield vcs, directory, "Unsupported options before commit."
            continue
        flags = args[1:]
        if issue is None and flags in (["--dry-run"], ["--help"], ["-h"]):
            continue
        if issue is None and executable != vcs:
            issue = "Cannot match this executable path to the configured tool."
        if issue is None and not _plain(flags):
            issue = "Unsupported commit options or paths. Preserve the requested commit scope."
        yield vcs, directory, issue


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return min(remaining, 10)


def _arc(root, deadline, *args, cwd=None):
    command = [local.vcs_executable("arc", root), *args]
    env = {k: os.environ[k] for k in ("USER", "LOGNAME", "TMPDIR", "HOME") if k in os.environ}
    env.update(PATH=os.defpath, LC_ALL="C")
    try:
        code, stdout, _ = local.linters.bounded_process(
            "Arc", command, cwd or root, min(deadline, time.monotonic() + 10), env,
            output_limit=MAX_ARC_BYTES,
        )
    except local.linters.LintError as exc:
        raise local.SnapshotError("Arc could not read the index") from exc
    if code:
        raise local.SnapshotError("Arc could not read the index")
    return stdout


def _git_files(root, deadline, project):
    # With rename detection off, a move has a deletion and a destination.
    # Object IDs bind every input to one immutable blob, even on an unborn branch.
    raw = local._git(root, "diff", "--cached", "--raw", "--no-abbrev", "--no-renames",
                     "--no-ext-diff", "--no-textconv", "-z", "--", timeout=_remaining(deadline))
    fields = local._paths(raw)
    files = {}
    if len(fields) % 2:
        raise ValueError
    for meta, name in zip(fields[::2], fields[1::2]):
        _, mode, _, oid, status = meta.split()
        if status == b"D":
            continue
        if status not in (b"A", b"M", b"T") or mode not in local.FILE_MODES | {b"160000"}:
            raise ValueError
        path = name.decode()
        local._parts(path)
        applies = local.applies(project, path) if project else discovery.supported(path)
        if mode in (b"100644", b"100755") and applies:
            if not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", oid) or path in files:
                raise ValueError
            files[path] = oid.decode()
    return files


def _read_blob(fd, selector, oid, remaining, deadline):
    """Read exactly one cat-file --batch record, including binary or empty blobs."""
    data = bytearray()
    size = None
    while size is None or len(data) < size + 1:
        if not selector.select(_remaining(deadline)):
            raise TimeoutError
        chunk = os.read(fd, 65536 if size is not None else 128 - len(data))
        if not chunk:
            raise ValueError("truncated Git object")
        data.extend(chunk)
        if size is None:
            end = data.find(b"\n")
            if end < 0:
                if len(data) >= 128:
                    raise ValueError("bad Git object header")
                continue
            found, kind, length = data[:end].split(b" ")
            if (end >= 128 or found != oid or kind != b"blob" or not length.isdigit()
                    or (len(length) > 1 and length.startswith(b"0"))):
                raise ValueError("unexpected Git object")
            size = int(length)
            if size > remaining:
                raise ValueError("Git index exceeds lint budget")
            del data[:end + 1]
    if len(data) != size + 1 or data[-1] != 10:
        raise ValueError("bad Git object terminator")
    data.pop()
    return bytes(data)


def _send_oid(fd, key, deadline):
    """Keep the request side of the pipe within the same overall deadline."""
    data = key + b"\n"
    while data:
        _remaining(deadline)
        try:
            written = os.write(fd, data)
        except BlockingIOError:
            with selectors.DefaultSelector() as writable:
                writable.register(fd, selectors.EVENT_WRITE)
                if not writable.select(_remaining(deadline)):
                    raise TimeoutError
        else:
            if not written:
                raise ValueError("closed Git request pipe")
            data = data[written:]


def _git_blobs(root, files, deadline):
    """One bounded reader per commit. Send only a validated object ID at a time."""
    command = local.git_command(root, "cat-file", "--batch")
    sources = {}
    remaining = local.MAX_INPUT_BYTES
    with subprocess.Popen(command, env=local.git_environment(), stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                os.set_blocking(proc.stdin.fileno(), False)
                for path, oid in files.items():
                    # _git_files has rejected non-hex IDs and unsupported modes.
                    key = oid.encode("ascii")
                    _send_oid(proc.stdin.fileno(), key, deadline)
                    source = _read_blob(proc.stdout.fileno(), selector, key, remaining, deadline)
                    remaining -= len(source)
                    sources[path] = source
                proc.stdin.close()
                if not selector.select(_remaining(deadline)) or os.read(proc.stdout.fileno(), 1):
                    raise ValueError("unexpected trailing Git data")
                if proc.wait(timeout=_remaining(deadline)):
                    raise ValueError("Git object reader failed")
        finally:
            if proc.poll() is None:
                proc.kill()
    return sources


def _arc_files(root, deadline, project):
    raw = _arc(root, deadline, "diff", "--cached", "--name-status", "--json")
    diff = json.loads(raw)
    if not isinstance(diff, list) or len(diff) != 1 or not isinstance(diff[0], dict):
        raise ValueError
    names = diff[0].get("names")
    if not isinstance(names, list):
        raise ValueError
    files = {}
    for entry in names:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ValueError
        path = entry["path"]
        local._parts(path)
        applies = local.applies(project, path) if project else discovery.supported(path, arc=True)
        if entry.get("status") in ("deleted", "removed") or not applies:
            continue
        if (entry.get("type") != "file" or entry.get("status") not in ("new file", "added", "modified")
                or path in files):
            raise ValueError
        files[path] = None
    return files


def _git_rules(root, deadline, names, cache):
    """Resolve tracked rules from stage zero, even when they are absent on disk."""
    if not names:
        return {}
    if sum(len(os.fsencode(name)) + 1 for name in names) > 96 * 1024:
        raise discovery.Incomplete("Too many configuration paths for Git.")
    raw = local._git(root, "--literal-pathspecs", "ls-files", "--stage", "-z", "--",
                     *sorted(names), timeout=_remaining(deadline))
    ids = {}
    for item in local._paths(raw):
        meta, path = item.split(b"\t", 1)
        name = path.decode()
        mode, oid, stage = meta.split()
        if (name not in names or mode not in (b"100644", b"100755") or stage != b"0"
                or not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", oid)):
            raise discovery.Incomplete("Unsupported or unmerged project configuration in the Git index.")
        ids[name] = oid.decode()
    # Re-list the index on every read so replacements and deletions are visible.
    # Git objects are immutable. Reuse the bytes only for the same object ID.
    missing = {name: oid for name, oid in ids.items() if oid not in cache}
    if missing:
        for name, content in _git_blobs(root, missing, deadline).items():
            cache[missing[name]] = content
    return {name: cache[oid] for name, oid in ids.items()}


def _arc_rules(root, deadline, names):
    """Query only explicit candidate paths. An empty path list would enumerate Arcadia."""
    if not names:
        return {}
    if (sum(len(os.fsencode(n)) + 1 for n in names) > 96 * 1024
            or any(not n.isprintable() or any(c in n for c in "*?[]") for n in names)):
        raise discovery.Incomplete("Unsupported configuration path list for Arc.")
    listed = _arc(root, deadline, "ls-files", "--cached", "--", *sorted(names))
    files = {}
    remaining = discovery.MAX_RULE_BYTES
    for path in listed.decode().splitlines():
        if path not in names or path in files:
            raise discovery.Incomplete("Unexpected Arc configuration listing.")
        files[path] = _arc(root, deadline, "show", ":" + path)
        remaining -= len(files[path])
        if remaining < 0:
            raise discovery.Incomplete("Arc lint configuration exceeds the size limit.")
    return files


def verify_arc_mount(root, target, deadline):
    """Mount marker files alone are insufficient to enable the native toolchain."""
    try:
        actual = Path(_arc(root, deadline, "root", cwd=target).decode().rstrip("\n"))
        if actual.is_absolute() and actual.resolve(strict=True) == root:
            return
    except (OSError, ValueError, local.CheckError, local.SnapshotError, subprocess.SubprocessError):
        pass
    raise discovery.Incomplete("Arc index unavailable. Check the Arc client and active mount.")


def _check(root, vcs, data, project, deadline):
    listing = _git_files if vcs == "git" else _arc_files
    files = listing(root, deadline, project)
    if not files:
        return None, None
    active = local.selected(project, files)
    settings = local.ruff_settings(root, active)
    identity = local.lint_identity(root, active, settings)
    if local.project_settings(root, data) != project:
        return CHANGED, INCOMPLETE
    if vcs == "git":
        sources = _git_blobs(root, files, deadline)
    else:
        sources = {}
        remaining = local.MAX_INPUT_BYTES
        for path in files:
            source = _arc(root, deadline, "show", ":" + path)
            remaining -= len(source)
            if remaining < 0:
                return INDEX, INCOMPLETE
            sources[path] = source
    cache = {}

    def read(names):
        if vcs == "git":
            return _git_rules(root, deadline, names, cache)
        return _arc_rules(root, deadline, names)

    if project:
        diagnostics = discovery.check_policy(root, active, settings, sources, read, deadline=deadline)
    else:
        diagnostics = discovery.check(root, data, sources, read, early=False,
                                      arc=vcs == "arc", deadline=deadline)
    if files != listing(root, deadline, project):
        return CHANGED, INCOMPLETE
    # Arc name-status does not contain immutable blob IDs.
    if vcs == "arc":
        for path, source in sources.items():
            if _arc(root, deadline, "show", ":" + path) != source:
                return CHANGED, INCOMPLETE
    if (local.project_settings(root, data) != project
            or identity != local.lint_identity(root, active, local.ruff_settings(root, active))):
        return CHANGED, INCOMPLETE
    if diagnostics is None:
        return None, None
    if not diagnostics:
        return None, "CommitLintClean"
    tools = "project lint" if not project or active.get("linters") else "Ruff"
    hint = local.linters.diagnostic_hint(diagnostics)
    advice = (hint + "Recheck, stage only the intended changes, then retry the commit."
              if hint else "Fix and stage the affected files, then retry.")
    return f"Commit blocked by {tools}. {advice}\n" + "\n".join(diagnostics), "CommitLintFinding"


def _project(vcs, target, data, git_scope):
    if vcs == "git":
        return git_scope(target)
    root, detected = local.boundary(target)
    if detected == "arc":
        return root
    # Keep explicit bindings for Arc clients without mount markers.
    return next((p for p in (target, *target.parents)
                 if local.has_lint(local.project_settings(p, data))), None)


# Desktop supplies scoped HTTP options to hooks. These cannot select a different
# index. The preflight still removes all inherited Git settings before running Git.
_TRANSPORT_KEY = re.compile(
    r"(?:credential\.\S+\.(?:helper|usehttppath)|http\.\S+\.(?:proactiveauth|followredirects))",
    re.IGNORECASE | re.ASCII,
)


def _git_overrides_candidate():
    if any(name in os.environ for name in ("GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE",
                                           "GIT_COMMON_DIR", "GIT_CONFIG_PARAMETERS")):
        return True
    # Bound the scan by the actual environment, never by an untrusted count.
    entries = sum(k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")) for k in os.environ)
    count, leftover = divmod(entries, 2)
    if leftover or os.environ.get("GIT_CONFIG_COUNT", "0") != str(count):
        return True
    return any(f"GIT_CONFIG_VALUE_{i}" not in os.environ
               or not _TRANSPORT_KEY.fullmatch(os.environ.get(f"GIT_CONFIG_KEY_{i}", ""))
               for i in range(count))


def guard(candidates, work, cwd, data, git_scope):
    """Return a refusal and a local outcome, only counting known projects."""
    deadline = time.monotonic() + 18
    root = None
    if not isinstance(work, str):
        return CANDIDATE + "Provide a working directory as a path.", None
    try:
        base = (cwd / work).resolve(strict=True)
        for vcs, directory, issue in candidates:
            target = (base / directory).resolve(strict=True)
            root = _project(vcs, target, data, git_scope)
            if issue is not None and (root or _project(vcs, base, data, git_scope)):
                reason = (CANDIDATE + issue + " Only for an intended full staged commit, "
                          f"verify the index and run {vcs} commit -m alone with a literal message.")
                return reason, INCOMPLETE if root else None
            if root is None:
                continue
            location = data.resolve()
            if location.is_relative_to(root) or root.is_relative_to(location):
                return ENVIRONMENT, INCOMPLETE
            if not target.is_dir():
                return CANDIDATE + "The selected working directory is not a directory.", INCOMPLETE
            if vcs == "arc":
                try:
                    verify_arc_mount(root, target, deadline)
                except discovery.Incomplete as exc:
                    return str(exc), None
            elif _git_overrides_candidate():
                return CANDIDATE + "Git environment overrides may select a different index or worktree.", INCOMPLETE
            project = local.project_settings(root, data)
            return _check(root, vcs, data, project, deadline)
    except discovery.Incomplete as exc:
        return f"Commit lint incomplete. {exc} No code defect established.", INCOMPLETE if root else None
    except local.WorkspaceBusy:
        return CHANGED, INCOMPLETE if root else None
    except (local.CheckError, FileNotFoundError, PermissionError):
        return ENVIRONMENT, INCOMPLETE if root else None
    except (local.SnapshotError, OSError, subprocess.SubprocessError, ValueError):
        return INDEX, INCOMPLETE if root else None
    return None, None
