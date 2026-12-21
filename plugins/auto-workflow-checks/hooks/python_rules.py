"""Translate project configuration bytes into declarative lint options."""
from __future__ import annotations

import json
import posixpath
import re
from fnmatch import fnmatchcase


FILES = {
    "ruff": (".ruff.toml", "ruff.toml", "pyproject.toml"),
    "flake8": ("setup.cfg", "tox.ini", ".flake8"),
    "mypy": ("mypy.ini", ".mypy.ini", "pyproject.toml", "setup.cfg"),
    "pyright": ("pyrightconfig.json", "pyproject.toml"),
}
FLAKE8_EXCLUDE = [".svn", "CVS", ".bzr", ".hg", ".git", "__pycache__", ".tox", ".nox", ".eggs", "*.egg"]
PYRIGHT_EXCLUDE = ["**/node_modules", "**/__pycache__", "**/.*"]
FLAKE8_CODES = {"select", "ignore", "extend_select", "extend_ignore"}
FLAKE8_PATHS = {"exclude", "extend_exclude", "filename"}
FLAKE8_LIMITS = {"max_line_length": (1, 1000), "max_doc_length": (1, 1000), "max_complexity": (-1, 1000)}
MYPY_FLAGS = {
    "allow_redefinition", "allow_untyped_globals", "check_untyped_defs", "disallow_any_decorated",
    "disallow_any_explicit", "disallow_any_expr", "disallow_any_generics", "disallow_any_unimported",
    "disallow_incomplete_defs", "disallow_subclassing_any", "disallow_untyped_calls",
    "disallow_untyped_decorators", "disallow_untyped_defs", "implicit_optional", "implicit_reexport",
    "strict_bytes", "strict_equality", "strict_optional", "warn_no_return", "warn_redundant_casts",
    "warn_return_any", "warn_unreachable", "warn_unused_configs", "warn_unused_ignores",
}
MYPY_CODES = {"enable_error_code", "disable_error_code"}
PYRIGHT_PATHS = {"include", "exclude", "ignore", "strict_paths"}
PYRIGHT_SUPPRESSED = {
    "reportMissingImports", "reportMissingModuleSource", "reportMissingTypeStubs",
    "reportUnknownArgumentType", "reportUnknownLambdaType", "reportUnknownMemberType",
    "reportUnknownParameterType", "reportUnknownVariableType",
}
EXTRA_OPTIONS = {
    "flake8": FLAKE8_CODES | FLAKE8_PATHS | FLAKE8_LIMITS.keys() | {"per_file_ignores"},
    "mypy": {"strict", "python_version", "mypy_flags", "exclude"} | MYPY_CODES,
    "pyright": {"mode", "python_version", "python_platform", "diagnostics"} | PYRIGHT_PATHS,
}


def _invalid(tool: str, key: str) -> ValueError:
    if re.fullmatch(r"[A-Za-z0-9_-]{1,48}", key):
        return ValueError(f"{tool} has an unsupported or invalid {key} setting")
    return ValueError(f"{tool} has an unsupported setting")


def _items(value, predicate) -> bool:
    return (isinstance(value, list) and len(value) <= 128 and all(
        isinstance(item, str) and 0 < len(item) <= 240 and item.isprintable()
        and predicate(item) for item in value
    ))


def _path(pattern: str) -> bool:
    return (
        not pattern.startswith(("/", "~")) and "\\" not in pattern
        and ":" not in pattern and not re.search(r"(^|/)\.\.(/|$)", pattern)
    )


def _flake8_code(code: str) -> bool:
    return re.fullmatch(r"[A-Z]{1,4}[0-9]{0,4}", code) is not None


def _mypy_regex(pattern: str) -> bool:
    # Limit regexes evaluated inside hooks to flat alternatives with at most
    # one repeated wildcard per branch. Exclude constructs that can backtrack
    # exponentially, including quantified groups and backreferences.
    if pattern.startswith("(") and pattern.endswith(")"):
        pattern = pattern[1:-1]
    branches = re.split(r"(?<!\\)\|", pattern)
    return all(
        branch.count(".*") <= 1
        and re.fullmatch(r"(?:\\[./^$()|+*?{}\[\]\\-]|\.\*|[A-Za-z0-9 _./^$-])+", branch)
        for branch in branches
    )


def _pyright_path(pattern: str) -> bool:
    return _path(pattern) and "[" not in pattern and "]" not in pattern and all(
        "**" not in component or component == "**" for component in pattern.split("/")
    )


def _diagnostic(key: str, value) -> bool:
    return (
        re.fullmatch(r"report[A-Z][A-Za-z]{0,60}", key) is not None
        and (type(value) is bool or value in ("none", "warning", "error"))
        and (key not in PYRIGHT_SUPPRESSED or value in ("none", False))
    )


def validate_options(tool: str, options: dict) -> None:
    """Validate adapter options before they are used in a command or config."""
    for key in sorted(EXTRA_OPTIONS[tool] & options.keys()):
        value = options[key]
        if key == "python_version":
            valid = isinstance(value, str) and re.fullmatch(r"3\.(9|1[0-9])", value)
        elif tool == "flake8":
            if key in FLAKE8_LIMITS:
                minimum, maximum = FLAKE8_LIMITS[key]
                valid = type(value) is int and minimum <= value <= maximum
            elif key in FLAKE8_CODES:
                valid = _items(value, _flake8_code)
            elif key in FLAKE8_PATHS:
                valid = _items(value, lambda item: "," not in item and _path(item))
            else:
                valid = (isinstance(value, dict) and len(value) <= 128 and _items(
                    list(value), lambda item: _path(item) and not re.search(r"[,\s]", item),
                ) and all(_items(codes, _flake8_code) and codes for codes in value.values()))
        elif tool == "mypy":
            if key == "strict":
                valid = type(value) is bool
            elif key == "mypy_flags":
                valid = (isinstance(value, dict) and value.keys() <= MYPY_FLAGS
                         and all(type(flag) is bool for flag in value.values()))
            elif key in MYPY_CODES:
                valid = _items(value, lambda item: re.fullmatch(r"[a-z][a-z0-9-]*", item))
            else:
                valid = _items(value, _mypy_regex)
        elif key == "mode":
            valid = value in ("off", "basic", "standard", "strict")
        elif key == "python_platform":
            valid = value in ("All", "Darwin", "Linux", "Windows")
        elif key == "diagnostics":
            valid = (isinstance(value, dict) and len(value) <= 128 and all(
                isinstance(rule, str) and _diagnostic(rule, severity)
                for rule, severity in value.items()
            ))
        else:
            valid = _items(value, _pyright_path)
        if not valid:
            raise _invalid(tool, key)


def _json_object(pairs: list) -> dict:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate key")
    return values


def _jsonc(source: str) -> dict:
    strings = r'"(?:\\.|[^"\\])*"'
    source = re.sub(
        rf'{strings}|//[^\n]*|/\*[\s\S]*?\*/',
        lambda match: match[0] if match[0].startswith('"') else " ",
        source,
    )
    source = re.sub(
        rf'{strings}|,(?=\s*[}}\]])',
        lambda match: match[0] if match[0].startswith('"') else "",
        source,
    )
    return json.loads(source, object_pairs_hook=_json_object)


def _read(tool: str, filename: str, source: bytes, documents=None) -> dict | None:
    if filename.endswith(".toml"):
        try:
            import tomllib
        except ImportError:
            raise ValueError("TOML lint configuration requires Python 3.11 or later") from None
        try:
            if documents is not None and source in documents:
                document = documents[source]
            else:
                document = tomllib.loads(source.decode("utf-8-sig"))
                if documents is not None:
                    documents[source] = document
        except (UnicodeError, ValueError, RecursionError):
            raise ValueError("lint configuration has invalid TOML") from None
        if filename != "pyproject.toml":
            return document
        table = document.get("tool", {})
        if not isinstance(table, dict):
            raise ValueError("pyproject.toml tool must be a table")
        return table.get(tool)
    if filename == "pyrightconfig.json":
        try:
            return _jsonc(source.decode("utf-8-sig"))
        except (UnicodeError, ValueError, RecursionError):
            raise ValueError("pyright configuration has invalid JSON") from None
    import configparser

    config = configparser.ConfigParser(interpolation=None)
    try:
        config.read_string(source.decode("utf-8-sig"))
    except (UnicodeError, configparser.Error):
        raise ValueError("lint configuration has invalid INI") from None
    if tool == "flake8" and config.has_section("flake8:local-plugins"):
        raise ValueError("flake8 local plugins require a full project check")
    if tool == "mypy" and any(name.startswith("mypy-") for name in config.sections()):
        raise ValueError("mypy per-module settings require a full project check")
    if config.has_section(tool):
        if config.defaults():
            raise ValueError(f"{tool} inherited INI defaults are unsupported")
        return dict(config[tool])
    return None


def _list(value: str) -> list[str]:
    return [item for item in re.split(r"[,\s]+", value.strip()) if item]


def _boolean(value, ini: bool):
    if ini:
        if value.lower() in ("true", "yes", "on", "1"):
            return True
        if value.lower() in ("false", "no", "off", "0"):
            return False
    return value


def _flake8(table: dict) -> dict:
    options = {}
    for original, value in table.items():
        key = original.replace("-", "_")
        if key not in EXTRA_OPTIONS["flake8"] or key in options:
            raise _invalid("flake8", key)
        if key in FLAKE8_LIMITS:
            try:
                value = int(value)
            except ValueError:
                raise _invalid("flake8", key) from None
        elif key == "per_file_ignores":
            pairs = re.split(r"(?:^|[,\s]+)([^:,\s]+):", value)
            if pairs[0].strip():
                raise _invalid("flake8", key)
            value = {}
            for pattern, codes in zip(pairs[1::2], pairs[2::2]):
                value.setdefault(pattern, []).extend(_list(codes))
        else:
            value = _list(value)
        options[key] = value
    options.setdefault("exclude", FLAKE8_EXCLUDE.copy())
    return options


def _mypy(table: dict, ini: bool) -> dict:
    options, flags = {}, {}
    for key, value in table.items():
        if key in MYPY_FLAGS:
            flags[key] = _boolean(value, ini)
        elif key == "strict":
            options[key] = _boolean(value, ini)
        elif key in ("ignore_missing_imports", "explicit_package_bases", "show_error_codes") and (
            _boolean(value, ini) is True
        ):
            # The isolated adapter already supplies these exact arguments.
            continue
        elif key == "exclude":
            patterns = [value] if isinstance(value, str) else value
            if isinstance(patterns, list):
                if any(isinstance(pattern, str) and pattern.startswith("(?x)")
                       and re.search(r"\\\s|\[", pattern) for pattern in patterns):
                    raise _invalid("mypy", key)
                patterns = [
                    re.sub(r"\s+", "", pattern[4:]) if isinstance(pattern, str)
                    and pattern.startswith("(?x)") else pattern for pattern in patterns
                ]
            options[key] = patterns
        elif key in MYPY_CODES:
            options[key] = _list(value) if ini else value
        elif key == "python_version":
            options[key] = value
        else:
            raise _invalid("mypy", key)
    if flags:
        options["mypy_flags"] = flags
    return options


def _pyright(table: dict) -> dict:
    names = {
        "typeCheckingMode": "mode", "pythonVersion": "python_version", "pythonPlatform": "python_platform",
        "include": "include", "exclude": "exclude", "ignore": "ignore", "strict": "strict_paths",
    }
    options, diagnostics = {"mode": "standard"}, {}
    for key, value in table.items():
        if key in names:
            options[names[key]] = value
        elif _diagnostic(key, value):
            diagnostics[key] = value
        else:
            raise _invalid("pyright", key)
    if "exclude" not in options or options["exclude"] == []:
        options["exclude"] = PYRIGHT_EXCLUDE.copy()
    if diagnostics:
        options["diagnostics"] = diagnostics
    return options


def parse(tool: str, filename: str, source: bytes, *, documents=None) -> dict | None:
    """Read one supported config without following any references or paths."""
    if tool not in FILES or filename not in FILES[tool]:
        raise ValueError("unsupported lint configuration file")
    table = _read(tool, filename, source, documents)
    if table is None and filename != "pyrightconfig.json":
        return None
    if not isinstance(table, dict):
        raise ValueError(f"{tool} configuration must be an object")
    if tool == "ruff":
        return table
    if tool == "flake8":
        options = _flake8(table)
    elif tool == "mypy":
        options = _mypy(table, filename != "pyproject.toml")
    else:
        options = _pyright(table)
    validate_options(tool, options)
    return options


def _flake8_match(path: str, pattern: str) -> bool:
    if "/" in pattern:
        return fnmatchcase(path, posixpath.normpath(pattern))
    return fnmatchcase(path.rsplit("/", 1)[-1], pattern)


def _pyright_match(path: str, pattern: str) -> bool:
    parts = path.split("/")
    positions = {0}
    for part in pattern.split("/"):
        if not part or part == ".":
            continue
        if not positions:
            return False
        if part == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {index + 1 for index in positions
                         if index < len(parts) and fnmatchcase(parts[index], part)}
    return bool(positions)


def applies(tool: str, options: dict, path: str) -> bool:
    """Apply project filters to an explicitly supplied repository-relative path."""
    parts = path.split("/")
    parents = ["/".join(parts[:index]) for index in range(1, len(parts))]
    if tool == "flake8":
        filters = options.get("exclude", []) + options.get("extend_exclude", [])
        return (not any(_flake8_match(item, pattern) for pattern in filters for item in [*parents, path])
                and ("filename" not in options or any(
                    _flake8_match(path, pattern) for pattern in options["filename"]
                )))
    if tool == "mypy":
        return not any(re.search(pattern, item) for pattern in options.get("exclude", [])
                       for item in [*(parent + "/" for parent in parents), path])
    if tool == "pyright":
        return (
            (not options.get("include") or any(_pyright_match(path, pattern) for pattern in options["include"]))
            and not any(_pyright_match(path, pattern)
                        for key in ("exclude", "ignore") for pattern in options.get(key, []))
        )
    return True
