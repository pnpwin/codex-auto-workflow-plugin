"""Post-edit diagnostics for explicitly configured projects."""
from __future__ import annotations

import hashlib
import re
import shlex
import time

from commit_lint import SHELL_PART
import local_checks as local


def scope(cwd, git_root, data, settings=None):
    """Match an explicitly configured worktree, including non-Git workspaces."""
    settings = settings if settings is not None else local.read_scope(data)
    roots = (git_root,) if git_root else (cwd, *cwd.parents)
    for root in roots:
        project = local.project_settings(root, data, settings=settings)
        if local.has_lint(project):
            return root
    return None


def targets(event):
    """Only paths attributable to this tool call. Never scan other sessions' edits."""
    tool, args = event.get("tool_name"), event.get("tool_input")
    if tool in {"Bash", "exec_command"} and isinstance(args, dict):
        command = args.get("command", args.get("cmd"))
        # Skip possible shell comments. A redirection in a comment names no edit.
        if not isinstance(command, str) or ">" not in command or "#" in command:
            return []
        parts = [m for m in SHELL_PART.finditer(command.strip()) if m[1]]
        if len(parts) != 1 or parts[0][1] not in {">", ">>"}:
            return []
        try:
            head = shlex.split(command.strip()[:parts[0].start()])
            tail = shlex.split(command.strip()[parts[0].end():])
        except ValueError:
            return []
        if head and head[0] in ("printf", "echo") and len(tail) == 1 and re.fullmatch(r"[\w ./+-]+", tail[0]):
            return tail
        return []
    if tool not in {"apply_patch", "Edit", "Write", "MultiEdit"}:
        return []
    if isinstance(args, dict):
        path = args.get("file_path") or args.get("path")
        if isinstance(path, str):
            return [path]
        args = args.get("patch") or args.get("input") or args.get("command")
    if tool == "apply_patch" and isinstance(args, str):
        return re.findall(r"^\*\*\* (?:Add File|Update File|Move to): (.+)$", args, re.M)
    return []


def capture(root, cwd, names, project, projects):
    paths = set()
    for name in names:
        candidate = cwd / name
        if not candidate.is_relative_to(root) or ".." in candidate.parts:
            continue
        path = candidate.relative_to(root)
        if any(part.casefold() == ".git" for part in path.parts):
            continue
        if not local.applies(project, path, early=True):
            continue
        if any(str(p) in projects for p in candidate.parents if p != root and p.is_relative_to(root)):
            continue
        paths.add(path.as_posix())
    return local.read_sources(root, paths)


def fingerprints(files):
    return {hashlib.sha256(p.encode()).hexdigest(): hashlib.sha256(b).hexdigest()
            for p, b in files.items()}


def check(root, project, data, files, previous):
    """None means no applicable change. An empty list means the tools ran cleanly."""
    sources = {path: content for path, content in files.items()
               if previous.get(hashlib.sha256(path.encode()).hexdigest()) != hashlib.sha256(content).hexdigest()}
    if not sources:
        return None
    deadline = time.monotonic() + 15
    active = local.selected(project, sources, early=True)
    settings = local.ruff_settings(root, active)
    identity = local.lint_identity(root, active, settings)
    findings = local.check_sources(root, active, settings, sources, deadline=deadline, ruff_timeout=15)
    if (sources != local.read_sources(root, sources) or local.project_settings(root, data) != project
            or identity != local.lint_identity(root, active, local.ruff_settings(root, active))):
        raise local.WorkspaceBusy("Edited input or lint configuration changed again")
    return findings
