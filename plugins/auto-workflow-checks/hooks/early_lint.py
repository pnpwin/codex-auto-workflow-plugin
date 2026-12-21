"""Post-edit diagnostics for named changes in a single workspace."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import shlex
import time

from commit_lint import SHELL_PART, verify_arc_mount
import discovery
import local_checks as local


def scope(cwd, git_root, data, settings=None):
    """A nested worktree always owns its rules."""
    settings = settings if settings is not None else local.read_scope(data)
    root = git_root or local.boundary(cwd)[0]
    if root:
        return root
    for root in (cwd, *cwd.parents):
        if str(root) in settings["projects"]:
            return root
    return discovery.folder(cwd)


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


def worktrees(root, cwd, names):
    """Split a named multi-root edit before reading any project configuration."""
    groups = {}
    if not root and cwd != Path.home().resolve():
        return groups
    for name in names:
        workspace = root or cwd
        target = cwd / name
        owner = root
        if not target.is_relative_to(workspace):
            # An explicitly named sibling checkout can own its own edit. Do
            # not infer standalone files, hidden folders or relative escapes.
            if (not root or not Path(name).is_absolute() or root.parent == root.parent.parent
                    or not target.is_relative_to(root.parent)):
                continue
            workspace, owner = root.parent, None
        parts = target.relative_to(workspace).parts
        if not parts or any(part.casefold() in {"..", ".git", ".arc", ".codex"} for part in parts):
            continue
        if not owner and parts[0].startswith("."):
            continue
        # Inspect only literal ancestors. In particular do not resolve directory
        # links into other projects, even if a nested worktree exists there.
        current = workspace
        for part in parts[:-1]:
            current /= part
            if current.is_symlink():
                break
            if local.marker(current):
                owner = current
        else:
            if owner:
                groups.setdefault(owner, []).append(name)
    if len(groups) > 16:
        raise discovery.Incomplete("Too many worktrees in one edit.")
    return groups


def capture(root, cwd, names, project, projects):
    paths = set()
    for name in names:
        candidate = cwd / name
        if not candidate.is_relative_to(root) or ".." in candidate.parts:
            continue
        path = candidate.relative_to(root)
        if any(part.casefold() == ".git" for part in path.parts):
            continue
        applicable = (local.applies(project, path, early=True) if project
                      else discovery.supported(path, arc=(root / ".arcadia.root").is_file()))
        if not applicable:
            continue
        if any(str(p) in projects for p in candidate.parents if p != root and p.is_relative_to(root)):
            continue
        paths.add(path.as_posix())
    return local.read_sources(root, paths)


def fingerprints(files):
    return {hashlib.sha256(p.encode()).hexdigest(): hashlib.sha256(b).hexdigest()
            for p, b in files.items()}


def check(root, project, data, files, previous, *, deadline=None):
    """None means no applicable change. An empty list means the tools ran cleanly."""
    sources = {path: content for path, content in files.items()
               if previous.get(hashlib.sha256(path.encode()).hexdigest()) != hashlib.sha256(content).hexdigest()}
    if not sources:
        return None
    if deadline is None:
        deadline = time.monotonic() + 15

    def read(names):
        return local.read_sources(root, names, limit=discovery.MAX_RULE_BYTES)

    if project:
        active = local.selected(project, sources, early=True)
        settings = local.ruff_settings(root, active)
        identity = local.lint_identity(root, active, settings)
        findings = discovery.check_policy(root, active, settings, sources, read, deadline=deadline, early=True)
        if identity != local.lint_identity(root, active, local.ruff_settings(root, active)):
            raise local.WorkspaceBusy("Lint configuration changed")
    else:
        arc = local.boundary(root)[1] == "arc"
        if arc:
            verify_arc_mount(root, root, deadline)
        findings = discovery.check(root, data, sources, read, early=True, arc=arc, deadline=deadline)
    if sources != local.read_sources(root, sources) or local.project_settings(root, data, early=True) != project:
        raise local.WorkspaceBusy("Edited input or lint configuration changed again")
    return findings
