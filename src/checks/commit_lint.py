"""Read-only lint of plain Git and Arc index commits reported by Codex."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import subprocess
import time

import local_checks as local


CANDIDATE = "Commit candidate is ambiguous. "
INDEX = "Commit index unavailable or incomplete. Check the repository and staged files, then retry."
CHANGED = "Commit index or lint configuration changed during lint. Retry on a stable candidate."
ENVIRONMENT = "Commit lint environment unavailable. Check the selected tools and config, then retry."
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


def _commands(command):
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


def _arc(root, deadline, *args):
    # Bound a single VCS response. A huge index listing or blob is an
    # incomplete check, not a reason to run the hook out of memory.
    with subprocess.Popen(["arc", *args], cwd=root, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            output = bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while selector.select(_remaining(deadline)):
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        if proc.wait(timeout=_remaining(deadline)):
                            raise ValueError
                        return bytes(output)
                    output.extend(chunk)
                    if len(output) > MAX_ARC_BYTES:
                        raise ValueError
                raise TimeoutError
        finally:
            if proc.poll() is None:
                proc.kill()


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
        if mode in (b"100644", b"100755") and local.applies(project, path):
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
    command = ["git", "-c", "core.fsmonitor=false", "-C", str(root), "cat-file", "--batch"]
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
        if entry.get("status") in ("deleted", "removed") or not local.applies(project, path):
            continue
        if (entry.get("type") != "file" or entry.get("status") not in ("new file", "added", "modified")
                or path in files):
            raise ValueError
        files[path] = None
    return files


def _config_matches(root, vcs, data, settings, deadline):
    if not settings:
        return True
    _, config = settings
    if config is None:
        return True
    configured = local.project_settings(root, data).get("config")
    if not isinstance(configured, str):
        return False
    raw = Path(configured)
    if raw.is_relative_to(root) or config.is_relative_to(root):
        # A local symlink must not silently turn into an external config.
        if raw != config:
            return False
        spec = ":" + config.relative_to(root).as_posix()
        staged = (local._git(root, "cat-file", "blob", spec, timeout=_remaining(deadline))
                  if vcs == "git" else _arc(root, deadline, "show", spec))
        return staged == config.read_bytes()
    return True


def _check(root, vcs, data, project, deadline, observe=None):
    listing = _git_files if vcs == "git" else _arc_files
    files = listing(root, deadline, project)
    if not files:
        return None
    settings = local._ruff_settings(root, data, project=local.selected(project, files))
    if not _config_matches(root, vcs, data, settings, deadline):
        return CHANGED
    identity = local.lint_identity(root, data, project=project, paths=files)
    if not identity or local.project_settings(root, data) != project:
        return CHANGED
    diagnostics = []
    observed = {}
    batch = {}
    staged = _git_blobs(root, files, deadline) if vcs == "git" else None
    remaining = local.MAX_INPUT_BYTES
    for path in files:
        if staged is not None:
            source = staged[path]
        else:
            source = _arc(root, deadline, "show", ":" + path)
            observed[path] = hashlib.sha256(source).digest()
            remaining -= len(source)
            if remaining < 0:
                return INDEX
        if settings and Path(path).suffix in local.RUFF_SUFFIXES:
            findings, _ = local.run_ruff(root, settings, {path}, source=source, timeout=_remaining(deadline))
            diagnostics.extend(findings)
        if local.linters.applies(project, path):
            batch[path] = source
        if len(diagnostics) >= local.DIAGNOSTIC_LIMIT:
            break
    if len(diagnostics) < local.DIAGNOSTIC_LIMIT:
        diagnostics.extend(local.extra_checks(root, project, batch, deadline=deadline))
    if files != listing(root, deadline, project):
        return CHANGED
    # Arc name-status does not contain immutable blob IDs.
    for path, digest in observed.items():
        if hashlib.sha256(_arc(root, deadline, "show", ":" + path)).digest() != digest:
            return CHANGED
    if (identity != local.lint_identity(root, data, paths=files)
            or not _config_matches(root, vcs, data, settings, deadline)):
        return CHANGED
    if observe:
        observe("CommitLintFinding" if diagnostics else "CommitLintClean")
    if diagnostics:
        tools = "project lint" if batch else "Ruff"
        visible = diagnostics[:local.DIAGNOSTIC_LIMIT]
        hint = local.linters.wrap_hint(visible)
        if hint:
            return (f"Commit blocked by {tools}. " + hint
                    + "Recheck, stage only the intended changes, then retry the commit.\n"
                    + "\n".join(visible))
        return (f"Commit blocked by {tools}. Fix and stage the affected files, then retry.\n"
                + "\n".join(visible))
    return None


def _project(vcs, target, data, git_scope):
    if vcs == "git":
        root = git_scope(target)
        if root and local.has_lint(local.project_settings(root, data)):
            return root
        return None
    # Arc may be a large mount with no Git worktree or active review.
    return next((p for p in (target, *target.parents)
                 if local.has_lint(local.project_settings(p, data))), None)


def guard(tool_input, cwd, data, git_scope, *, observe=None):
    """Return a refusal or defer to the ordinary workflow and native permissions."""
    if not isinstance(tool_input, dict) or not os.path.lexists(data / "local_checks.json"):
        return None
    # Leave headroom for the hook's own bookkeeping within its 30 s limit.
    deadline = time.monotonic() + 18
    try:
        for vcs, directory, issue in _commands(tool_input.get("command")):
            work = tool_input.get("workdir") or tool_input.get("cwd") or "."
            if not isinstance(work, str):
                return CANDIDATE + "Provide a working directory as a path."
            base = (cwd / work).resolve(strict=True)
            target = (base / directory).resolve(strict=True)
            root = _project(vcs, target, data, git_scope)
            if issue is not None and (root or _project(vcs, base, data, git_scope)):
                return (CANDIDATE + issue + " Only for an intended full staged commit, "
                        f"verify the index and run {vcs} commit -m alone with a literal message.")
            if root is None:
                continue
            if not target.is_dir():
                return CANDIDATE + "The selected working directory is not a directory."
            if vcs == "arc":
                actual = Path(_arc(target, deadline, "root").decode().rstrip("\n"))
                if not actual.is_absolute() or actual.resolve(strict=True) != root:
                    return INDEX
            elif any(k in os.environ for k in ("GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE",
                                             "GIT_COMMON_DIR", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")):
                return CANDIDATE + "Git environment overrides may select a different index or worktree."
            project = local.project_settings(root, data)
            if not local.has_lint(project):
                return CHANGED
            return _check(root, vcs, data, project, deadline, observe)
    except (local.CheckError, FileNotFoundError, PermissionError):
        return ENVIRONMENT
    except (local.SnapshotError, OSError, subprocess.SubprocessError, ValueError):
        return INDEX
    return None
