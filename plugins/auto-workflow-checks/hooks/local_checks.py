"""Read-only workspace fingerprints and opt-in local lint checks."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

if __package__:
    from . import linters
else:
    import linters


class SnapshotError(RuntimeError):
    """The workspace could not be inspected completely."""


class WorkspaceBusy(SnapshotError):
    """Files or Git state moved during a single inspection."""


class NestedWorktree(SnapshotError):
    """Git reported an opaque repository instead of reviewable files."""


class CheckError(RuntimeError):
    """The selected local check could not be completed."""


@dataclass(frozen=True)
class Snapshot:
    version: str
    files: dict[str, str]
    clean: bool
    head: str


@dataclass(frozen=True)
class WorkFile:
    mode: bytes
    oid: bytes
    digest: str


FILE_MODES = {b"100644", b"100755", b"120000"}
RUFF_SUFFIXES = {".py", ".pyi", ".pyw", ".ipynb"}
DIAGNOSTIC_LIMIT = 20
MAX_SETTINGS_BYTES = 64 * 1024
MAX_INPUT_BYTES = 16 * 1024 * 1024
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW


def git_environment():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_TERMINAL_PROMPT="0")
    return env


def _git(root: Path, *args: str, allow_missing: bool = False, timeout: float = 10) -> bytes:
    try:
        result = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            env=git_environment(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SnapshotError(f"Git {args[0]} could not complete") from exc
    if allow_missing and result.returncode == 1 and not result.stdout:
        return b""
    if result.returncode:
        raise SnapshotError(f"Git {args[0]} exited with code {result.returncode}")
    return result.stdout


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


def _entries(output: bytes, *, index: bool) -> dict[str, tuple[bytes, bytes]]:
    entries = {}
    for entry in _paths(output):
        metadata, separator, raw_path = entry.partition(b"\t")
        fields = metadata.split()
        if not separator or len(fields) != 3:
            raise SnapshotError("unsupported Git entry")
        mode, oid, stage = fields if index else (fields[0], fields[2], fields[1])
        if mode not in FILE_MODES or stage != (b"0" if index else b"blob"):
            raise SnapshotError("conflicted entries or submodules are unsupported")
        if not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", oid):
            raise SnapshotError("invalid Git object identifier")
        path = raw_path.decode("utf-8")
        _parts(path)
        if path in entries:
            raise SnapshotError("duplicate Git entry")
        entries[path] = mode, oid
    return entries


def _parent_fd(root_fd: int, parts: list[str]) -> int:
    fd = os.dup(root_fd)
    try:
        for directory in parts:
            child = os.open(directory, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns,
    )


def _read_file(root_fd: int, path: str, object_format: str) -> WorkFile | None:
    parts = _parts(path)
    try:
        parent_fd = _parent_fd(root_fd, parts[:-1])
    except (FileNotFoundError, NotADirectoryError):
        return None

    try:
        leaf = parts[-1]
        try:
            before = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if stat.S_ISDIR(before.st_mode):
            return None

        blob_hash = hashlib.new(object_format)
        content_hash = hashlib.sha256()
        if stat.S_ISLNK(before.st_mode):
            mode = b"120000"
            contents = os.readlink(os.fsencode(leaf), dir_fd=parent_fd)
            blob_hash.update(f"blob {len(contents)}\0".encode())
            blob_hash.update(contents)
            content_hash.update(contents)
        elif stat.S_ISREG(before.st_mode):
            mode = b"100755" if before.st_mode & stat.S_IXUSR else b"100644"
            blob_hash.update(f"blob {before.st_size}\0".encode())
            fd = os.open(leaf, FILE_FLAGS, dir_fd=parent_fd)
            with os.fdopen(fd, "rb") as stream:
                if _stamp(os.fstat(stream.fileno())) != _stamp(before):
                    raise WorkspaceBusy("a workspace file changed during inspection")
                remaining = before.st_size
                while remaining:
                    chunk = stream.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise WorkspaceBusy("a workspace file changed during inspection")
                    remaining -= len(chunk)
                    blob_hash.update(chunk)
                    content_hash.update(chunk)
        else:
            raise SnapshotError("unsupported file type in workspace")

        after = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
        if _stamp(before) != _stamp(after):
            raise WorkspaceBusy("a workspace file changed during inspection")
        return WorkFile(mode, blob_hash.hexdigest().encode(), f"{mode.decode()}:{content_hash.hexdigest()}")
    except FileNotFoundError as exc:
        raise WorkspaceBusy("a workspace file disappeared during inspection") from exc
    finally:
        os.close(parent_fd)


def _head(root: Path) -> str:
    raw_head = _git(root, "rev-parse", "--verify", "--quiet", "HEAD", allow_missing=True).strip()
    if not raw_head:
        # Distinguish an unborn branch from a stale or unreadable direct HEAD.
        ref = _git(root, "symbolic-ref", "--quiet", "HEAD").strip()
        if _git(root, "rev-parse", "--verify", "--quiet", ref.decode(), allow_missing=True):
            raise SnapshotError("Git HEAD is not readable")
        return ""
    if not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", raw_head):
        raise SnapshotError("invalid Git HEAD")
    return raw_head.decode()


def snapshot(root: Path) -> Snapshot:
    """Retry one complete scan on motion. Never combine partial generations."""
    try:
        return _snapshot_once(root)
    except WorkspaceBusy:
        return _snapshot_once(root)


def _snapshot_once(root: Path) -> Snapshot:
    """Bind the final worktree and any divergent staging to a content identity."""
    try:
        root = root.resolve(strict=True)
        top = _git(root, "rev-parse", "--show-toplevel").removesuffix(b"\n")
        if Path(os.fsdecode(top)).resolve(strict=True) != root:
            raise SnapshotError("workspace must be the Git worktree root")
        object_format = _git(root, "rev-parse", "--show-object-format").strip().decode()
        if object_format not in {"sha1", "sha256"}:
            raise SnapshotError("unsupported Git object format")

        head = _head(root)
        committed = _entries(_git(root, "ls-tree", "-r", "-z", head), index=False) if head else {}
        index_args = ("ls-files", "--stage", "-z")
        untracked_args = ("ls-files", "--others", "--exclude-standard", "-z")
        index_data = _git(root, *index_args)
        untracked_data = _git(root, *untracked_args)
        staged = _entries(index_data, index=True)
        untracked = {path.decode("utf-8") for path in _paths(untracked_data)}
        if any(path.endswith("/") or ".git" in path.casefold().split("/") for path in untracked):
            raise NestedWorktree("nested worktree in the workspace")
        files = {}
        worktree = {}
        root_fd = os.open(root, DIRECTORY_FLAGS)
        try:
            for path in sorted(committed.keys() | staged.keys() | untracked):
                entry = _read_file(root_fd, path, object_format)
                if entry is not None:
                    files[path] = entry.digest
                    worktree[path] = entry.mode, entry.oid
                elif path in untracked:
                    raise WorkspaceBusy("an untracked workspace file disappeared")
        finally:
            os.close(root_fd)

        if (
            _head(root) != head
            or _git(root, *index_args) != index_data
            or _git(root, *untracked_args) != untracked_data
        ):
            raise WorkspaceBusy("Git state changed during inspection")

        staged_divergence = {}
        for path in committed.keys() | staged.keys():
            entry = staged.get(path)
            if entry != committed.get(path) and entry != worktree.get(path):
                staged_divergence[path] = [field.decode() for field in entry] if entry else None

        # An ordinary stage or commit of the same workspace bytes preserves identity.
        # Any independently staged version changes it, even when disk bytes are unchanged.
        identity = json.dumps([files, staged_divergence], sort_keys=True, separators=(",", ":"))
        version = hashlib.sha256(identity.encode()).hexdigest()
        clean = bool(head) and committed == staged == worktree
        return Snapshot(version, files, clean, head)
    except (OSError, UnicodeError, ValueError) as exc:
        raise SnapshotError("workspace contents could not be inspected completely") from exc


def changed(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Compare persisted path hashes with the current paths; removed files need no lint."""
    return sorted(
        path for path, digest in after.items()
        if before.get(hashlib.sha256(path.encode()).hexdigest()) != digest
    )


def read_scope(data: Path) -> dict:
    """Check the project map before opening the journal, even for opt-outs."""
    settings_file = data / "local_checks.json"
    try:
        fd = os.open(settings_file, FILE_FLAGS)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise CheckError("local_checks.json must be a regular file in plugin data")
            contents = stream.read(MAX_SETTINGS_BYTES + 1)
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


def read_settings(data: Path) -> dict:
    settings = read_scope(data)
    if settings.get("unlisted", "required") not in ("required", "off"):
        raise CheckError("unlisted must be required or off")
    return settings


def project_settings(root: Path, data: Path, *, settings=None) -> dict:
    projects = (read_settings(data) if settings is None else settings)["projects"]
    if str(root) not in projects:
        return {}
    if data.resolve().is_relative_to(root.resolve()):
        raise CheckError("Plugin data must be outside the configured project")
    project = projects[str(root)]
    allowed = {"ruff", "config", "unittest_modules", "linters", "review", "early", "prompt_guidance"}
    if (not isinstance(project, dict) or not project or set(project) - allowed
            or "config" in project and "ruff" not in project
            or "early" in project and type(project["early"]) is not bool
            or "prompt_guidance" in project and type(project["prompt_guidance"]) is not bool
            or project.get("review", "required") not in ("off", "required")
            or project.get("review") == "off" and not has_lint(project)):
        raise CheckError("invalid project settings")
    try:
        linters.validate(project)
    except linters.LintError as exc:
        raise CheckError("invalid project lint selection") from exc
    if "unittest_modules" in project:
        modules = project["unittest_modules"]
        if (not isinstance(modules, list) or not 1 <= len(modules) <= 32
                or not all(isinstance(m, str) and re.fullmatch(r"test[a-zA-Z0-9_]{0,100}", m) for m in modules)
                or len(set(modules)) != len(modules)):
            raise CheckError("expected distinct unittest module names under tests")
    return project


def has_lint(project: dict) -> bool:
    return "ruff" in project or bool(project.get("linters"))


def affects_ruff_policy(root, project, paths):
    return "ruff" in project and any(
        Path(p).name in {".ignore", ".gitignore"} or str(root / p) == project.get("config") for p in paths
    )


def selected(project: dict, paths, *, early=False, include_ruff=False) -> dict:
    """Keep environment checks local to the tools that can actually run."""
    if early and not project.get("early", True):
        return {}
    suffixes = {Path(p).suffix for p in paths}
    subset = {}
    if "ruff" in project and (include_ruff or not suffixes.isdisjoint(RUFF_SUFFIXES)):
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


def _ruff_settings(root: Path, data: Path, *, project=None) -> tuple[Path, Path | None] | None:
    if project is None:
        project = project_settings(root, data)
    if "ruff" not in project:
        return None

    executable = project.get("ruff")
    config = project.get("config")
    if not isinstance(executable, str) or not Path(executable).is_absolute():
        raise CheckError("configure an absolute Ruff executable")
    if config is not None and (not isinstance(config, str) or not Path(config).is_absolute()):
        raise CheckError("configure an absolute Ruff configuration file")
    binary = Path(executable).resolve()
    if binary.is_relative_to(root) or Path(executable).is_relative_to(root):
        raise CheckError("Ruff must be installed outside the reviewed worktree")
    return binary, Path(config).resolve() if config is not None else None


def lint_identity(root: Path, data: Path, *, project=None, paths=None, early=False, worktree=False) -> str | None:
    """Include the selected binary and explicit CI configuration in the cache key."""
    if project is None:
        project = project_settings(root, data)
    if not has_lint(project):
        return None
    active = project if paths is None else selected(
        project, paths, early=early, include_ruff=worktree and affects_ruff_policy(root, project, paths),
    )
    settings = _ruff_settings(root, data, project=active)
    identity = hashlib.sha256()
    identity.update(json.dumps(project, sort_keys=True).encode())
    try:
        identity.update(linters.identity(root, active).encode())
    except linters.LintError as exc:
        raise CheckError("Configured linter is unavailable") from exc
    for path in settings or ():
        if path is None:
            continue
        identity.update(os.fsencode(path) + b"\0")
        fd = os.open(path, FILE_FLAGS)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise CheckError("Ruff and its config must be regular files")
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                identity.update(block)
            if _stamp(os.fstat(stream.fileno())) != _stamp(info):
                raise CheckError("Ruff settings changed")
    return identity.hexdigest()


def destination(root: Path) -> str | None:
    """Identify a single configured origin and attached branch without storing either."""
    if any(key in os.environ for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                                         "GIT_COMMON_DIR", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")):
        return None
    try:
        urls = _git(root, "remote", "get-url", "--push", "--all", "origin").splitlines()
        branch = _git(root, "symbolic-ref", "--quiet", "HEAD").strip()
    except SnapshotError:
        return None
    if len(urls) != 1 or not urls[0] or not branch.startswith(b"refs/heads/"):
        return None
    return hashlib.sha256(urls[0] + b"\0" + branch).hexdigest()


def matches_push(root: Path, head: str, approved: str, command: str) -> bool:
    """Check a literal destination, an immutable source and an explicit branch.

    Resolve any configured URL rewrite locally. Never contact a remote or
    put a URL from repository config in a hook message, log or database.
    """
    match = re.fullmatch(
        r"git push -- ((?:https://|ssh://git@|git@|/)[a-zA-Z0-9._:/+-]+) "
        r"([0-9a-f]{40}|[0-9a-f]{64}):(refs/heads/[a-zA-Z0-9_./+-]+)", command)
    if not match or match[2] != head:
        return False
    url, _, branch = match.groups()
    if hashlib.sha256((url + "\0" + branch).encode()).hexdigest() != approved:
        return False
    if destination(root) != approved:
        return False
    # The covered command receives the inherited Git configuration. A
    # different effective URL (including a global rewrite) invalidates it.
    # Git does not treat an ephemeral -c remote as a configured remote
    # consistently. Inspect applicable rewrites without resolving any network URL.
    try:
        aliases = subprocess.run(
            ["git", "-C", str(root), "config", "--null", "--get-regexp",
             r"^(url\..*\.(pushinsteadof|insteadof)|remote\..*\.[a-zA-Z0-9-]+)$"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5,
            env=dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0"),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if aliases.returncode == 1 and not aliases.stdout:
        return True
    if aliases.returncode or not aliases.stdout.endswith(b"\0"):
        return False
    for entry in aliases.stdout[:-1].split(b"\0"):
        key, separator, prefix = entry.partition(b"\n")
        if not separator:
            return False
        # A literal URL can itself name a configured remote with a different
        # push destination. Check inherited config as well as local aliases.
        if key.startswith(b"remote."):
            if key[len(b"remote."):].rpartition(b".")[0] == url.encode():
                return False
        elif url.encode().startswith(prefix):
            return False
    return True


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


def run_ruff(root, settings, files, *, source, timeout=15, worktree=False):
    """Send only the captured bytes. Ruff uses the name for rule selection."""
    executable, config = settings
    args = ["--config", str(config)] if config is not None else ["--isolated"]
    path, = files
    if not worktree:
        # A tracked staged blob must not be hidden by an unstaged ignore file.
        args.append("--no-respect-gitignore")
    args += ["--stdin-filename", str(root / path), "-"]
    try:
        result = subprocess.run(
            [
                str(executable), "check", "--no-fix", "--no-fix-only", "--no-cache",
                "--force-exclude", "--output-format", "json", *args,
            ],
            cwd=root, input=source, env={"PATH": os.defpath, "LC_ALL": "C"},
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckError("Ruff could not complete") from exc
    return _diagnostics(root, files, result), result.returncode


def read_sources(root: Path, paths, *, limit=MAX_INPUT_BYTES) -> dict[str, bytes]:
    """Take a bounded copy of named, regular files. Never follow workspace links."""
    result = {}
    root_fd = os.open(root, DIRECTORY_FLAGS)
    try:
        for path in sorted(set(paths)):
            parts = _parts(path)
            try:
                parent = _parent_fd(root_fd, parts[:-1])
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


def extra_checks(root, project, sources, *, deadline, early=False):
    if not sources or not project.get("linters"):
        return []
    try:
        return linters.run(root, project, sources, deadline=deadline, early=early)
    except linters.LintError as exc:
        raise CheckError("Configured check could not complete") from exc


def check(root: Path, paths: list[str], data: Path, *, receipt=None, early=False) -> list[str]:
    """Run only configured tools applicable to these paths and this phase."""
    try:
        deadline = time.monotonic() + 18
        root = root.resolve(strict=True)
        project = project_settings(root, data)
        if not has_lint(project) or early and not project.get("early", True):
            return []
        findings = []
        expand = affects_ruff_policy(root, project, paths)
        active = selected(project, paths, early=early, include_ruff=expand)
        settings = _ruff_settings(root, data, project=active)
        if settings:
            candidates = set(paths)
            if expand:
                candidates.update(snapshot(root).files)
            files = read_sources(root, (p for p in candidates if Path(p).suffix in RUFF_SUFFIXES))
            exit_code = 0
            for path, content in files.items():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CheckError("Ruff check timed out")
                reports, status = run_ruff(root, settings, {path}, source=content, timeout=remaining,
                                           worktree=True)
                findings.extend(reports)
                exit_code = max(exit_code, status)
            if files and read_sources(root, files) != files:
                raise WorkspaceBusy("Source changed during Ruff check")
            if files and receipt is not None:
                receipt.update(exit=exit_code, submitted=len(files))
        if active.get("linters"):
            sources = read_sources(root, (p for p in paths if linters.applies(active, p, early=early)))
            findings.extend(extra_checks(root, active, sources, deadline=deadline, early=early))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckError("Local checks could not complete") from exc
    return findings[:DIAGNOSTIC_LIMIT]
