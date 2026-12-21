"""Choose declarative checks for captured files. Discovery never runs project commands."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import subprocess
import time

import formatters
import js_lint
import local_checks as local
import python_rules

JS = set.union(*js_lint.SUFFIXES.values())
MAX_RULE_BYTES = 2 * 1024 * 1024
MAX_NAMES = 2048
ADAPTER = {tool: module for module in (python_rules, formatters, js_lint) for tool in module.FILES}
PY_RULES = frozenset(f for mod in (python_rules, formatters) for names in mod.FILES.values() for f in names)
ESLINT_AUX = (".eslintignore", "eslint-suppressions.json")
JS_RULES = frozenset(f for names in js_lint.FILES.values() for f in names) | set(ESLINT_AUX)
MARKERS = PY_RULES | JS_RULES


class Incomplete(local.CheckError):
    """Fixed, short operator-facing reason, without tool output or configuration values."""


def supported(path, *, arc=False):
    if Path(path).suffix in JS | local.RUFF_SUFFIXES:
        return True
    if arc:
        import arc_style
        return arc_style.applies(path)
    return False


def folder(cwd):
    home = Path.home().resolve()
    if cwd in (home, cwd.parent) or cwd.is_relative_to(home / ".codex"):
        return None
    for path in (cwd, *cwd.parents):
        if path in (home, path.parent):
            break
        if any((path / name).is_file() for name in MARKERS):
            return path
    return cwd


def workspace(cwd):
    """Keep activation and file checks on the same side of the project boundary."""
    return local.boundary(cwd)[0] or folder(cwd)


def _names(sources):
    keys = set()
    seen = set()
    for path in map(PurePosixPath, sources):
        names = PY_RULES if path.suffix in local.RUFF_SUFFIXES else JS_RULES if path.suffix in JS else None
        if not names:
            continue
        for parent in path.parents:
            if (parent, names) in seen:
                break
            seen.add((parent, names))
            keys.update(str(parent / name) for name in names)
            if len(keys) > MAX_NAMES:
                raise Incomplete("Too many configuration paths for a single lint check.")
    return keys


class Rules:
    """One view of all relevant rule files, including absences and indirect extends."""
    def __init__(self, sources, read, *, arc=False):
        self.read = read
        self.names = _names(sources)
        if arc:
            import arc_style
            self.names.update(arc_style.config_paths(sources))
            if len(self.names) > MAX_NAMES:
                raise Incomplete("Too many configuration paths for Arc.")
        self.files = read(self.names)
        self.documents = {}
        self.options = {}
        self.nearest_cache = {}
        self.incomplete = set()
        self._validate_size()

    def _validate_size(self):
        if len(self.names) > MAX_NAMES or sum(map(len, self.files.values())) > MAX_RULE_BYTES:
            raise Incomplete("Project lint configuration exceeds the size limit.")

    def verify(self):
        if self.read(self.names) != self.files:
            raise local.WorkspaceBusy("Project configuration changed during the check")

    def get(self, name):
        if name not in self.names:
            self.names.add(name)
            self.files.update(self.read({name}))
            self._validate_size()
        return self.files.get(name)

    def _parse(self, tool, key):
        if (tool, key) not in self.options:
            name = posixpath.basename(key)
            try:
                args = {"documents": self.documents} if name.endswith(".toml") else {}
                self.options[tool, key] = ADAPTER[tool].parse(tool, name, self.files[key], **args)
            except (ValueError, RecursionError, TypeError) as exc:
                raise Incomplete(f"Cannot apply {tool} settings in {name}. Check the project configuration.") from exc
        return self.options[tool, key]

    def nearest(self, path, tool):
        # All caches belong to this immutable input view, never to a user or process.
        pair = posixpath.dirname(path), tool
        if pair not in self.nearest_cache:
            self.nearest_cache[pair] = self._find(path, tool)
        return self.nearest_cache[pair]

    def _find(self, path, tool):
        parents = PurePosixPath(path).parents
        for i, parent in enumerate(parents):
            for name in ADAPTER[tool].FILES[tool]:
                key = str(parent / name)
                if key not in self.files:
                    continue
                options = self._parse(tool, key)
                if options is not None:
                    if tool == "eslint":
                        if any(str(p / f) in self.files for p in parents for f in ESLINT_AUX):
                            raise Incomplete("ESLint ignore or suppression files require a full project check.")
                        if options["legacy"] and not options.get("config", {}).get("root"):
                            for p in parents[i + 1:]:
                                for f in js_lint.FILES[tool]:
                                    other = str(p / f)
                                    if other in self.files and self._parse(tool, other) is not None:
                                        raise Incomplete("Cascading ESLint settings require a full project check.")
                    return key, options
        return None, None

    def ruff_chain(self, key, options):
        chain = {}
        while key:
            if key in chain or len(chain) >= 12:
                raise Incomplete("Recursive or excessively deep Ruff extend.")
            chain[key] = self.files[key]
            if "extend" not in options:
                break
            ref = options["extend"]
            if (not isinstance(ref, str) or not ref or ref.startswith(("/", "~"))
                    or any(c in ref for c in ("$", "\\", "\0"))):
                raise Incomplete("Ruff extend must be a relative file inside this project.")
            key = posixpath.normpath(posixpath.join(posixpath.dirname(key), ref))
            local._parts(key)
            raw = self.get(key)
            if raw is None:
                raise Incomplete("Referenced Ruff configuration is unavailable in this snapshot.")
            try:
                name = "pyproject.toml" if Path(key).name == "pyproject.toml" else "ruff.toml"
                options = python_rules.parse("ruff", name, raw, documents=self.documents)
                if not isinstance(options, dict):
                    raise ValueError
            except (TypeError, ValueError, RecursionError) as exc:
                raise Incomplete("Invalid extended Ruff configuration.") from exc
        return chain

    def package_type(self, path):
        for parent in PurePosixPath(path).parents:
            key = str(parent / "package.json")
            if key in self.files:
                if ("node", key) in self.options:
                    return self.options["node", key]
                try:
                    value = json.loads(self.files[key])
                    if not isinstance(value, dict):
                        raise ValueError
                    mode = value.get("type") if value.get("type") in ("module", "commonjs") else "auto"
                    self.options["node", key] = mode
                    return mode
                except (ValueError, RecursionError) as exc:
                    raise Incomplete("Invalid package.json for the selected JavaScript file.") from exc
        return "auto"


@dataclass
class Job:
    name: str
    config: str | None
    options: dict
    files: dict[str, bytes]


def select(rules, sources, *, early=False, arc=False):
    """Group files by nearest matching tool configuration, not by the command cwd."""
    jobs = {}

    def add(tool, key, options, path):
        # The JS package type can vary across subpackages without a linter file.
        group = (tool, key, options.get("module_type"))
        jobs.setdefault(group, Job(tool, key, options, {})).files[path] = sources[path]

    for path in sources:
        suffix = Path(path).suffix
        native_style = False
        if arc:
            import arc_style
            if arc_style.applies(path):
                native_style = True
                add("ya", None, {}, path)
        if suffix in local.RUFF_SUFFIXES:
            lint = False
            for tool in python_rules.FILES:
                if tool != "ruff" and suffix not in local.linters.SUFFIXES[tool]:
                    continue
                if early and tool in ("mypy", "pyright"):
                    continue
                key, opts = rules.nearest(path, tool)
                if key is not None:
                    lint |= tool in ("ruff", "flake8")
                    relative = posixpath.relpath(path, posixpath.dirname(key) or ".")
                    if tool == "ruff" or python_rules.applies(tool, opts, relative):
                        add(tool, key, opts, path)
            if not lint:
                add("ruff", None, {}, path)
            if not native_style and suffix in formatters.SUFFIXES:
                for tool in formatters.FILES:
                    key, opts = rules.nearest(path, tool)
                    if key is not None:
                        add(tool, key, opts, path)
        elif suffix in JS:
            configured = False
            for tool, suffixes in js_lint.SUFFIXES.items():
                if suffix in suffixes:
                    key, opts = rules.nearest(path, tool)
                    if key is not None:
                        add(tool, key, opts, path)
                        configured = True
            if not configured and suffix in local.linters.SUFFIXES["node"]:
                add("node", None, {"module_type": rules.package_type(path)}, path)
            elif suffix not in js_lint.SUFFIXES["eslint"]:
                if rules.nearest(path, "eslint")[0]:
                    rules.incomplete.add("ESLint for TypeScript needs a project parser. Run the project check.")
    return list(jobs.values())


def program(name, root, data, *, external_only=False, generations=None):
    """Use a private tool installation or an external, absolute command on the host."""
    if name == "ya":
        import arc_style
        try:
            return arc_style.resolve(root)
        except local.CheckError as exc:
            raise Incomplete("ya unavailable. Check the installed native Arcadia tools.") from exc
    directories = [data / "tools" / "bin"]
    if not external_only:
        import provision
        try:
            if binary := provision.managed(name, root, data, generations):
                return str(binary)
        except (OSError, local.CheckError) as exc:
            raise Incomplete(f"{name} setup incomplete. Start a new session to retry.") from exc
    if name == "ruff":
        # Previous installations placed this reviewed tool in a versioned directory.
        directories.append((data / local.PILOT_RUFF).parent)
    directories.extend(Path(p) for p in os.get_exec_path() if Path(p).is_absolute())
    for directory in directories:
        candidate = directory / name
        try:
            if candidate.is_file() and local.installed_tool(candidate, root, lint_tool=name):
                return str(candidate)
        except (OSError, RuntimeError):
            continue
    raise Incomplete(f"{name} unavailable. Check the installed tool outside the project.")


class Tools:
    """Resolve each executable once per check and invalidate on replacement."""
    def __init__(self, root, data):
        self.root, self.data = root, data
        self.selected = {}
        self.generations = {}

    def __call__(self, name):
        if name not in self.selected:
            path = program(name, self.root, self.data, generations=self.generations)
            self.selected[name] = path, local._stamp(os.stat(path))
        return self.selected[name][0]

    def verify(self):
        for path, stamp in self.selected.values():
            if local._stamp(os.stat(path)) != stamp:
                raise local.WorkspaceBusy("Installed tool changed during lint")


def _relative(job):
    parent = posixpath.dirname(job.config) if job.config else ""
    if not parent:
        return "", job.files
    prefix = parent + "/"
    return prefix, {path.removeprefix(prefix): content for path, content in job.files.items()}


def _ruff(root, binary, rules, job, deadline, *, pinned=False):
    if not job.config:
        return local.check_sources(root, {}, (Path(binary), None), job.files,
                                   deadline=deadline, ruff_timeout=10)
    # A separate tree is essential: --config resolves relative settings against
    # cwd. Supplying the worktree path would also let Ruff read unstaged rules.
    import tempfile
    configs = rules.ruff_chain(job.config, job.options)
    prefix, sources = ("", job.files) if pinned else _relative(job)
    with tempfile.TemporaryDirectory(prefix="awc-ruff-", dir=local.linters.temporary_parent(root)) as tmp:
        stage = Path(tmp)
        for key, raw in configs.items():
            dest = stage / key
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as stream:
                stream.write(raw)
        output = local.check_sources(stage / prefix, {}, (Path(binary), stage / job.config),
                                     sources, deadline=deadline, ruff_timeout=10)
        return [local._single_line(prefix + line, 512) for line in output]


def check_policy(root, active, settings, sources, read, *, deadline, early=False):
    """Keep legacy explicit installations, but isolate their Ruff rules as well."""
    timeout = 15 if early else 10
    if not settings or settings[1] is None:
        return local.check_sources(root, active, settings, sources, deadline=deadline, ruff_timeout=timeout)
    binary, config = settings
    external = not config.is_relative_to(root)
    if external:
        # A pinned external file is operator-supplied. Never walk its parent for extends.
        def read(names):
            return local.read_sources(config.parent, names, limit=MAX_RULE_BYTES)
    key = config.name if external else config.relative_to(root).as_posix()
    rules = Rules([], read)
    raw = rules.get(key)
    if raw is None:
        raise Incomplete("Explicit Ruff configuration is missing from this snapshot.")
    try:
        name = "pyproject.toml" if config.name == "pyproject.toml" else "ruff.toml"
        options = python_rules.parse("ruff", name, raw)
        if not isinstance(options, dict) or (external and "extend" in options):
            raise ValueError
    except (ValueError, RecursionError, TypeError) as exc:
        raise Incomplete("Invalid or non-self-contained external Ruff configuration.") from exc
    issues = _ruff(root, binary, rules, Job("ruff", key, options, sources), deadline, pinned=True)
    if active.get("linters") and len(issues) < local.DIAGNOSTIC_LIMIT:
        issues.extend(local.check_sources(root, active, None, sources,
                                          deadline=deadline, ruff_timeout=timeout))
    rules.verify()
    return issues[:local.DIAGNOSTIC_LIMIT]


def _execute(root, tools, rules, job, deadline):
    name = job.name
    binary = tools(name)
    if name == "ruff":
        return _ruff(root, binary, rules, job, deadline)
    if name == "ya":
        import arc_style
        import provision
        try:
            cache = provision.arc_cache(tools.data, binary)
        except (OSError, local.CheckError) as exc:
            raise Incomplete("Arc formatter setup incomplete. Start a new Arc session to retry.") from exc
        return arc_style.check(root, binary, job.files, rules=rules, deadline=deadline, cache=cache)
    prefix, sources = _relative(job)
    if name in formatters.FILES:
        result = formatters.check(root, name, binary, job.options, sources, deadline=deadline)
    elif name in js_lint.FILES:
        node = tools("node") if js_lint.needs_node(name, binary) else ""
        result = js_lint.check(root, name, binary, node, job.options, sources, deadline=deadline)
    else:
        options = dict(job.options, executable=binary)
        if name == "pyright":
            options["node"] = tools("node")
        settings = {"linters": {name: options}}
        result = local.check_sources(root, settings, None, sources, deadline=deadline, ruff_timeout=10)
    return [local._single_line(prefix + item, 512) for item in result]


def check(root, data, sources, read, *, early, arc, deadline):
    rules = Rules(sources, read, arc=arc)
    jobs = select(rules, sources, early=early, arc=arc)
    tools = Tools(root, data)
    findings, problems = [], sorted(rules.incomplete)
    for job in jobs:
        if time.monotonic() >= deadline:
            problems.append("Lint deadline reached.")
            break
        try:
            findings.extend(_execute(root, tools, rules, job, deadline))
        except Incomplete as exc:
            problems.append(str(exc))
        except (local.CheckError, OSError, ValueError, subprocess.TimeoutExpired):
            problems.append(f"{job.name} could not check this snapshot. Verify the tool and project rules.")
        if len(findings) >= local.DIAGNOSTIC_LIMIT:
            break
    if time.monotonic() >= deadline:
        raise Incomplete("Lint deadline reached.")
    rules.verify()
    tools.verify()
    if problems:
        message = " ".join(list(dict.fromkeys(problems))[:3])
        if not findings:
            raise Incomplete(message)
        findings = findings[:local.DIAGNOSTIC_LIMIT - 1] + ["Additional checks incomplete. " + message]
    return findings[:local.DIAGNOSTIC_LIMIT] if jobs else None
