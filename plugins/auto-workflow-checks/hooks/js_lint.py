"""Use declarative ESLint and Biome settings against captured source bytes."""

from __future__ import annotations

import json
from pathlib import Path

if __package__:
    from . import linters, local_checks, python_rules
else:
    import linters
    import local_checks
    import python_rules


FILES = {
    "eslint": (
        "eslint.config.js", "eslint.config.mjs", "eslint.config.cjs",
        "eslint.config.ts", "eslint.config.mts", "eslint.config.cts",
        ".eslintrc.js", ".eslintrc.cjs", ".eslintrc.yaml", ".eslintrc.yml",
        ".eslintrc.json", ".eslintrc", "package.json",
    ),
    "biome": ("biome.json", "biome.jsonc"),
}
SUFFIXES = {
    "eslint": {".js", ".mjs", ".cjs", ".jsx"},
    "biome": {".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx"},
}
MAX_CONFIG = 256 * 1024

# These rules need the module graph, dependencies, type inference, or stylesheets.
# Explicit rule settings may activate scanning even without a domain preset.
BIOME_PROJECT_RULES = frozenset("""
noArrayDelete noBaseToString noConvexWrongRuntimeImports noDeprecatedImports
noDuplicateExports noFloatingPromises noImportCycles noMeaninglessVoidOperator
noMisleadingReturnType noMisusedPromises noMisusedSpread noPrivateImports
noSelfImport noTanstackQueryVoidQueryFn noUndeclaredClasses noUndeclaredCustomProperties
noUndeclaredDependencies noUnnecessaryConditions noUnresolvedDefaultImport
noUnresolvedImports noUnsafeMemberAccess noUnsafePlusOperands noUnsafeReturn
noUnsafeUnaryMinus noUntrustedLicenses noUnusedClasses noUselessDefaultAssignment
noUselessReExportAll noUselessTypeAssertion noUselessTypeConversion
useArrayFind useArraySortCompare useAwaitThenable useConsistentEnumValueType
useDisposables useExhaustiveSwitchCases useImportExtensions useIncludes
useJsonImportAttributes useNullishCoalescing useRegexpExec
useStrictBooleanExpressions useStringStartsEndsWith useValidNamespaceImports
""".split())


def _object(value):
    if not isinstance(value, dict):
        raise ValueError("configuration section must be an object")
    return value


def _keys(value, allowed, label):
    if _object(value).keys() - allowed:
        raise ValueError(f"{label} contains unsupported settings")


def _biome_section(section):
    if {"extends", "plugins", "grit", "tailwind"} & _object(section).keys():
        raise ValueError("Biome extends, plugins, GritQL and Tailwind settings are unsupported")
    linter = _object(section.get("linter", {}))
    for settings in (section, linter, _object(section.get("files", {}))):
        if "includes" not in settings:
            continue
        patterns = settings["includes"]
        if not isinstance(patterns, list) or not all(
            isinstance(pattern, str) and not pattern.lstrip("!").startswith("/")
            and ".." not in pattern.lstrip("!").split("/") and "\0" not in pattern for pattern in patterns
        ):
            raise ValueError("Biome includes require relative file patterns")
    for domain, mode in _object(linter.get("domains", {})).items():
        if domain in {"project", "types", "tailwind", "turborepo", "biomePlugin"} and mode != "none":
            raise ValueError("Biome project-aware lint domains are unsupported")
    groups = _object(linter.get("rules", {}))
    for group, rules in groups.items():
        if group in {"preset", "recommended"}:
            if rules == "all":
                raise ValueError("Biome all-rule presets are unsupported")
            continue
        for rule, value in _object(rules).items():
            if rule == "preset" and value == "all":
                raise ValueError("Biome all-rule presets are unsupported")
            if rule in BIOME_PROJECT_RULES and value != "off" and not (
                isinstance(value, dict) and value.get("level") == "off"
            ):
                raise ValueError("Biome project-aware rules are unsupported")


def _biome(value):
    _biome_section(value)
    if value.get("root", True) is not True:
        raise ValueError("Biome nested projects require the parent configuration")
    vcs = _object(value.get("vcs", {}))
    if vcs.get("enabled", False) is not False or vcs.get("useIgnoreFile", False) is not False or "root" in vcs:
        raise ValueError("Biome VCS integration is unsupported")
    overrides = value.get("overrides", [])
    if not isinstance(overrides, list):
        raise ValueError("Biome overrides must be an array")
    for section in overrides:
        _biome_section(section)
    return value


def _legacy(value):
    _keys(value, {"root", "rules", "globals", "parserOptions", "noInlineConfig",
                  "reportUnusedDisableDirectives"}, "ESLint legacy configuration")
    if value.get("root", True) is not True:
        raise ValueError("ESLint legacy settings require the parent configuration")
    return value


def parse(tool: str, filename: str, source: bytes) -> dict | None:
    """Parse data-only configurations and capture JS syntax for Espree."""
    if len(source) > MAX_CONFIG:
        raise ValueError("JavaScript lint configuration exceeds its size limit")
    if filename not in FILES[tool]:
        raise ValueError("unsupported JavaScript lint configuration format")
    if filename.endswith((".ts", ".mts", ".cts", ".yaml", ".yml")):
        raise ValueError("unsupported ESLint configuration format")
    try:
        content = source.decode("utf-8-sig")
        if tool == "biome":
            value = (python_rules._jsonc(content) if filename.endswith(".jsonc")
                     else json.loads(content, object_pairs_hook=python_rules._json_object))
            return _biome(value)
        if filename.endswith((".js", ".mjs", ".cjs")):
            return {"syntax": content, "legacy": filename.startswith(".eslintrc")}
        value = (json.loads(content, object_pairs_hook=python_rules._json_object)
                 if filename == "package.json" else python_rules._jsonc(content))
        if filename == "package.json":
            if "eslintConfig" not in _object(value):
                return None
            value = value["eslintConfig"]
        return {"config": _legacy(value), "legacy": True}
    except (UnicodeError, RecursionError, json.JSONDecodeError) as exc:
        raise ValueError("JavaScript lint configuration is invalid") from exc


def _executable(root, path, tool):
    hint = f"{tool} executable is unavailable outside the checked project."
    try:
        candidate = Path(path)
        if not local_checks.installed_tool(candidate, root, lint_tool=tool):
            raise ValueError
        resolved = candidate.resolve(strict=True)
    except (OSError, ValueError, RuntimeError) as exc:
        raise local_checks.CheckError(hint) from exc
    return resolved


def needs_node(tool: str, executable: str) -> bool:
    """Distinguish the npm launcher from a native Biome executable."""
    if tool == "eslint":
        return True
    try:
        with Path(executable).open("rb") as stream:
            return stream.readline(64).rstrip() == b"#!/usr/bin/env node"
    except OSError as exc:
        raise local_checks.CheckError("Biome executable is unreadable.") from exc


def _eslint(root, command, node, stage, sources, options, deadline):
    if command.name != "eslint.js" or command.parent.parent.name != "eslint":
        raise local_checks.CheckError("ESLint requires an installed npm package.")
    helper = Path(__file__).with_name("eslint_static.cjs").resolve()
    request = stage / "eslint-input.json"
    payload = {"options": options, "paths": sorted(sources)}
    request.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
    status, stdout, stderr = linters._process(
        "eslint", [str(_executable(root, node, "node")), str(helper), str(command), str(request)],
        stage, deadline,
    )
    if status == 2 and stdout.strip() == "unsupported" and not stderr:
        raise local_checks.CheckError("ESLint configuration or rules are unsupported for isolated checking.")
    if status == 2 and stdout.strip() == "unavailable" and not stderr:
        raise local_checks.CheckError("ESLint and its Espree parser are unavailable.")
    if status or stderr:
        raise local_checks.CheckError("ESLint could not complete its isolated check.")
    return _eslint_findings(stdout, sources)


def _eslint_findings(stdout, sources):
    result = []
    try:
        records = json.loads(stdout)
        if not isinstance(records, list):
            raise ValueError
        for record in records:
            path = record["path"]
            if path not in sources:
                raise ValueError
            for item in record["messages"]:
                if item["severity"] == 2:
                    result.append(linters._finding(
                        "eslint", path, item["line"], item["column"],
                        item["ruleId"] or ("parse" if item.get("fatal") else "directive"),
                        item["message"],
                    ))
    except (KeyError, TypeError, ValueError) as exc:
        raise local_checks.CheckError("ESLint returned incomplete diagnostics.") from exc
    return result


def _biome_findings(status, stdout, sources, source_dir):
    if status not in {0, 1} or not stdout:
        raise local_checks.CheckError("Biome could not apply the configuration or rules to this snapshot.")
    findings = []
    try:
        result = json.loads(stdout)
        if result["command"] != "lint" or result["summary"]["diagnosticsNotPrinted"]:
            raise ValueError
        for item in result["diagnostics"]:
            category = item["category"]
            severity = item["severity"]
            if category == "lint" and severity == "warning":
                # Biome reports skipped oversized files using a generic lint warning.
                raise ValueError
            if severity not in {"error", "fatal"}:
                continue
            if not (category == "parse" or category.startswith(("lint/", "suppressions/"))):
                raise ValueError
            location = item["location"]
            path = location["path"].removeprefix(str(source_dir) + "/").removeprefix("./")
            if path not in sources:
                raise ValueError
            start = location["start"]
            findings.append(linters._finding(
                "biome", path, start["line"], start["column"], category, item["message"],
            ))
        if result["summary"]["errors"] != len(findings) or bool(status) != bool(findings):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise local_checks.CheckError("Biome returned incomplete diagnostics for this snapshot.") from exc
    return findings


def _biome_lint(root, command, node, stage, sources, options, deadline):
    options = _biome(options)
    source_dir = stage / "source"
    config = source_dir / "biome.json"
    config.write_text(json.dumps(options, allow_nan=False), encoding="utf-8")
    if command.name != "biome":
        raise local_checks.CheckError("Biome requires an installed biome executable.")
    invocation = [str(command)]
    if needs_node("biome", str(command)):
        invocation.insert(0, str(_executable(root, node, "node")))
    args = [
        "lint", "--config-path=biome.json", "--reporter=json", "--colors=off",
        "--diagnostic-level=warn", "--max-diagnostics=none", "--no-errors-on-unmatched",
        "--", *sorted(sources),
    ]
    status, stdout, _ = linters._process("biome", invocation + args, source_dir, deadline)
    return _biome_findings(status, stdout, sources, source_dir)


def check(
    root: Path, tool: str, executable: str, node: str, options: dict,
    sources: dict[str, bytes], *, deadline: float,
) -> list[str]:
    """Lint only captured files staged in a private directory outside the project."""
    import tempfile
    sources = {path: raw for path, raw in sources.items() if Path(path).suffix in SUFFIXES[tool]}
    if not sources:
        return []
    if len(sources) > linters.MAX_FILES or sum(map(len, sources.values())) > linters.MAX_INPUT:
        raise local_checks.CheckError("JavaScript lint input exceeds its size limit.")
    root = root.resolve()
    command = _executable(root, executable, tool)
    try:
        with tempfile.TemporaryDirectory(prefix="awc-js-", dir=linters.temporary_parent(root)) as temporary:
            stage = Path(temporary)
            linters._stage_files(stage / "source", sources, deadline)
            if tool == "eslint":
                lint = _eslint
            else:
                lint = _biome_lint
            findings = lint(root, command, node, stage, sources, options, deadline)
    except linters.LintError as exc:
        raise local_checks.CheckError(str(exc)) from exc
    except (OSError, ValueError, RecursionError) as exc:
        raise local_checks.CheckError(f"{tool} could not check this snapshot.") from exc
    return sorted(set(findings))[:linters.DIAGNOSTIC_LIMIT]
