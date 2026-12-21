"""Post-edit diagnostics for explicitly configured projects."""
from __future__ import annotations

import hashlib
import re
import time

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


def _names(root, cwd, event, git):
    args = event.get("tool_input")
    paths = []
    if isinstance(args, dict):
        target = args.get("file_path") or args.get("path")
        if isinstance(target, str):
            paths.append(target)
        if event.get("tool_name") == "apply_patch":
            args = args.get("patch") or args.get("input") or args.get("command")
    if event.get("tool_name") == "apply_patch" and isinstance(args, str):
        paths.extend(re.findall(r"^\*\*\* (?:Add File|Update File|Move to): (.+)$", args, re.M))
    if paths:
        for name in paths:
            candidate = cwd / name
            if (candidate.is_relative_to(root) and ".." not in candidate.parts
                    and not any(p.casefold() == ".git" for p in candidate.parts)):
                yield candidate.relative_to(root).as_posix()
    elif git:
        # A shell edit need not name one path. Limit discovery to the change
        # set and compare before/after hashes. Never enumerate an Arc mount.
        for args in (("ls-files", "-z", "--modified", "--others", "--exclude-standard"),
                     ("diff", "--cached", "--no-renames", "--no-ext-diff",
                      "--no-textconv", "--name-only", "-z")):
            yield from (path.decode() for path in local._paths(local._git(root, *args, timeout=3)))


def capture(root, cwd, git, event, project, projects):
    paths = set()
    for path in _names(root, cwd, event, git):
        if not local.applies(project, path, early=True):
            continue
        # A parent project must not supply policy for a nested configured root.
        if any(str(p) in projects for p in (root / path).parents if p != root and p.is_relative_to(root)):
            continue
        paths.add(path)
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
