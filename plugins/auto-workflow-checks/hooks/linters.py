"""Opt-in local lint adapters for bytes prepared by the checks hook."""

from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import time
from pathlib import Path


class LintError(ValueError):
    """A selected lint adapter could not complete its check."""


SUFFIXES = {
    "flake8": {".py", ".pyi", ".pyw"},
    "mypy": {".py", ".pyi"},
    "pyright": {".py", ".pyi"},
    "node": {".js", ".cjs", ".mjs"},
}
EXTRA_OPTIONS = {
    "flake8": {"max_line_length"},
    "mypy": {"strict", "python_version"},
    "pyright": {"mode", "node", "python_version"},
    "node": {"module_type"},
}
EARLY_LINTERS = {"flake8", "node"}
MAX_FILES = 128
MAX_INPUT = 8 * 1024 * 1024
MAX_OUTPUT = 512 * 1024
DIAGNOSTIC_LIMIT = 20
DEFAULT_PYTHON_VERSION = "3.11"


def _settings(project: dict) -> dict:
    provided = project.get("linters", {})
    if not isinstance(provided, dict) or set(provided) - SUFFIXES.keys():
        raise LintError("linters must be an object with supported linter names")
    settings = {}
    for name in sorted(provided):
        options = provided[name]
        if not isinstance(options, dict) or set(options) - ({"executable", "early"} | EXTRA_OPTIONS[name]):
            raise LintError(f"invalid {name} options")
        for key in ("executable", "node") if name == "pyright" else ("executable",):
            value = options.get(key)
            if not isinstance(value, str) or not Path(value).is_absolute() or "\0" in value:
                raise LintError(f"configure an absolute {name} {key} path")
        early = options.get("early", name in EARLY_LINTERS)
        if type(early) is not bool:
            raise LintError(f"{name} early must be a boolean")
        if name == "flake8" and "max_line_length" in options:
            limit = options["max_line_length"]
            if type(limit) is not int or not 1 <= limit <= 1000:
                raise LintError("flake8 max_line_length must be an integer from 1 to 1000")
        if name == "mypy" and type(options.get("strict", False)) is not bool:
            raise LintError("mypy strict must be a boolean")
        if name == "pyright" and options.get("mode", "basic") not in ("off", "basic", "standard", "strict"):
            raise LintError("pyright mode must be off, basic, standard or strict")
        if name == "node" and options.get("module_type", "auto") not in ("auto", "module", "commonjs"):
            raise LintError("node module_type must be auto, module or commonjs")
        if "python_version" in options:
            version = options["python_version"]
            if not isinstance(version, str) or not re.fullmatch(r"3\.(9|1[0-9])", version):
                raise LintError(f"{name} python_version must be between 3.9 and 3.19")
        settings[name] = dict(options, early=early)
    return settings


def _binary(root: Path, value: str, name: str) -> tuple[Path, tuple]:
    path = Path(value)
    expected_names = {"pyright", "index.js"} if name == "pyright" else {name}
    if path.name not in expected_names or ".." in path.parts:
        raise LintError(f"configure the installed {name} executable")
    try:
        binary = path.resolve(strict=True)
        info = binary.stat()
    except (OSError, RuntimeError) as exc:
        raise LintError(f"{name} executable is unavailable") from exc
    if path.is_relative_to(root) or binary.is_relative_to(root):
        raise LintError(f"{name} executable must be outside the checked project")
    if binary.name not in expected_names or (binary.name == "index.js" and binary.parent.name != "pyright"):
        raise LintError(f"configure the installed {name} executable")
    if not stat.S_ISREG(info.st_mode) or (name != "pyright" and not os.access(binary, os.X_OK)):
        raise LintError(f"{name} executable is unavailable")
    stamp = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return binary, stamp


def _programs(root: Path, name: str, options: dict) -> list[tuple[Path, tuple]]:
    executable = _binary(root, options["executable"], name)
    if name == "pyright":
        return [_binary(root, options["node"], "node"), executable]
    return [executable]


def identity(root: Path, project: dict) -> str:
    """Key the selected settings and external executables for the approvals cache."""
    settings = _settings(project)
    if not settings:
        return ""
    root = root.resolve()
    identity_data = [
        (name, options, [(str(path), stamp) for path, stamp in _programs(root, name, options)])
        for name, options in settings.items()
    ]
    return hashlib.sha256(json.dumps(identity_data, sort_keys=True).encode()).hexdigest()


def applies(project: dict, path: str, *, early=False) -> bool:
    suffix = Path(path).suffix
    return any(suffix in SUFFIXES[name] and (not early or options["early"])
               for name, options in _settings(project).items())


def validate(project: dict) -> None:
    """Validate the configuration shape without inspecting the filesystem."""
    _settings(project)


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LintError("project lint reached its time limit")
    return remaining


def _process(
    name: str, args: list[str], stage: Path, deadline: float,
) -> tuple[int, str, str]:
    env = {
        "PATH": os.defpath,
        "LC_ALL": "C",
        "HOME": str(stage),
        "TMPDIR": str(stage),
        "XDG_CONFIG_HOME": str(stage),
        "XDG_CACHE_HOME": str(stage),
        "PYTHONNOUSERSITE": "1",
        "PYTHONSAFEPATH": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "MYPYPATH": str(stage / "source"),
    }
    _remaining(deadline)
    try:
        with subprocess.Popen(
            args, cwd=stage, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        ) as process, selectors.DefaultSelector() as selector:
            stdout, stderr = bytearray(), bytearray()
            try:
                selector.register(process.stdout, selectors.EVENT_READ, stdout)
                selector.register(process.stderr, selectors.EVENT_READ, stderr)
                while selector.get_map():
                    for key, _ in selector.select(_remaining(deadline)):
                        if chunk := os.read(key.fd, 65536):
                            key.data.extend(chunk)
                            if len(stdout) + len(stderr) > MAX_OUTPUT:
                                raise LintError(f"{name} exceeded its output limit")
                        else:
                            selector.unregister(key.fileobj)
                code = process.wait(timeout=_remaining(deadline))
            except BaseException:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (PermissionError, ProcessLookupError):
                    process.kill()
                raise
    except subprocess.TimeoutExpired as exc:
        raise LintError("project lint reached its time limit") from exc
    except OSError as exc:
        raise LintError(f"{name} could not complete") from exc
    return code, stdout.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace")


def _one_line(value: str, limit: int) -> str:
    return "".join(char if char.isprintable() else " " for char in value)[:limit]


def _finding(name: str, path: str, line: int, column: int, code: str, message: str) -> str:
    if type(line) is not int or line < 1 or type(column) is not int or column < 1:
        raise ValueError("invalid source position")
    return f"{path}:{line}:{column}: [{name}] {_one_line(code, 64)} {_one_line(message, 240)}"


def wrap_hint(findings: list[str]) -> str:
    """Only provide rule-specific guidance when a diagnostic actually needs it."""
    if any(re.search(r":\d+:\d+: \[flake8\] E999 SyntaxError: unexpected character "
                     r"after line continuation character\b", line) for line in findings):
        return ("Inspect the reported backslash. If a shell write escaped the source, "
                "use apply_patch with real line breaks and quotes. Keep intentional string escapes. ")
    if any(re.search(r":\d+:\d+: \[flake8\] E501 line too long \(", line) for line in findings):
        return ("Wrap the line only if its layout may change. "
                "For a long Python string, use adjacent literals in parentheses "
                "and preserve the exact value, including spaces. ")
    return ""


def _flake8(options: dict, targets: list[str]) -> list[str]:
    args = ["--isolated", "--jobs=1", "--format=%(path)s:%(row)d:%(col)d: %(code)s %(text)s"]
    if "max_line_length" in options:
        args.append(f"--max-line-length={options['max_line_length']}")
    return [*args, "--", *targets]


def _mypy(stage: Path, options: dict) -> list[str]:
    config = stage / "mypy.ini"
    config.write_text("[mypy]\n", encoding="utf-8")
    args = [
        "--config-file", str(config), "--no-site-packages", "--ignore-missing-imports",
        "--follow-imports=skip", "--explicit-package-bases", "--no-incremental",
        "--cache-dir", os.devnull, "--output=json",
        "--no-error-summary", "--show-column-numbers", "--show-error-codes",
        "--python-version", options.get("python_version", DEFAULT_PYTHON_VERSION),
    ]
    if options.get("strict"):
        args.append("--strict")
    return [*args, "--"]


def _pyright(stage: Path, options: dict, targets: list[str]) -> list[str]:
    config = stage / "pyrightconfig.json"
    # A private, empty environment avoids interpreter and site-packages discovery.
    (stage / "empty" / "lib" / "site-packages").mkdir(parents=True)
    rules = {
        "typeCheckingMode": options.get("mode", "basic"),
        "pythonVersion": options.get("python_version", DEFAULT_PYTHON_VERSION),
        "venvPath": str(stage),
        "venv": "empty",
        "executionEnvironments": [{"root": "source"}],
        "exclude": [],
        "reportMissingImports": "none",
        "reportMissingModuleSource": "none",
        "reportMissingTypeStubs": "none",
        "reportUnknownArgumentType": "none",
        "reportUnknownLambdaType": "none",
        "reportUnknownMemberType": "none",
        "reportUnknownParameterType": "none",
        "reportUnknownVariableType": "none",
    }
    config.write_text(json.dumps(rules), encoding="utf-8")
    return ["--project", str(config), "--outputjson", *targets]


def _read_findings(
    name: str, status: int, stdout: str, stderr: str, paths: dict[str, str],
) -> list[str]:
    if status not in {0, 1, 2} or stderr.strip():
        raise LintError(f"{name} could not complete (exit {status})")
    try:
        findings = []
        if name == "flake8":
            for record in stdout.splitlines():
                match = re.fullmatch(r"(.+):([0-9]+):([0-9]+): ([A-Z][A-Z0-9]+) (.*)", record)
                if match is None:
                    raise ValueError
                filename, line, column, code, message = match.groups()
                findings.append(_finding(name, paths[filename], int(line), int(column), code, message))
        elif name == "mypy" and status == 2:
            # Mypy emits blocking syntax findings before its JSON reporter starts.
            for record in stdout.splitlines():
                match = re.fullmatch(r"(.+?):([0-9]+)(?::([0-9]+))?: error: (.+?) +\[([a-z-]+)\]", record)
                if match is None:
                    raise ValueError
                filename, line, column, message, code = match.groups()
                findings.append(_finding(name, paths[filename], int(line), int(column or 1), code, message))
        elif name == "mypy":
            for record in stdout.splitlines():
                item = json.loads(record)
                if item["severity"] == "error":
                    path = paths[item["file"]]
                    findings.append(_finding(
                        name, path, item["line"], max(1, item["column"] + 1),
                        item["code"] or "mypy", item["message"],
                    ))
                elif item["severity"] != "note":
                    raise ValueError
        else:
            for item in json.loads(stdout)["generalDiagnostics"]:
                if item["severity"] in {"error", "warning"}:
                    path = paths[item["file"]]
                    start = item["range"]["start"]
                    findings.append(_finding(
                        name, path, start["line"] + 1, start["character"] + 1,
                        item.get("rule") or "syntax", item["message"],
                    ))
                elif item["severity"] != "information":
                    raise ValueError
        if (status and not findings) or (status == 2 and name != "mypy"):
            raise ValueError
        if name != "pyright" and not status and findings:
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise LintError(f"{name} returned incomplete or unexpected diagnostics (exit {status})") from exc
    return findings


def _check_node(command: list[str], paths: dict[str, str], stage: Path, deadline: float) -> list[str]:
    findings = []
    for target, path in paths.items():
        status, stdout, stderr = _process("node", [*command, "--no-warnings", "--check", target], stage, deadline)
        if not status and not stdout and not stderr:
            continue
        header = re.match(re.escape(target) + r":([0-9]+)\n", stderr)
        errors = re.findall(r"^SyntaxError: (.*)$", stderr, re.MULTILINE)
        if status != 1 or stdout or not header or not errors:
            raise LintError(f"node could not complete (exit {status})")
        findings.append(_finding("node", path, int(header[1]), 1, "SyntaxError", errors[-1]))
    return findings


def _stage_files(source: Path, files: dict[str, bytes], deadline: float) -> None:
    for path, content in files.items():
        _remaining(deadline)
        parts = path.split("/")
        if (len(os.fsencode(path)) > 240 or not path.isprintable() or "\\" in path
                or any(part in {"", ".", ".."} or part.casefold() == ".git" for part in parts)):
            raise LintError("unsafe relative path for project lint")
        target = source.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(content)


def run(
    root: Path, project: dict, files: dict[str, bytes], *, deadline: float, early=False,
) -> list[str]:
    """Lint only supplied source bytes under a shared monotonic deadline."""
    selected = {
        name: (options, sorted(path for path in files if Path(path).suffix in SUFFIXES[name]))
        for name, options in _settings(project).items() if not early or options["early"]
    }
    candidates = {path: files[path] for _, paths in selected.values() for path in paths}
    if not candidates:
        return []
    if len(candidates) > MAX_FILES or sum(map(len, candidates.values())) > MAX_INPUT:
        raise LintError("project lint input exceeds its size limit")
    # Avoid loading tempfile and shutil in every unrelated hook process.
    import tempfile

    _remaining(deadline)
    root = root.resolve()
    temporary_parent = next(
        (str(path) for directory in ("/tmp", "/var/tmp")
         if (path := Path(directory).resolve()).is_dir() and not path.is_relative_to(root)),
        None,
    )
    if temporary_parent is None:
        raise LintError("project lint requires temporary storage outside the checked project")
    try:
        with tempfile.TemporaryDirectory(prefix="awc-lint-", dir=temporary_parent) as temporary:
            stage = Path(temporary)
            source = stage / "source"
            _stage_files(source, candidates, deadline)
            if selected.get("node", (None, []))[1]:
                # Set the boundary for package metadata used by Node's syntax check.
                kind = selected["node"][0].get("module_type", "auto")
                package = {} if kind == "auto" else {"type": kind}
                (source / "package.json").write_text(json.dumps(package), encoding="utf-8")
            findings = set()
            for name, (options, paths) in selected.items():
                if not paths:
                    continue
                programs = [str(path) for path, _ in _programs(root, name, options)]
                targets = {str(source / path): path for path in paths}
                if name == "node":
                    findings.update(_check_node(programs, targets, stage, deadline))
                    continue
                relative_targets = {str(Path(path).relative_to(stage)): name for path, name in targets.items()}
                output_paths = targets | relative_targets
                if name == "flake8":
                    args = _flake8(options, list(targets))
                elif name == "mypy":
                    args = _mypy(stage, options)
                    # Check paired implementations separately to avoid duplicate module identities.
                    paired = {path for path in targets if path.endswith(".py") and path + "i" in targets}
                    batches = [[path for path in targets if path not in paired]]
                    if paired:
                        batches.append(sorted(paired))
                    for batch in batches:
                        result = _process(name, programs + args + batch, stage, deadline)
                        findings.update(_read_findings(name, *result, output_paths))
                    continue
                else:
                    args = _pyright(stage, options, list(targets))
                result = _process(name, programs + args, stage, deadline)
                findings.update(_read_findings(name, *result, output_paths))
            return sorted(findings)[:DIAGNOSTIC_LIMIT]
    except (OSError, UnicodeError) as exc:
        raise LintError("project lint could not prepare temporary files") from exc
