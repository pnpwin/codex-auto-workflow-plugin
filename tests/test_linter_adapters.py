import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_commit_lint import checks

linters = checks.local.linters


class LinterAdaptersTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.root = self.directory / "work"
        self.root.mkdir()

    def executable(self, name, body="exit 0"):
        binary = self.directory / name
        binary.write_text(f"#!/bin/sh\n{body}\n")
        binary.chmod(0o700)
        return str(binary)

    def run_lint(self, settings, files, **kwargs):
        return linters.run(
            self.root, {"linters": settings}, files, deadline=time.monotonic() + 15, **kwargs,
        )

    def test_validates_closed_schema_without_touching_filesystem(self):
        config = {"linters": {
            "flake8": {"executable": "/missing/flake8", "max_line_length": 100},
            "mypy": {"executable": "/missing/mypy", "strict": True},
            "pyright": {"executable": "/missing/pyright", "node": "/missing/node", "early": True},
            "node": {"executable": "/missing/node", "early": False},
        }}
        linters.validate(config)
        self.assertTrue(linters.applies(config, "src/main.py", early=True))
        self.assertTrue(linters.applies(config, "src/main.cjs"))
        self.assertFalse(linters.applies(config, "src/main.mjs", early=True))
        self.assertFalse(linters.applies(config, "src/main.css"))
        self.assertEqual(linters.identity(self.root, {}), "")
        for invalid in (
            {"other": {}}, None, {"node": {"executable": "node"}},
            {"node": {"executable": "/missing/node", "args": []}},
            {"flake8": {"executable": "/missing/flake8", "early": 1}},
            {"flake8": {"executable": "/missing/flake8", "max_line_length": True}},
            {"mypy": {"executable": "/missing/mypy", "strict": "yes"}},
            {"pyright": {"executable": "/missing/pyright"}},
            {"pyright": {"executable": "/missing/pyright", "node": "/missing/node", "mode": []}},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(linters.LintError):
                linters.validate({"linters": invalid})

    def test_blocking_mypy_accepts_legacy_and_json_syntax_reports_only_for_checked_paths(self):
        paths = {"/snapshot/a.py": "a.py"}
        expected = ["a.py:1:9: [mypy] syntax Missing colon"]
        record = '{"file":"/snapshot/a.py","line":1,"column":8,"severity":"error","code":"syntax","message":"Missing colon"}'
        for text in ("/snapshot/a.py:1:9: error: Missing colon  [syntax]", record):
            self.assertEqual(linters._read_findings("mypy", 2, text, "", paths), expected)
            with self.assertRaises(linters.LintError):
                linters._read_findings("mypy", 2, text, "", {})

    def test_identity_binds_executable_and_rejects_worktree_and_arbitrary_commands(self):
        binary = self.executable("flake8")
        config = {"linters": {"flake8": {"executable": binary}}}
        before = linters.identity(self.root, config)
        self.assertEqual(linters.identity(self.root, config), before)
        self.executable("flake8", "true; exit 0")
        self.assertNotEqual(linters.identity(self.root, config), before)
        config["linters"]["flake8"]["max_line_length"] = 120
        self.assertNotEqual(linters.identity(self.root, config), before)

        alias = self.root / "flake8"
        alias.symlink_to(binary)
        config["linters"]["flake8"]["executable"] = str(alias)
        with self.assertRaisesRegex(linters.LintError, "outside"):
            linters.identity(self.root, config)
        alias.unlink()
        alias.write_text("#!/bin/sh\n")
        Path(binary).unlink()
        Path(binary).symlink_to(alias)
        config["linters"]["flake8"]["executable"] = binary
        with self.assertRaisesRegex(linters.LintError, "outside"):
            linters.identity(self.root, config)
        config["linters"]["flake8"]["executable"] = "/bin/sh"
        with self.assertRaisesRegex(linters.LintError, "installed flake8"):
            linters.identity(self.root, config)

    def test_stages_prepared_bytes_and_batches_flake8(self):
        binary = self.executable("flake8", """
            for path; do
                case "$path" in
                    /*.py) ;;
                    *) continue ;;
                esac
                [ "$(cat "$path")" = prepared ] || exit 3
                printf '%s:2:5: F401 unused\\n' "$path"
            done
            [ -z "$PYTHONPATH" ] || exit 4
            exit 1
        """)
        (self.root / "a.py").write_text("live\n")
        settings = {"flake8": {"executable": binary}}
        files = {"a.py": b"prepared\n", "folder/b.py": b"prepared\n"}
        with patch.dict(os.environ, {"PYTHONPATH": str(self.root)}):
            self.assertEqual(self.run_lint(settings, files), [
                "a.py:2:5: [flake8] F401 unused",
                "folder/b.py:2:5: [flake8] F401 unused",
            ])
        self.assertEqual((self.root / "a.py").read_text(), "live\n")
        self.assertFalse((self.root / "folder").exists())

    def test_rejects_escaping_paths_and_limits_input_output_and_time(self):
        binary = self.executable("flake8")
        settings = {"flake8": {"executable": binary}}
        with self.assertRaisesRegex(linters.LintError, "unsafe relative"):
            self.run_lint(settings, {"../escape.py": b"pass"})
        with patch.object(linters, "MAX_INPUT", 2):
            with self.assertRaisesRegex(linters.LintError, "size limit"):
                self.run_lint(settings, {"a.py": b"pass"})
        self.executable("flake8", "printf '%0200d' 1")
        with patch.object(linters, "MAX_OUTPUT", 100):
            with self.assertRaisesRegex(linters.LintError, "output limit"):
                self.run_lint(settings, {"a.py": b"pass"})
        self.executable("flake8", "exec sleep 30")
        start = time.monotonic()
        with self.assertRaisesRegex(linters.LintError, "time limit"):
            linters.run(
                self.root, {"linters": settings}, {"a.py": b"pass"}, deadline=start + 0.1,
            )
        self.assertLess(time.monotonic() - start, 3)

    def test_malformed_tool_output_is_an_environment_error(self):
        binary = self.executable("flake8", "printf 'failed\\n'; exit 1")
        with self.assertRaisesRegex(linters.LintError, "unexpected diagnostics"):
            self.run_lint({"flake8": {"executable": binary}}, {"a.py": b"pass"})


@unittest.skipUnless(os.environ.get("AWC_LINTER_TOOLS"), "set AWC_LINTER_TOOLS for real executables")
class InstalledLintersTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        tools = Path(os.environ["AWC_LINTER_TOOLS"]).resolve()
        node = os.environ.get("AWC_LINTER_NODE", "/opt/homebrew/bin/node")
        self.settings = {
            "flake8": {"executable": str(tools / "py/bin/flake8"), "max_line_length": 30},
            "mypy": {"executable": str(tools / "py/bin/mypy"), "strict": True},
            "pyright": {"executable": str(tools / "js/node_modules/.bin/pyright"), "node": node, "mode": "strict"},
            "node": {"executable": node},
        }

    def run_lint(self, names, files, **kwargs):
        return linters.run(
            self.root, {"linters": {name: self.settings[name] for name in names}}, files,
            deadline=time.monotonic() + 20, **kwargs,
        )

    def test_flake8_checks_changed_bytes_and_ignores_project_config(self):
        (self.root / ".flake8").write_text("[flake8]\nignore = F401,E501\n")
        findings = self.run_lint(["flake8"], {
            "a file.py": b"import os\n# many words " + b"a " * 25 + b"end\n",
        })
        self.assertTrue(any("a file.py:1:1: [flake8] F401" in item for item in findings), findings)
        self.assertTrue(any("a file.py:2:31: [flake8] E501" in item for item in findings), findings)

    def test_type_checkers_report_assignments_without_missing_import_findings(self):
        (self.root / "mypy.ini").write_text("[mypy]\nplugins = unavailable_lint_plugin\n")
        (self.root / "pyrightconfig.json").write_text('{"typeCheckingMode": "off"}')
        (self.root / "unsubmitted_source.py").write_text("value = 1\n")
        files = {"pkg/example.py": b'from unsubmitted_source import value\nx: object = value\ny: int = "wrong"\n'}
        self.assertEqual(self.run_lint(["mypy", "pyright"], files, early=True), [])
        findings = self.run_lint(["mypy", "pyright"], files)
        self.assertEqual(len(findings), 2, findings)
        self.assertTrue(any("pkg/example.py:3:" in item and "[mypy] assignment" in item for item in findings), findings)
        self.assertTrue(any("pkg/example.py:3:" in item and "[pyright] reportAssignmentType" in item
                            for item in findings), findings)

    def test_node_project_module_type_is_explicit(self):
        js = {"nested/module.js": b"export const number = 1;\n"}
        self.settings["node"]["module_type"] = "module"
        self.assertEqual(self.run_lint(["node"], js), [])
        self.settings["node"]["module_type"] = "commonjs"
        self.assertIn("SyntaxError", str(self.run_lint(["node"], js)))
        self.settings["node"]["module_type"] = "unsupported"
        with self.assertRaises(linters.LintError):
            self.run_lint(["node"], js)

    def test_node_checks_three_extensions_without_running_source(self):
        marker = self.root / "sentinel"
        side_effect = f'require("node:fs").writeFileSync("{marker}", "ran")\n'
        (self.root / "preload.cjs").write_text(side_effect)
        with patch.dict(os.environ, {"NODE_OPTIONS": f"--require={self.root / 'preload.cjs'}"}):
            findings = self.run_lint(["node"], {
                "a.js": b"const a = ;\n",
                "b.mjs": b"const b = ;\n",
                "c.cjs": b"const c = ;\n",
                "unexecuted.cjs": side_effect.encode(),
            }, early=True)
        self.assertFalse(marker.exists())
        self.assertEqual(len(findings), 3, findings)
        for name in ("a.js", "b.mjs", "c.cjs"):
            self.assertTrue(any(item.startswith(f"{name}:1:1: [node] SyntaxError ") for item in findings), findings)

    def test_mypy_handles_blocking_syntax_and_paired_stubs(self):
        findings = self.run_lint(["mypy"], {"bad.py": b"if True\n    pass\n"})
        self.assertEqual(len(findings), 1, findings)
        self.assertTrue(findings[0].startswith("bad.py:1:"), findings)
        self.assertIn("[mypy] syntax", findings[0])

        findings = self.run_lint(["mypy"], {
            "pkg/example.py": b'value: int = "wrong"\n',
            "pkg/example.pyi": b'value: int = "wrong in stub"\n',
        })
        self.assertEqual(len(findings), 2, findings)
        self.assertTrue(any(item.startswith("pkg/example.py:1:") for item in findings), findings)
        self.assertTrue(any(item.startswith("pkg/example.pyi:1:") for item in findings), findings)
