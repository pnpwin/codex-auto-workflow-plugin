"""Check captured Python bytes with explicitly configured formatters."""

from __future__ import annotations

import json
import re
from pathlib import Path

if __package__:
    from . import linters, local_checks
else:
    import linters
    import local_checks


FILES = {"black": ("pyproject.toml",), "isort": (".isort.cfg", "pyproject.toml")}
SUFFIXES = {".py", ".pyi", ".pyw"}
BLACK_FLAGS = {
    "skip_string_normalization", "skip_magic_trailing_comma", "preview", "unstable",
}
BLACK_TEXT = {"include", "exclude", "extend_exclude", "force_exclude", "required_version"}
ISORT_FLAGS = {
    "atomic", "balanced_wrapping", "case_sensitive", "combine_as_imports", "combine_straight_imports",
    "force_alphabetical_sort", "force_alphabetical_sort_within_sections", "force_single_line",
    "force_sort_within_sections", "from_first", "include_trailing_comma", "length_sort", "no_sections",
    "order_by_type", "reverse_relative", "use_parentheses",
}
ISORT_NUMBERS = {
    "force_grid_wrap", "line_length", "lines_after_imports", "lines_between_sections",
    "lines_between_types", "multi_line_output", "wrap_length",
}
ISORT_IMPORTS = {
    "extra_standard_library", "known_first_party", "known_future_library", "known_local_folder",
    "known_standard_library", "known_third_party",
}
ISORT_LISTS = {
    "extend_skip", "extend_skip_glob", "force_to_top", "forced_separate", "no_lines_before",
    "sections", "skip", "skip_glob", "src_paths", *ISORT_IMPORTS,
}
# An unknown profile or sort order makes isort load executable entry points.
ISORT_PROFILES = {"appnexus", "attrs", "black", "django", "google", "hug", "open_stack", "plone",
                  "pycharm", "wemake"}


def _ini_value(key: str, value: str):
    import configparser
    if key in ISORT_FLAGS:
        return configparser.ConfigParser.BOOLEAN_STATES.get(value.lower(), value)
    if key in ISORT_NUMBERS and re.fullmatch(r"-?[0-9]{1,4}", value):
        return int(value)
    if key in ISORT_LISTS:
        return [part.strip() for part in re.split(r"[,\n]", value) if part.strip()]
    return value


def _text(value) -> bool:
    return isinstance(value, str) and len(value) <= 4096 and "\x00" not in value


def _relative(value: str) -> bool:
    return bool(value) and not value.startswith(("/", "~")) and "\\" not in value and (
        ".." not in value.split("/")
    )


def _validate(tool: str, key: str, value) -> None:
    flags = BLACK_FLAGS if tool == "black" else ISORT_FLAGS
    if key in flags:
        valid = type(value) is bool
    elif key == "line_length" or (tool == "isort" and key in ISORT_NUMBERS):
        minimum = 1 if key == "line_length" else -1 if key == "lines_after_imports" else 0
        valid = type(value) is int and minimum <= value <= 1000
    elif tool == "black" and key in BLACK_TEXT:
        valid = _text(value)
    elif tool == "black" and key == "target_version":
        valid = isinstance(value, list) and len(value) <= 32 and all(
            isinstance(item, str) and re.fullmatch(r"py[23][0-9]{1,2}", item) for item in value
        )
    elif tool == "isort" and key in ISORT_LISTS:
        valid = isinstance(value, list) and len(value) <= 128 and all(
            _text(item) and item.isprintable()
            and (key not in ISORT_IMPORTS or "/" not in item and "\\" not in item)
            and (key not in {"skip", "extend_skip", "src_paths"} or _relative(item))
            for item in value
        )
    elif tool == "isort" and key == "profile":
        valid = isinstance(value, str) and value in ISORT_PROFILES
    elif tool == "isort" and key == "sort_order":
        valid = value in ("natural", "native")
    elif tool == "isort" and key == "py_version":
        valid = isinstance(value, str) and re.fullmatch(r"(?:auto|all|(?:py)?[23][0-9]{0,2})", value)
    else:
        valid = False
    if not valid:
        raise ValueError(f"{tool} setting {linters._one_line(key, 64)!r} is unsupported")


def parse(tool: str, filename: str, source: bytes, *, documents=None) -> dict | None:
    """Return bounded declarative options for one explicitly enabled formatter."""
    if filename not in FILES.get(tool, ()):
        raise ValueError("unsupported formatter configuration file")
    if filename == "pyproject.toml":
        table = linters.python_rules._read(tool, filename, source, documents)
    else:
        import configparser
        config = configparser.ConfigParser(interpolation=None)
        try:
            config.read_string(source.decode("utf-8-sig"))
            table = dict(config["settings"]) if config.has_section("settings") else None
        except (UnicodeError, configparser.Error):
            raise ValueError("isort configuration has invalid INI") from None
        if table is not None and config.defaults():
            raise ValueError("isort inherited INI defaults are unsupported")
    if table is None:
        return None
    if not isinstance(table, dict):
        raise ValueError(f"{tool} configuration must be a table")
    options = {}
    for name, value in table.items():
        key = name.replace("-", "_") if tool == "black" else name
        if key in options:
            raise ValueError(f"{tool} setting specified twice")
        if filename == ".isort.cfg":
            value = _ini_value(key, value)
        _validate(tool, key, value)
        options[key] = value
    return options


def _config(tool: str, options: dict) -> str:
    lines = [f"[tool.{tool}]"]
    for key, value in options.items():
        _validate(tool, key, value)
        name = key.replace("_", "-") if tool == "black" else key
        serialized = json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")
        lines.append(f"{name} = {serialized}")
    if tool == "isort":
        lines.append("filter_files = true")
    return "\n".join(lines) + "\n"


def _findings(tool: str, paths: dict[str, str], status: int, stdout: str, stderr: str) -> list[str]:
    if tool == "black":
        if stdout or any(line.startswith("Invalid config keys detected:") for line in stderr.splitlines()):
            raise linters.LintError("Black did not report a complete check")
        hits = [line.removeprefix("would reformat ") for line in stderr.splitlines()
                if line.startswith("would reformat ")]
        label = "would reformat"
    else:
        prefix, suffix = "ERROR: ", " Imports are incorrectly sorted and/or formatted."
        records = stderr.splitlines()
        hits = [line[len(prefix):-len(suffix)] for line in records
                if line.startswith(prefix) and line.endswith(suffix)]
        if len(hits) != len(records) or any(
            not re.fullmatch(r"Skipped [0-9]+ files?", line) for line in stdout.splitlines()
        ):
            raise linters.LintError("isort did not report a complete check")
        label = "imports would be reordered or reformatted"
    if status not in (0, 1) or bool(hits) != (status == 1) or any(hit not in paths for hit in hits):
        raise linters.LintError(f"{tool} did not report a complete check (exit {status})")
    return [f"{path}:1:1: [{tool}] {label}"
            for path in sorted({paths[hit] for hit in hits})[:linters.DIAGNOSTIC_LIMIT]]


def check(
    root: Path, tool: str, executable: str, options: dict, sources: dict[str, bytes], *,
    deadline: float,
) -> list[str]:
    """Run an installed formatter in check mode using only supplied project bytes."""
    import tempfile
    files = {path: content for path, content in sources.items() if Path(path).suffix in SUFFIXES}
    if not files:
        return []
    if len(files) > linters.MAX_FILES or sum(map(len, files.values())) > linters.MAX_INPUT:
        raise local_checks.CheckError(f"{tool} input exceeds its size limit")
    try:
        if tool not in FILES or not Path(executable).is_absolute():
            raise linters.LintError("an installed formatter executable is required")
        binary, _ = linters._binary(root.resolve(), executable, tool)
        settings = _config(tool, options)
        linters._remaining(deadline)
        with tempfile.TemporaryDirectory(prefix="awc-format-", dir=linters.temporary_parent(root)) as tmp:
            stage = Path(tmp)
            source = stage / "source"
            linters._stage_files(source, files, deadline)
            if tool == "black":
                # Anchor Black's relative filters while keeping its TOML outside the scanned tree.
                (source / ".git").mkdir()
                config = stage / "pyproject.toml"
                args = ["--check", "--workers", "1", "--config", str(config), str(source)]
            else:
                # isort resolves exact relative skip paths against the process cwd.
                stage = source
                config = source / "pyproject.toml"
                args = ["--check-only", "--settings-path", str(config), "--",
                        *(str(source / path) for path in sorted(files))]
            config.write_text(settings, encoding="utf-8")
            targets = {str(source / path): path for path in files}
            targets.update({str((source / path).relative_to(stage)): path for path in files})
            result = linters._process(tool, [str(binary), *args], stage, deadline)
            return _findings(tool, targets, *result)
    except (OSError, ValueError, RuntimeError) as exc:
        raise local_checks.CheckError(f"{tool} check incomplete"
                                      + (f": {exc}" if isinstance(exc, linters.LintError) else "")) from exc
