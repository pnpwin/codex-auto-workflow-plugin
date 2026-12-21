"""Trusted project lint policy and shared checks for captured source bytes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import time
from pathlib import Path

if __package__:
    from . import linters
else:
    import linters


class SnapshotError(RuntimeError):
    """The workspace could not be inspected completely."""


class WorkspaceBusy(SnapshotError):
    """Files or Git state moved during a single inspection."""


class CheckError(RuntimeError):
    """The selected local check could not be completed."""


FILE_MODES = {b"100644", b"100755", b"120000"}
RUFF_SUFFIXES = {".py", ".pyi", ".pyw", ".ipynb"}
DIAGNOSTIC_LIMIT = linters.DIAGNOSTIC_LIMIT
MAX_SETTINGS_BYTES = 64 * 1024
MAX_INPUT_BYTES = 16 * 1024 * 1024
PILOT_RUFF = Path("tools/ruff-0.14.10/bin/ruff")
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW


def marker(path):
    if os.path.lexists(path / ".git"):
        return "git"
    if os.path.lexists(path / ".arc") and (path / ".arcadia.root").is_file():
        return "arc"
    return None


def boundary(cwd):
    """Find the nearest VCS ancestor without enumerating directories or entering HOME."""
    home = Path.home().resolve()
    for path in (cwd, *cwd.parents):
        if path in (home, path.parent):
            break
        if kind := marker(path):
            return path, kind
    return None, None


_NPM_SCRIPTS = {
    "pyright": "pyright/index.js",
    "eslint": "eslint/bin/eslint.js",
    "biome": "@biomejs/biome/bin/biome",
}


def _manager_tool(binary, target, tool):
    """Allow a named linter only inside its standard Git-installed release."""
    home = Path.home().resolve()
    if tool in ("ruff", "flake8", "black", "isort", "mypy"):
        manager = home / ".pyenv"
        versions = manager / "versions"
        version = r"[0-9]+\.[0-9]+\.[0-9]+t?"
    elif tool == "node" or tool in _NPM_SCRIPTS:
        manager = home / ".nvm"
        versions = manager / "versions/node"
        version = r"v[0-9]+\.[0-9]+\.[0-9]+"
    else:
        return False
    if not binary.is_relative_to(versions):
        return False
    parts = binary.relative_to(versions).parts
    if not parts or not re.fullmatch(version, parts[0]):
        return False
    release = versions / parts[0]
    entry = release / "bin" / tool
    if binary != entry or target != entry:
        if tool not in _NPM_SCRIPTS:
            return False
        # A global npm launcher points directly to its own script in this release.
        script = release / "lib/node_modules" / _NPM_SCRIPTS[tool]
        if target != script or binary not in (entry, script):
            return False
        if binary == entry and os.readlink(entry) not in (str(script), os.path.relpath(script, entry.parent)):
            return False
    for directory in {binary.parent, target.parent}:
        if boundary(directory) != (manager, "git"):
            return False
        while directory != home:
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022:
                return False
            directory = directory.parent
    return True


def installed_directory(directory):
    info = directory.stat()
    if info.st_uid not in (0, os.getuid()) or info.st_mode & stat.S_IWOTH:
        return False
    if info.st_mode & stat.S_IWGRP and directory not in (Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        return False
    owner, _ = boundary(directory)
    if owner is None:
        return True
    # Homebrew's prefix itself can be a Git checkout.
    return (owner in (Path("/opt/homebrew"), Path("/usr/local"))
            and (directory == owner / "bin" or directory.is_relative_to(owner / "Cellar")
                 or directory.is_relative_to(owner / "Caskroom")))


def installed_tool(binary, root, *, executable=True, lint_tool=None):
    target = binary.resolve(strict=True)
    if (not binary.is_absolute() or ".." in binary.parts or binary.is_relative_to(root)
            or target.is_relative_to(root) or (executable and not os.access(target, os.X_OK))):
        return False
    info = target.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o6022:
        return False
    directory = binary.parent.resolve(strict=True)
    if directory.is_relative_to(root):
        return False
    return (all(installed_directory(p) for p in {directory, target.parent})
            or (lint_tool is not None and _manager_tool(binary, target, lint_tool)))


def vcs_executable(name: str, root: Path) -> str:
    """Resolve the selected client before changing cwd. Never substitute another client."""
    for directory in os.get_exec_path():
        if not Path(directory).is_absolute():
            raise CheckError("VCS requires absolute search paths")
        binary = Path(directory) / name
        if not binary.is_file() or not os.access(binary, os.X_OK):
            continue
        if not installed_tool(binary, root):
            raise CheckError("VCS must be installed outside the project")
        return str(binary.resolve(strict=True))
    raise CheckError("VCS is not available")


def git_command(root, *args):
    return [vcs_executable("git", root), "-c", "core.fsmonitor=false", "-C", str(root), *args]


def git_environment():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    return env


def _git(root: Path, *args: str, timeout: float = 10) -> bytes:
    try:
        code, stdout, _ = linters.bounded_process(
            "Git", git_command(root, *args), None, time.monotonic() + timeout,
            git_environment(), output_limit=MAX_INPUT_BYTES,
        )
    except (OSError, linters.LintError) as exc:
        raise SnapshotError(f"Git {args[0]} could not complete") from exc
    if code:
        raise SnapshotError(f"Git {args[0]} exited with code {code}")
    return stdout


def _parts(path: str) -> list[str]:
    parts = path.split("/")
    if any(part in {"", ".", ".."} or part.casefold() == ".git" for part in parts):
        raise SnapshotError("unsupported relative path in workspace")
    return parts


def _paths(output: bytes) -> list[bytes]:
    if not output:
        return []
    if not output.endswith(b"\0"):
        raise SnapshotError("incomplete Git path list")
    return output[:-1].split(b"\0")


def _parent_fd(root_fd: int, parts: list[str]) -> int | None:
    fd = os.dup(root_fd)
    try:
        for directory in parts:
            child = os.open(directory, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            for marker in (".git", ".arcadia.root"):
                try:
                    os.stat(marker, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                # Stay within one worktree, even on a named edit from its parent.
                os.close(fd)
                return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns,
    )


def read_scope(data: Path) -> dict:
    """Read the project map from plugin data without inspecting configured tools."""
    settings_file = data / "local_checks.json"
    try:
        fd = os.open(settings_file, FILE_FLAGS)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o022 or info.st_nlink != 1):
                raise CheckError(
                    "local_checks.json must be a user-owned regular file without shared write access or links"
                )
            contents = stream.read(MAX_SETTINGS_BYTES + 1)
            if _stamp(os.fstat(fd)) != _stamp(info):
                raise CheckError("local_checks.json changed while loading")
        if len(contents) > MAX_SETTINGS_BYTES:
            raise CheckError("local_checks.json is too large")
        settings = json.loads(contents.decode("utf-8"))
    except FileNotFoundError:
        return {"projects": {}}
    except (OSError, ValueError) as exc:
        raise CheckError("local_checks.json is unreadable or invalid") from exc
    projects = settings.get("projects") if isinstance(settings, dict) else None
    if not isinstance(projects, dict):
        raise CheckError("local_checks.json must define a projects object")
    return settings


def project_settings(root: Path, data: Path, *, settings=None, early=False) -> dict:
    projects = (read_scope(data) if settings is None else settings)["projects"]
    if str(root) not in projects:
        return {}
    if data.resolve().is_relative_to(root.resolve()):
        raise CheckError("Plugin data must be outside the configured project")
    project = projects[str(root)]
    allowed = {"ruff", "config", "linters", "early"}
    if (not isinstance(project, dict) or set(project) - allowed
            or "config" in project and "ruff" not in project
            or "early" in project and type(project["early"]) is not bool):
        raise CheckError("invalid project settings")
    try:
        linters.validate(project)
    except linters.LintError as exc:
        raise CheckError("invalid project lint selection") from exc
    # A timing preference alone must never mask automatic commit checks.
    # The 0.1.2 pilot binding only identified the old private Ruff install.
    if not has_lint(project) or project == {"ruff": str(data / PILOT_RUFF), "early": True}:
        return {"early": False} if early and project.get("early") is False else {}
    return project


def has_lint(project: dict) -> bool:
    return "ruff" in project or bool(project.get("linters"))


def selected(project: dict, paths, *, early=False) -> dict:
    """Keep environment checks local to the tools that can actually run."""
    if early and not project.get("early", True):
        return {}
    suffixes = {Path(p).suffix for p in paths}
    subset = {}
    if "ruff" in project and not suffixes.isdisjoint(RUFF_SUFFIXES):
        subset["ruff"] = project["ruff"]
        if "config" in project:
            subset["config"] = project["config"]
    for name, options in project.get("linters", {}).items():
        if (not suffixes.isdisjoint(linters.SUFFIXES[name])
                and (not early or options.get("early", name in linters.EARLY_LINTERS))):
            subset.setdefault("linters", {})[name] = options
    return subset


def applies(project: dict, path: str, *, early=False) -> bool:
    return ((not early or project.get("early", True))
            and (("ruff" in project and Path(path).suffix in RUFF_SUFFIXES)
                 or linters.applies(project, path, early=early)))


def ruff_settings(root: Path, project: dict) -> tuple[Path, Path | None] | None:
    if "ruff" not in project:
        return None

    executable = project.get("ruff")
    config = project.get("config")
    if not isinstance(executable, str) or not Path(executable).is_absolute():
        raise CheckError("configure an absolute Ruff executable")
    if config is not None and (not isinstance(config, str) or not Path(config).is_absolute()):
        raise CheckError("configure an absolute Ruff configuration file")
    binary = Path(executable)
    if not installed_tool(binary, root, lint_tool="ruff"):
        raise CheckError("Ruff must be installed outside the configured worktree")
    if config is None:
        return binary.resolve(), None
    # Keep the lexical path for a project file. An unstaged symlink or
    # deletion must not redirect a read of the staged configuration.
    path = Path(config)
    if ".." in path.parts or (not path.is_relative_to(root) and path.resolve() != path):
        raise CheckError("Ruff configuration must have a stable location")
    return binary.resolve(), path


def lint_identity(root: Path, project: dict, settings) -> str:
    """Bind the policy and executables. Rules.verify separately binds config bytes."""
    identity = hashlib.sha256()
    identity.update(json.dumps(project, sort_keys=True).encode())
    try:
        identity.update(linters.identity(root, project).encode())
    except linters.LintError as exc:
        raise CheckError("Configured linter is unavailable") from exc
    if settings:
        path = settings[0]
        identity.update(os.fsencode(path) + b"\0")
        fd = os.open(path, FILE_FLAGS)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise CheckError("Ruff must be a regular file")
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                identity.update(block)
            if _stamp(os.fstat(stream.fileno())) != _stamp(info):
                raise CheckError("Ruff settings changed")
    return identity.hexdigest()


def _single_line(value: str, limit: int) -> str:
    printable = "".join(char if char.isprintable() else " " for char in value)
    return printable if len(printable) <= limit else printable[:limit - 1] + "…"


def _diagnostics(root: Path, files: set[str], result: subprocess.CompletedProcess) -> list[str]:
    if result.returncode not in {0, 1}:
        raise CheckError(f"Ruff exited with code {result.returncode}")
    try:
        records = json.loads(result.stdout)
        if not isinstance(records, list) or bool(records) != (result.returncode == 1):
            raise ValueError
        diagnostics = set()
        for item in records:
            filename = Path(item["filename"])
            path = filename.relative_to(root).as_posix() if filename.is_absolute() else filename.as_posix()
            line = item["location"]["row"]
            code = item["code"]
            message = item["message"]
            if path not in files or type(line) is not int or line < 1:
                raise ValueError
            if (code is not None and not isinstance(code, str)) or not isinstance(message, str):
                raise ValueError
            diagnostics.add(
                f"{_single_line(path, 200)}:{line}: "
                f"{_single_line(code or 'syntax', 32)} {_single_line(message, 240)}"
            )
    except (KeyError, TypeError, ValueError) as exc:
        raise CheckError("Ruff returned incomplete or unexpected diagnostics") from exc
    ordered = sorted(diagnostics)
    if len(ordered) > DIAGNOSTIC_LIMIT:
        return ordered[:DIAGNOSTIC_LIMIT] + [f"{len(ordered) - DIAGNOSTIC_LIMIT} more Ruff diagnostics"]
    return ordered


def run_ruff(root, settings, files, *, source, timeout=15):
    """Send only the captured bytes. Ruff uses the name for rule selection."""
    from tempfile import TemporaryFile

    executable, config = settings
    # Keep the no-config baseline stable across Ruff releases. A project
    # configuration owns the entire selection when present.
    args = ["--config", str(config)] if config is not None else ["--isolated", "--select", "E4,E7,E9,F"]
    path, = files
    args += ["--no-respect-gitignore", "--stdin-filename", str(root / path), "-"]
    command = [
        str(executable), "check", "--no-fix", "--no-fix-only", "--no-cache",
        "--force-exclude", "--output-format", "json", *args,
    ]
    deadline = time.monotonic() + timeout
    try:
        with TemporaryFile() as stdin:
            stdin.write(source)
            stdin.seek(0)
            code, stdout, _ = linters.bounded_process(
                "Ruff", command, root, deadline, {"PATH": os.defpath, "LC_ALL": "C"},
                stdin=stdin,
            )
    except (OSError, linters.LintError) as exc:
        raise CheckError("Ruff could not complete") from exc
    return _diagnostics(root, files, subprocess.CompletedProcess(command, code, stdout)), code


def read_sources(root: Path, paths, *, limit=MAX_INPUT_BYTES) -> dict[str, bytes]:
    """Take a bounded copy of named, regular files. Never follow workspace links."""
    result = {}
    root_fd = os.open(root, DIRECTORY_FLAGS)
    try:
        for path in sorted(set(paths)):
            parts = _parts(path)
            try:
                parent = _parent_fd(root_fd, parts[:-1])
                if parent is None:
                    continue
                try:
                    info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    fd = os.open(parts[-1], FILE_FLAGS, dir_fd=parent)
                finally:
                    os.close(parent)
            except (FileNotFoundError, NotADirectoryError):
                continue
            with os.fdopen(fd, "rb") as stream:
                if _stamp(os.fstat(fd)) != _stamp(info) or not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise WorkspaceBusy("Input changed before lint")
                if info.st_size > limit:
                    raise CheckError("Too many bytes for a local check")
                content = stream.read(limit + 1)
                if len(content) != info.st_size or _stamp(os.fstat(fd)) != _stamp(info):
                    raise WorkspaceBusy("Input changed during lint")
            result[path] = content
            limit -= len(content)
    finally:
        os.close(root_fd)
    return result


def check_sources(root, project, settings, sources, *, deadline, ruff_timeout):
    """Run the selected adapters against the same captured bytes."""
    if not sources:
        return []
    findings = []
    if settings:
        for path, content in sources.items():
            if Path(path).suffix not in RUFF_SUFFIXES:
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CheckError("Ruff check timed out")
            reports, _ = run_ruff(root, settings, {path}, source=content,
                                  timeout=min(remaining, ruff_timeout))
            findings.extend(reports)
            if len(findings) >= DIAGNOSTIC_LIMIT:
                return findings[:DIAGNOSTIC_LIMIT]
    try:
        findings.extend(linters.run(root, project, sources, deadline=deadline))
    except linters.LintError as exc:
        raise CheckError("Configured check could not complete") from exc
    return findings[:DIAGNOSTIC_LIMIT]
