"""Small, opt-in post-edit checks. These messages never authorize a commit."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat
import time

import local_checks as local


def project_for_prompt(cwd, git_root, data):
    """Match an explicitly configured worktree, including non-Git workspaces."""
    settings = local.read_settings(data)
    roots = (git_root,) if git_root else (cwd, *cwd.parents)
    for root in roots:
        project = local.project_settings(root, data, settings=settings)
        if project:
            return (root if project.get("review") == "off" else None), project
    # None as the second value means the owner excluded unlisted scopes.
    return None, None if settings.get("unlisted") == "off" else {}


def scope(cwd, git_root, data):
    return project_for_prompt(cwd, git_root, data)[0]


_EDIT = re.compile(
    r"(?i)(?:(?:please|пожалуйста)[,\s]+)?"
    r"(?:fix|edit|update|change|refactor|implement|modify|add|create|"
    r"исправь|поправь|измени|обнови|добавь|реализуй|создай|доработай)\b"
)


def _edit_target(head):
    """Require one unambiguous relative Python target in the edit instruction."""
    # Do not silently drop a second target on another line or after a period.
    if "?" in head or len(re.findall(r"(?i)\.py[iw]?\b", head)) != 1:
        return None
    first = head.split("\n", 1)[0].strip()
    clauses = re.split(r"(?<=[.!?])\s+", first, maxsplit=2)
    instruction = clauses[0]
    if not _EDIT.match(instruction):
        # Permit a brief introductory sentence, but not another file or a
        # question followed by an example.
        if (len(clauses) < 2 or not instruction.endswith(".") or len(instruction) > 140
                or re.search(r"[/:\\]|\.\w|(?i:\b(?:example|пример|review|explain)\b)", instruction)):
            return None
        instruction = clauses[1]
    if not _EDIT.match(instruction):
        return None
    tokens = [s.rstrip(".,!?;:").strip("'\"()[]`«»") for s in instruction.split()]
    targets = [s for s in tokens if re.search(r"\.\w+$", s) or "/" in s or "\\" in s]
    if len(targets) != 1:
        return None
    target, = targets
    if re.fullmatch(r"(?:\./)?(?:[\w-][\w.-]*/){0,7}[\w-]+(?:\.[\w-]+)*\.py[iw]?", target):
        return Path(target)
    return None


def _local_target(cwd, path):
    """Bounded metadata checks only. Do not follow links or enter nested repositories."""
    current = cwd
    try:
        for component in path.parts:
            current = current / component
            mode = current.lstat().st_mode
            if stat.S_ISLNK(mode):
                return False
            if stat.S_ISDIR(mode) and os.path.lexists(current / ".git"):
                return False
    except FileNotFoundError:
        return True  # A request to create a file.
    except OSError:
        return False
    return stat.S_ISREG(mode)


def prompt_guidance(project, prompt, *, cwd=None):
    """Optional hint, never permission. Do not copy prompt, paths or arbitrary settings."""
    if project.get("review") != "off" or project.get("prompt_guidance") is not True:
        return ""
    # Prefer a missed hint to adding context to unrelated requests.
    if len(prompt) > 2048:
        return ""
    head = prompt.lstrip()
    target = _edit_target(head)
    if target is None or (cwd is not None and not _local_target(cwd, target)):
        return ""
    chosen = local.selected(project, [target])
    tools = chosen.get("linters", {})
    rules = []
    if "flake8" in tools:
        limit = tools["flake8"].get("max_line_length")
        length = f"{limit} characters" if limit else "isolated default (usually 79 characters)"
        rules.append(f"Flake8 E501 line limit: {length}.")
        if re.search(r"(?i)\b(?:literals?|strings?|constants?|text|value of|"
                     r"констант\w*|текст\w*|литерал\w*|строк\w*)\b", head):
            rules.append("For strings, preserve the exact runtime value, including spaces. "
                         "Wrap with adjacent literals only when allowed. Never reflow fixed source or bytes.")
    if "ruff" in chosen:
        rules.append("Ruff is enabled. Keep public re-exports intact when fixing unused imports.")
    if "mypy" in tools:
        rules.append("mypy strict mode." if tools["mypy"].get("strict") else "mypy is enabled.")
    if "pyright" in tools:
        rules.append("Pyright mode: " + tools["pyright"].get("mode", "basic") + ".")
    if not rules:
        return ""
    return "Project checks for Python: " + " ".join(rules) + " Recheck fixes before committing."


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


def _fingerprints(files):
    return {hashlib.sha256(p.encode()).hexdigest(): hashlib.sha256(b).hexdigest()
            for p, b in files.items()}


def observe(state, root, cwd, git, event, data, key, completed):
    """Pair a real edit with its return. Persist hashes only, never source text."""
    before = event["hook_event_name"] == "PreToolUse"
    pending = state.setdefault("edits", {})
    previous = pending.pop(key, None) if not before else None
    if not before and (previous is None or not completed):
        return []
    project = local.project_settings(root, data)
    if project.get("review") != "off" or not project.get("early", True):
        return []
    paths = {p for p in _names(root, cwd, event, git) if local.applies(project, p, early=True)}
    files = local.read_sources(root, paths)
    if before:
        # Cancelled tools may never report a return.
        if len(pending) >= 32:
            pending.pop(next(iter(pending)))
        pending[key] = _fingerprints(files)
        return []
    updated = local.changed(previous, {p: hashlib.sha256(b).hexdigest() for p, b in files.items()})
    if not updated:
        return []
    selected = {p: files[p] for p in updated}
    deadline = time.monotonic() + 15
    results = []
    active = local.selected(project, selected, early=True)
    settings = local._ruff_settings(root, data, project=active)
    if settings:
        for path, content in selected.items():
            if Path(path).suffix not in local.RUFF_SUFFIXES:
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise local.CheckError("Early check timed out")
            findings, _ = local.run_ruff(root, settings, {path}, source=content, timeout=remaining)
            results.extend(findings)
            if len(results) >= local.DIAGNOSTIC_LIMIT:
                break
    if len(results) < local.DIAGNOSTIC_LIMIT:
        results.extend(local.extra_checks(root, project, selected, deadline=deadline, early=True))
    if selected != local.read_sources(root, selected) or local.project_settings(root, data) != project:
        raise local.WorkspaceBusy("Edited input changed again")
    state["last_lint"] = {"submitted": len(selected), "findings": len(results)}
    return results[:local.DIAGNOSTIC_LIMIT]
