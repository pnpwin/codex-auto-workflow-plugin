"""Recommend bounded test suites and attest explicitly requested, completed runs."""

import hashlib
from importlib.machinery import PathFinder
import importlib.util
from itertools import islice
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys

SUITES = {
    "unittest": ["-B", "-u", "-m", "unittest", "discover", "-s", "tests", "-q"],
    "unittest-root": ["-B", "-u", "-m", "unittest", "discover", "-s", ".", "-q"],
    "pytest": [
        "-I", "-B", "-c",
        "import os, sys, pytest; sys.path.insert(0, os.getcwd()); "
        "raise SystemExit(pytest.main(sys.argv[1:]))",
        "-q", "-p", "no:cacheprovider",
    ],
    "node": ["node", "--test", "--test-reporter=tap", "--"],
}
COUNTERS = {"ran", "passed", "failed", "skipped", "deselected"}
DIAGNOSTICS = (None, "runtime-unavailable", "pytest-unavailable", "dependency-unavailable",
               "import-unconfirmed", "execution-unconfirmed")
TEST_PATH = re.compile(r"tests/[^/]+\Z")
NODE_PATH = re.compile(r"tests/[\w. -]+\.test\.js\Z")
OUTPUT_LIMIT = 1024 * 1024
MISSING_MODULE = r"ModuleNotFoundError: No module named ['\"]([a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*)['\"]"
DECLARED_IMPORTS = {"yaml": "PyYAML"}


def test_paths(root, files=None):
    directory = root / "tests"
    if directory.is_symlink():
        return []
    if files is None:
        if not directory.is_dir():
            return []
        files = (f"tests/{item.name}" for item in directory.iterdir())
    return sorted(path for path in files if TEST_PATH.fullmatch(path)
                  and not (root / path).is_symlink() and (root / path).is_file())


def configured_pytest(root, files):
    config = root / "pytest.ini"
    if (files is None or config.name in files) and config.is_file() and not config.is_symlink():
        return True
    config = root / "pyproject.toml"
    if (files is not None and config.name not in files) or not config.is_file() or config.is_symlink():
        return False

    import tomllib

    with config.open("rb") as handle:
        data = handle.read(131073)
    if len(data) > 131072:
        return False
    tool = tomllib.loads(data.decode("utf-8")).get("tool", {})
    return isinstance(tool, dict) and isinstance(tool.get("pytest"), dict)


def recommend_suite(root, files=None):
    """Return a local candidate using the supported top-level project signals."""
    root = Path(root)
    try:
        paths = test_paths(root, files)
        python = any(Path(path).match("test*.py") for path in paths)
        if not (root / "tests").exists() and not (root / "tests").is_symlink():
            python = any((files is None or item.name in files) and item.is_file() and not item.is_symlink()
                         for item in root.glob("test*.py"))
        node = any(path.endswith(".test.js") for path in paths)
        pytest = configured_pytest(root, files)
    except (ImportError, OSError, ValueError):
        return None
    if node:
        return None if python or pytest else "node"
    if pytest:
        return "pytest"
    if not python:
        return None
    return "unittest" if paths else "unittest-root"


def command(name, modules=()):
    """Match the exact invocation. No shell suffix, redirection or extra arguments."""
    return shlex.join([sys.executable, "-I", "-B", str(Path(__file__).resolve()), name, *modules])


def selection(modules):
    if not modules:
        return None
    if (len(modules) > 32 or len(modules) != len(set(modules))
            or not all(re.fullmatch(r"test[a-zA-Z0-9_]{0,100}", m) for m in modules)):
        raise ValueError("invalid unittest module list")
    return hashlib.sha256(json.dumps(list(modules)).encode()).hexdigest()


def classify(args):
    if not isinstance(args, dict) or set(args) != {"command"}:
        return None
    for name in SUITES:
        if args["command"] == command(name):
            return name, "runner"
    prefix = command("unittest") + " "
    raw = args["command"]
    if isinstance(raw, str) and raw.startswith(prefix) and len(raw) - len(prefix) <= 3360:
        try:
            scope = selection(raw[len(prefix):].split(" "))
        except ValueError:
            return None
        return "unittest", "runner", scope
    for name, calls in {
        "unittest-root": (
            "python3 -B -m unittest -q", "python3 -m unittest", "python -m unittest",
            "python3 -m unittest -q", "python -m unittest -q",
            "python3 -m unittest discover", "python3 -m unittest discover -s .",
            "python3 -B -m unittest discover -s . -q",
        ),
        "unittest": (
            "python3 -m unittest discover -s tests", "python -m unittest discover -s tests",
            "python3 -m unittest discover -s tests -q", "python -m unittest discover -s tests -q",
            "python3 -B -m unittest discover -s tests -q",
        ),
        "pytest": ("pytest", "pytest -q", "python3 -m pytest -q", "python -m pytest -q"),
        "node": ("node --test",),
    }.items():
        if args["command"] in calls:
            return name, "native"
    return None


def suite_key(spec, root):
    """Keep obligations for root, tests/ and named modules distinct."""
    if len(spec) == 3:
        return "unittest-selected"
    if spec == ("unittest", "runner") and not (Path(root) / "tests").exists():
        return "unittest-root"  # compatibility with the earlier automatic fallback
    return spec[0]


def interrupted(result):
    return any(result.get(key) for key in ("interrupted", "timed_out", "cancelled",
                                           "canceled", "truncated", "isError", "error"))


def completed_code(result):
    if not isinstance(result, dict):
        return None
    codes = [result[key] for key in ("exit_code", "returncode") if key in result]
    if (not codes or any(type(code) is not int or code != codes[0] for code in codes)
            or not -255 <= codes[0] <= 255 or result.get("session_id") is not None
            or interrupted(result) or type(result.get("success", True)) is not bool
            or result.get("status") not in (None, "completed", "success", "failed")
            or codes[0] == 0 and (result.get("success") is False or result.get("status") == "failed")):
        return None
    return codes[0]


def counts(ran, failed=0, skipped=0, deselected=0):
    return {"ran": ran, "passed": max(0, ran - failed - skipped), "failed": failed,
            "skipped": skipped, "deselected": deselected}


def unittest_counts(detail):
    result = re.search(r"(?m)^-{70}\nRan (\d{1,9}) tests? in \d+\.\d+s\n\n"
                       r"(OK|FAILED|NO TESTS RAN)(?: \(([^\n()]*)\))?\s*\Z", detail)
    if result is None:
        return {}
    ran, status, qualifiers = result.groups()
    if status == "NO TESTS RAN":
        return counts(0) if ran == "0" and qualifiers is None else {}
    values = {}
    if qualifiers:
        for field in qualifiers.split(", "):
            value = re.fullmatch(r"(failures|errors|skipped|expected failures|unexpected successes)=(\d{1,9})",
                                 field)
            if value is None or value[1] in values:
                return {}
            values[value[1]] = int(value[2])
    failed = sum(values.get(key, 0) for key in ("failures", "errors", "unexpected successes"))
    skipped = values.get("skipped", 0) + values.get("expected failures", 0)
    if (status == "OK") != (failed == 0):
        return {}
    # Failed subtests or class fixtures can add outcomes beyond the reported test count.
    return counts(int(ran), failed, skipped)


def pytest_counts(detail, code):
    if not detail.strip():
        return {}
    last = detail.strip().splitlines()[-1].strip("= ")
    match = re.fullmatch(r"(.+) in \d+\.\d+s", last)
    if not match:
        return {}
    terms = match[1].split(", ")
    if terms == ["no tests ran"] and code == 5:
        return counts(0)
    values = {}
    for term in terms:
        value = re.fullmatch(r"(\d{1,9}) (passed|failed|skipped|errors?|warnings?|xfailed|xpassed|deselected)"
                             r"( during collection)?", term)
        if value is None or (value[3] and value[2] not in {"error", "errors"}):
            return {}
        key = {"errors": "error", "warnings": "warning"}.get(value[2], value[2])
        if key in values:
            return {}
        values[key] = int(value[1])
    failed = values.get("failed", 0) + values.get("error", 0) + values.get("xpassed", 0)
    skipped = values.get("skipped", 0) + values.get("xfailed", 0)
    if code == 5 and not (failed or skipped or values.get("passed") or values.get("deselected")):
        return counts(0)
    return counts(values.get("passed", 0) + failed + skipped, failed, skipped, values.get("deselected", 0))


def node_counts(detail, paths=()):
    result = re.search(r"(?m)^1\.\.\d{1,9}\n# tests (\d{1,9})\n# suites \d{1,9}\n"
                       r"# pass (\d{1,9})\n# fail (\d{1,9})\n# cancelled (\d{1,9})\n"
                       r"# skipped (\d{1,9})\n# todo (\d{1,9})\n# duration_ms \d+(?:\.\d+)?\s*\Z", detail)
    if not result:
        return {}
    ran, passed, failed, cancelled, skipped, todo = map(int, result.groups())
    if ran != passed + failed + cancelled + skipped + todo:
        return {}
    file_passes = sum(line in paths for line in re.findall(r"(?m)^ok \d+ - ([^\r\n]+)$", detail))
    if file_passes > passed:
        return {}
    return counts(ran - file_passes, failed, cancelled + skipped + todo)


def summary(name, detail, code):
    detail = detail.replace("\r\n", "\n")
    if name in ("unittest", "unittest-root"):
        return unittest_counts(detail)
    if name == "pytest":
        return pytest_counts(detail, code)
    return node_counts(detail)


def outcome(name, code, totals, diagnostic=None):
    if diagnostic in ("import-unconfirmed", "execution-unconfirmed"):
        return "inconclusive"
    if diagnostic is not None:
        return "environment"
    if not totals:
        return "inconclusive"
    if totals["failed"] and (code == 1 or (name == "pytest" and code == 2)):
        return "defect"
    if totals["skipped"] or totals["deselected"] or totals["failed"]:
        return "inconclusive"
    if totals["passed"] and code == 0:
        return "passed"
    no_tests_exit = {"pytest": (5,), "unittest": (0, 5), "unittest-root": (0, 5), "node": (0,)}
    if not totals["ran"] and code in no_tests_exit[name]:
        return "empty"
    return "inconclusive"


def cwd_digest(root):
    return hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()


def valid_counts(totals):
    return isinstance(totals, dict) and (not totals or (
        set(totals) == COUNTERS
        and all(type(value) is int and 0 <= value <= 3_000_000_000 for value in totals.values())
        and totals["passed"] == max(0, totals["ran"] - totals["failed"] - totals["skipped"])
    ))


def shell_code(code):
    return code if code >= 0 else 128 - code


def missing_imports(name, detail, failed):
    """Require every recorded failure to terminate with a missing-module error."""
    if name in ("unittest", "unittest-root"):
        body = re.split(r"(?m)^-{70}\nRan \d", detail)[0]
        blocks = re.split(r"(?m)^={70}\n(?:ERROR|FAIL): [^\n]+\n-{70}\n", body)[1:]
        patterns = [re.fullmatch(MISSING_MODULE, block.strip().splitlines()[-1])
                    for block in blocks if block.strip()]
        return [match[1] for match in patterns] if len(patterns) == failed and all(patterns) else []
    if name == "pytest":
        matches = re.findall(r"(?m)^E +" + MISSING_MODULE + r" *$", detail)
        return matches if len(matches) == failed else []
    return []


def dependency_evidence(root, package, module):
    """Inspect bounded, ordinary requirements files and detect project-local module names."""
    requirement = re.compile(rf"(?im)^\s*{re.escape(package)}\s*(?:[=<>!~]=?\s*[\w.*,+-]+)?\s*(?:#[^\n]*)?$")
    pending = [(root, 0)]
    declared = False
    visited = 0
    while pending and visited < 256:
        directory, depth = pending.pop()
        visited += 1
        if (directory / f"{module}.py").exists() or (directory / module).exists():
            return False
        config = directory / "requirements.txt"
        if config.is_file() and not config.is_symlink():
            with config.open("rb") as handle:
                content = handle.read(65537)
            if len(content) <= 65536:
                declared |= bool(requirement.search(content.decode("utf-8", errors="replace")))
        if depth < 8:
            pending.extend((child, depth + 1) for child in islice(directory.iterdir(), 256)
                           if not child.name.startswith(".")
                           and child.name not in {"node_modules", "__pycache__", "build", "dist", "vendor", "venv"}
                           and not child.is_symlink() and child.is_dir())
    return declared and not pending


def import_diagnostic(name, detail, code, totals, root, *, check_environment):
    if outcome(name, code, totals) != "defect":
        return None
    if name in ("unittest", "unittest-root"):
        blocks = re.split(r"(?m)^={70}\n(?:ERROR|FAIL): [^\n]+\n-{70}\n",
                          re.split(r"(?m)^-{70}\nRan \d", detail)[0])[1:]
        # A permission failure can equally be an incorrect path or a sandbox rule.
        # Never suggest changing code or permissions on this symptom alone.
        if len(blocks) == totals["failed"] and all(
                b.strip() and b.strip().splitlines()[-1].startswith("PermissionError:") for b in blocks):
            return "execution-unconfirmed"
    missing = missing_imports(name, detail, totals["failed"])
    if not missing:
        return None
    modules = set(missing)
    for module in modules:
        top_level = module.split(".", 1)[0]
        if PathFinder.find_spec(top_level, [str(root), str(root / "tests")]) is not None:
            return None
    if check_environment and modules <= DECLARED_IMPORTS.keys():
        lookup = [path for path in sys.path if path]
        try:
            if all(PathFinder.find_spec(module, lookup) is None
                   and dependency_evidence(root, DECLARED_IMPORTS[module], module) for module in modules):
                return "dependency-unavailable"
        except OSError:
            pass
    return "import-unconfirmed"


def receipt(spec, response, root):
    """Verify a runner envelope or record a completed native invocation."""
    name, source = spec[:2]
    scoped = len(spec) == 3
    code = completed_code(response)
    if isinstance(response, dict):
        if code is None:
            return None
        detail = response.get("stdout", response.get("output"))
        if source == "native" and response.get("stderr") and isinstance(response["stderr"], str):
            detail = response["stderr"]
    else:
        detail = response
    if source == "native":
        detail = detail[-262144:].replace("\r\n", "\n") if isinstance(detail, str) else ""
        totals = summary(name, detail, code) if code is not None else {}
        diagnostic = import_diagnostic(name, detail, code, totals, Path(root), check_environment=False)
        state = outcome(name, code, totals, diagnostic)
        return {"suite": name, "source": "native", "exit": code, "summary": totals,
                "outcome": "inconclusive" if state == "passed" else state}
    if not isinstance(detail, str) or not 1 <= len(detail) <= 16384:
        return None
    try:
        row = json.loads(detail)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(row, dict)
            or set(row) != {"awc_suite", "exit", "sha256", "summary", "diagnostic", "cwd"} | ({"selection"} if scoped else set())
            or scoped and row["selection"] != spec[2]
            or row["cwd"] != cwd_digest(root)
            or row["awc_suite"] != name or type(row["exit"]) is not int
            or not -127 <= row["exit"] <= 255
            or code is not None and shell_code(row["exit"]) != code
            or not valid_counts(row["summary"])
            or row["diagnostic"] not in DIAGNOSTICS
            or row["diagnostic"] in {"runtime-unavailable", "pytest-unavailable"}
            and (row["exit"] != 127 or row["summary"])
            or row["diagnostic"] == "pytest-unavailable" and name != "pytest"
            or row["diagnostic"] in {"dependency-unavailable", "import-unconfirmed", "execution-unconfirmed"}
            and outcome(name, row["exit"], row["summary"]) != "defect"
            or not isinstance(row["sha256"], str) or not re.fullmatch("[0-9a-f]{64}", row["sha256"])
            or detail.strip() != json.dumps(row, separators=(",", ":"), sort_keys=True)):
        return None
    return {"suite": name, "source": "runner", "exit": row["exit"], "shell_exit": code,
            **({"selection": spec[2]} if scoped else {}),
            **({"diagnostic": row["diagnostic"]} if row["diagnostic"] else {}),
            "summary": row["summary"], "output": row["sha256"],
            "outcome": outcome(name, row["exit"], row["summary"], row["diagnostic"])}


def run(name, root, modules=()):
    digest = hashlib.sha256()
    if name == "pytest" and importlib.util.find_spec("pytest") is None:
        return 127, digest.hexdigest(), {}, "pytest-unavailable"
    if name in ("unittest", "unittest-root") and (root / "tests").is_symlink():
        return 2, digest.hexdigest(), {}, None
    if modules:
        selection(modules)
        if name != "unittest" or (root / "tests" / "__init__.py").is_symlink() or not all(
                (root / "tests" / (m + ".py")).is_file() and not (root / "tests" / (m + ".py")).is_symlink()
                for m in modules):
            return 2, digest.hexdigest(), {}, None
        # Named modules also work for projects where tests/ is not a package.
        if (root / "tests" / "__init__.py").is_file():
            argv = [sys.executable, "-B", "-u", "-m", "unittest", "-q",
                    *("tests." + m for m in modules)]
        else:
            argv = [sys.executable, "-B", "-u", "-c",
                    "import sys,unittest; sys.path.insert(0,'tests'); unittest.main(module=None)",
                    "-q", *modules]
    elif name == "unittest" and not (root / "tests").exists():
        if not any(item.is_file() and not item.is_symlink() for item in root.glob("test*.py")):
            return 0, digest.hexdigest(), counts(0), None
        argv = [sys.executable, "-B", "-m", "unittest", "discover", "-s", ".", "-q"]
    elif name == "node":
        paths = [path for path in test_paths(root) if path.endswith(".test.js")]
        if not paths:
            return 0, digest.hexdigest(), counts(0), None
        if not all(NODE_PATH.fullmatch(path) for path in paths):
            return 2, digest.hexdigest(), {}, None
        argv = [*SUITES[name], *(f"./{path}" for path in paths)]
    else:
        argv = [sys.executable, *SUITES[name]]
    tail = b""
    output_size = 0
    try:
        proc = subprocess.Popen(argv, cwd=root, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except (FileNotFoundError, PermissionError):
        return 127, digest.hexdigest(), {}, "runtime-unavailable"
    with proc:
        for chunk in iter(lambda: proc.stdout.read(65536), b""):
            digest.update(chunk)
            output_size += len(chunk)
            tail = (tail + chunk)[-OUTPUT_LIMIT:]
        code = proc.wait()
    detail = tail.decode("utf-8", errors="replace").replace("\r\n", "\n")
    if name == "node":
        # A JavaScript file with no registered tests gets a synthetic passing TAP row.
        # Count actual tests only, and require complete output to exclude all such rows.
        aliases = {alias for path in paths for alias in (path, f"./{path}", str(root / path))}
        totals = node_counts(detail, aliases) if output_size <= OUTPUT_LIMIT else {}
    else:
        totals = summary(name, detail, code)
    diagnostic = import_diagnostic(name, detail, code, totals, root, check_environment=True)
    return code, digest.hexdigest(), totals, diagnostic


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in SUITES or len(sys.argv) > 2 and sys.argv[1] != "unittest":
        raise SystemExit("usage: suite.py unittest [test_module ...] | unittest-root | pytest | node")
    name = sys.argv[1]
    modules = sys.argv[2:]
    scope = selection(modules)
    root = Path.cwd()
    code, digest, totals, diagnostic = run(name, root, modules)
    report = dict(awc_suite=name, exit=code, cwd=cwd_digest(root), sha256=digest,
                  summary=totals, diagnostic=diagnostic)
    if scope:
        report["selection"] = scope
    print(json.dumps(report, separators=(",", ":"), sort_keys=True))
    raise SystemExit(shell_code(code))


if __name__ == "__main__":
    main()
