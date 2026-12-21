"""Verify captured Arc source bytes with the installed ya style formatter."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time

if __package__:
    from . import local_checks
else:
    import local_checks


SUFFIXES = {".py", ".go", ".c", ".C", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx"}
INCLUDES = {"build/conf/autoincludes.json", "build/internal/conf/autoincludes.json"}
DEFAULTS = {
    "build/config/tests/py_style/default_configs.json": {
        "black": "build/config/tests/py_style/pyproject.toml",
        "ruff": "build/config/tests/ruff/ruff.toml",
    },
    "build/config/tests/cpp_style/default_configs.json": {
        "clang_format": "build/config/tests/cpp_style/.clang-format",
        "strictfmt": "build/config/tests/cpp_style/.cpp-format",
    },
}
MAX_OUTPUT_GROWTH = 512 * 1024
MAX_LAUNCHER_BYTES = 64 * 1024
FORMATTERS = ("ruff", "black", "yoimports", "clang-format", "strictfmt")
ANSI_COLOR = re.compile(rb"\x1b\[[0-9;]*m")
LAUNCHER_MAP = re.compile(rb"^PLATFORM_MAP\s*=\s*(\{.*?^\})", re.MULTILINE | re.DOTALL)
NATIVE_HEADERS = {
    b"\x7fELF", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf",
    b"\xbe\xba\xfe\xca", b"\xbf\xba\xfe\xca",
}


def applies(path: str) -> bool:
    """Include the file types handled by ya style's default stdin filters."""
    return Path(path).suffix in SUFFIXES


def config_paths(sources):
    """The stdin formatter only needs style defaults and the source's ancestors."""
    names = set()
    for path in map(Path, sources):
        if not applies(path):
            continue
        names.update(INCLUDES, {"ya.conf"})
        if path.suffix == ".go":
            continue
        if path.suffix == ".py":
            key = "build/config/tests/py_style/default_configs.json"
            candidates = (".ruff.toml", "ruff.toml", "pyproject.toml")
        else:
            key = "build/config/tests/cpp_style/default_configs.json"
            candidates = (".clang-format", ".cpp-format", "_clang-format")
        names.add(key)
        names.update(DEFAULTS[key].values())
        names.update(str(p / f) for p in path.parents for f in candidates)
    return names


def _relative(value):
    return (isinstance(value, str) and value.isprintable() and "\\" not in value
            and all(part not in ("", ".", "..") for part in value.removesuffix("/").split("/")))


def _ya_config(raw):
    """Copy the two declarative style switches only, never host or command settings."""
    # Service mode can wait for a daemon that is unavailable to the hook.
    # Use ya's standalone cache layout for both activation and formatting.
    result = "tools_cache = false\ntools_cache_master = false\n[style]\n"
    if raw:
        import tomllib
        style = tomllib.loads(raw.decode()).get("style", {})
        for key, value in style.items():
            if key == "internal_enable_implicit_taxi_formatters" and isinstance(value, bool):
                result += f"{key} = {json.dumps(value)}\n"
            elif (key == "internal_paths_with_integrations" and isinstance(value, list)
                  and all(_relative(p) for p in value)):
                result += f"{key} = {json.dumps(value)}\n"
            else:
                raise ValueError
    return result.encode()


def _stage(stage, rules, sources):
    """Reconstruct only the controls consumed by ya style, from the same view as the input."""
    files = {k: rules.files[k] for k in config_paths(sources) if k in rules.files}
    try:
        files["ya.conf"] = _ya_config(files.get("ya.conf"))
        for key in INCLUDES.intersection(files):
            paths = json.loads(files[key])
            if not isinstance(paths, list) or not all(_relative(p) for p in paths):
                raise ValueError
        for key, expected in DEFAULTS.items():
            if key in files:
                manifest = json.loads(files[key])
                if any(manifest.get(k) != name or name not in files for k, name in expected.items()):
                    raise ValueError
                files[key] = json.dumps(expected).encode()
        for key in list(files):
            if Path(key).name in ("pyproject.toml", ".ruff.toml", "ruff.toml"):
                options = rules._parse("ruff", key)
                if options and "extend" in options:
                    chain = rules.ruff_chain(key, options)
                    if any(not p.endswith(".toml") for p in chain):
                        raise ValueError
                    files.update(chain)
    except (AttributeError, ImportError, RecursionError, ValueError, TypeError) as exc:
        raise local_checks.CheckError("Unsupported Arc style configuration") from exc
    (stage / ".arcadia.root").touch()
    for key, content in files.items():
        target = stage / key
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(content)


def _read_tool(path: Path, limit: int, *, executable=False) -> bytes:
    fd = os.open(path, local_checks.FILE_FLAGS)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return b""
        if executable and (
            info.st_uid not in {0, os.getuid()} or info.st_mode & 0o6022
            or not os.access(path, os.X_OK)
        ):
            return b""
        data = stream.read(limit)
        if local_checks._stamp(os.fstat(fd)) != local_checks._stamp(info):
            return b""
        return data


def _native(path: Path) -> bool:
    return _read_tool(path, 4, executable=True) in NATIVE_HEADERS


def _trusted_directory(path: Path, *, user_owned=False) -> bool:
    info = path.lstat()
    owners = {os.getuid()} if user_owned else {0, os.getuid()}
    return stat.S_ISDIR(info.st_mode) and info.st_uid in owners and not info.st_mode & 0o022


def _platform() -> str:
    machine = os.uname().machine.lower()
    if sys.platform == "darwin" and machine == "arm64":
        return "darwin-arm64"
    if sys.platform == "linux" and machine in {"aarch64", "ppc64le"}:
        return f"linux-{machine}"
    return sys.platform


def _cached_binary(launcher: Path, root: Path) -> Path | None:
    if launcher.name != "ya" or not (launcher.parent / ".arcadia.root").is_file():
        return None
    data = _read_tool(launcher, MAX_LAUNCHER_BYTES + 1)
    if len(data) > MAX_LAUNCHER_BYTES or not (match := LAUNCHER_MAP.search(data)):
        return None
    try:
        platforms = json.loads(match[1])["data"]
        record = platforms.get(_platform(), platforms.get(sys.platform))
        digest = record["md5"]
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{32}", digest):
        return None
    home = Path.home().resolve(strict=True)
    directory = home / ".ya" / "tools" / f"{digest[:10]}_d"
    if directory.is_relative_to(root) or not all(
        _trusted_directory(parent, user_owned=True)
        for parent in (home / ".ya", home / ".ya" / "tools", directory)
    ):
        return None
    binary = directory / "ya-bin"
    return binary if _native(binary) and local_checks.installed_tool(binary, root) else None


def resolve(root: Path) -> str:
    """Find an installed native ya, consulting only the exact launcher cache entry."""
    root = root.resolve()
    for entry in os.get_exec_path():
        directory = Path(entry)
        if not directory.is_absolute():
            continue
        try:
            directory = directory.resolve(strict=True)
            if (directory.is_relative_to(root) or not _trusted_directory(directory)
                    or not local_checks.installed_directory(directory)):
                continue
        except (OSError, RuntimeError):
            continue
        for name in ("ya", "ya-bin"):
            candidate = directory / name
            try:
                target = candidate.resolve(strict=True)
                if (local_checks.installed_tool(candidate, root) and _trusted_directory(target.parent)
                        and _native(target)):
                    return str(target)
                if name == "ya" and candidate.is_symlink():
                    if binary := _cached_binary(target, root):
                        return str(binary)
            except (OSError, RuntimeError):
                continue
    raise local_checks.CheckError("Installed native ya is unavailable")


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise local_checks.CheckError("ya style reached its time limit")
    return remaining


def _validate_location(root: Path, path: str) -> None:
    parts = path.split("/")
    if not path.isprintable() or any(
        part.casefold() in {"", ".", "..", ".arc", ".git"} for part in parts
    ):
        raise local_checks.CheckError("ya style received an unsafe relative path")
    cwd = root
    for part in parts[:-1]:
        directory = cwd / part
        try:
            info = directory.lstat()
        except FileNotFoundError:
            # A staged directory may have been removed from the live worktree.
            break
        if not stat.S_ISDIR(info.st_mode):
            raise local_checks.CheckError("ya style source directory is unsafe")
        if any((directory / marker).is_symlink() or (directory / marker).exists()
               for marker in (".arcadia.root", ".arc", ".git")):
            raise local_checks.CheckError("ya style cannot enter a nested worktree")
        cwd = directory


def _launch_prefix(cache):
    if sys.platform != "darwin":
        return []
    return [
        "/usr/bin/sandbox-exec", "-D", f"TOOL_CACHE={cache}", "-p",
        '(version 1) (allow default) (deny network-outbound (remote ip "*:*")) '
        '(deny network-inbound (local ip "*:*")) (deny file-write* (subpath (param "TOOL_CACHE")))',
    ]


def _environment(home, cache):
    return {
        "PATH": os.defpath, "LC_ALL": "C", "HOME": str(home), "TERM": "dumb",
        "TMPDIR": str(home), "XDG_CONFIG_HOME": str(home), "PYTHONNOUSERSITE": "1",
        "PYTHONSAFEPATH": "1", "YA_CACHE_DIR_TOOLS": str(cache),
        "YA_NO_RESPAWN": "1", "YA_NEW_PGROUP": "no",
    }


def _resource_stamp(directory, binary):
    """A missing or mismatched installation stamp makes ya attempt another fetch."""
    relative = binary.resolve(strict=True).relative_to(directory)
    if len(relative.parts) < 3 or relative.parts[0] != "v3":
        raise local_checks.CheckError("Unexpected native resource layout.")
    stamp = directory / "v3" / relative.parts[1] / "INSTALLED"
    value = _read_tool(stamp, 17)
    if not 0 < len(value) <= 16:
        raise local_checks.CheckError("Invalid native resource stamp.")
    return value


def ready(directory, binary):
    try:
        expected = _read_tool(binary.with_suffix(".stamp"), 17)
        return _resource_stamp(directory, binary) == expected
    except (OSError, RuntimeError, ValueError, local_checks.CheckError):
        return False


def prepare(ya, directory, private, deadline):
    """Ask the installed native client for its own formatters in an empty root."""
    stage = private / "source"
    stage.mkdir()
    (stage / ".arcadia.root").touch()
    (stage / "ya.conf").write_bytes(_ya_config(None))
    (directory / "bin").mkdir()
    for name in FORMATTERS:
        args = [ya, "--no-report", "--no-logs", "--no-respawn", "tool",
                "--disable-fastpath", "--print-path", name]
        code, stdout, _ = local_checks.linters.bounded_process(
            "Arc formatter setup", args, stage, deadline, _environment(private, directory),
        )
        if code:
            raise local_checks.CheckError("Native formatter unavailable.")
        path = Path(stdout.decode().strip())
        if (not path.is_absolute() or path.resolve(strict=True) != path
                or not path.is_relative_to(directory / "v3") or not path.is_file()
                or path.stat().st_uid != os.getuid() or path.stat().st_nlink != 1
                or not os.access(path, os.X_OK)):
            raise local_checks.CheckError("Unexpected formatter path.")
        # Some native packages are extracted with group-writable permissions.
        path.parent.chmod(0o700)
        path.chmod(0o700)
        link = directory / "bin" / name
        link.with_suffix(".stamp").write_bytes(_resource_stamp(directory, path))
        link.symlink_to(os.path.relpath(path, link.parent))


def _run(args, cwd, source, deadline, home, cache):
    env = _environment(home, cache)
    _remaining(deadline)
    # A seekable, private stdin copy avoids pipe deadlocks and live source reads.
    with tempfile.TemporaryFile() as stdin:
        stdin.write(source)
        stdin.seek(0)
        try:
            return local_checks.linters.bounded_process(
                "ya style", [*_launch_prefix(str(cache)), *args], cwd, deadline, env, stdin=stdin,
                output_limit=len(source) + MAX_OUTPUT_GROWTH,
            )
        except local_checks.linters.LintError as exc:
            raise local_checks.CheckError(str(exc)) from exc


def _finding(path: str, line: int, column: int, message: str) -> str:
    return f"{local_checks._single_line(path, 200)}:{line}:{column}: [ya style] {message}"


def _syntax(path: str, filename: Path, stderr: bytes) -> str | None:
    # Match the formatter's diagnostic inside ya's first log record. Ignore its traceback.
    first = ANSI_COLOR.sub(b"", stderr).decode("utf-8", errors="replace").partition("\n")[0]
    source_name = re.escape(filename.name)
    filename_pattern = re.escape(str(filename))
    position = r"([1-9][0-9]{0,8}):([1-9][0-9]{0,8})"
    if filename.suffix == ".py":
        black = (
            rf'E \| error while running black on file "{filename_pattern}": '
            r"error: cannot format -: Cannot parse: ([1-9][0-9]{0,8}):([0-9]{1,9})"
        )
        if match := re.fullmatch(black, first):
            line, offset = map(int, match.groups())
            return _finding(path, line, offset + 1, "Syntax error")
        pattern = (
            rf'E \| error while running ruff format --stdin-filename {filename_pattern}'
            rf' on file "{filename_pattern}": '
            rf'error: Failed to parse (?:{source_name}|{filename_pattern}):{position}: (.+)'
        )
    elif filename.suffix == ".go":
        pattern = (
            rf'E \| error while running yoimports on file "{filename_pattern}": '
            rf"yoimports: error while processing stdin: can't parse source code: {position}: (.+)"
        )
    else:
        return None
    if match := re.fullmatch(pattern, first):
        line, column, message = match.groups()
        return _finding(path, int(line), int(column),
                        f"Syntax error: {local_checks._single_line(message, 160)}")
    return None


def _format_line(source: bytes, formatted: bytes) -> int:
    limit = min(len(source), len(formatted))
    for offset in range(0, limit, 4096):
        end = min(offset + 4096, limit)
        if source[offset:end] != formatted[offset:end]:
            limit = next(index for index in range(offset, end) if source[index] != formatted[index])
            break
    return source.count(b"\n", 0, limit) + 1


def _diagnostic(
    path: str, filename: Path, source: bytes, code: int, stdout: bytes, stderr: bytes,
) -> str | None:
    if code == 0 and not stderr:
        if stdout == source:
            return None
        # ya uses empty output for both skipped input and a formatter that removes all content.
        if not stdout and source.strip():
            name = local_checks._single_line(path, 200)
            raise local_checks.CheckError(
                f"ya style returned no source for {name}; it may have skipped the file or removed all content"
            )
        return _finding(path, _format_line(source, stdout), 1,
                        "Formatting differs. Apply the project formatter to the affected lines.")
    if code == 1 and not stdout and (finding := _syntax(path, filename, stderr)):
        return finding
    raise local_checks.CheckError(
        f"ya style did not complete for {local_checks._single_line(path, 200)} (exit {code})"
    )


def check(root: Path, executable: str, sources: dict[str, bytes], *, rules,
          deadline: float, cache: Path) -> list[str]:
    """Return bounded findings or report an incomplete check for the candidate."""
    targets = sorted(path for path in sources if applies(path))
    if not targets:
        return []
    try:
        root = root.resolve(strict=True)
        binary = Path(executable)
        if (not binary.is_absolute() or binary.is_relative_to(root)
                or binary.resolve(strict=True).is_relative_to(root)):
            raise local_checks.CheckError("ya must be an installed executable outside the worktree")
        if sum(len(sources[path]) for path in targets) > local_checks.MAX_INPUT_BYTES:
            raise local_checks.CheckError("Too many bytes for ya style")
        findings = []
        with tempfile.TemporaryDirectory(prefix="awc-ya-", dir=local_checks.linters.temporary_parent(root)) as tmp:
            stage = Path(tmp) / "source"
            stage.mkdir()
            _stage(stage, rules, sources)
            for path in targets:
                _remaining(deadline)
                _validate_location(root, path)
                filename = stage / path
                filename.parent.mkdir(parents=True, exist_ok=True)
                args = [str(binary), "--no-report", "--no-logs", "--no-respawn",
                        "style", "--check", f"--stdin-filename={filename}"]
                result = _run(args, filename.parent, sources[path], deadline, Path(tmp), cache)
                if finding := _diagnostic(path, filename, sources[path], *result):
                    if len(findings) < local_checks.DIAGNOSTIC_LIMIT:
                        findings.append(finding)
            return findings
    except local_checks.CheckError:
        raise
    except (OSError, RuntimeError, local_checks.linters.LintError) as exc:
        raise local_checks.CheckError("ya style environment unavailable") from exc
