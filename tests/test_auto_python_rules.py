import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_commit_lint import checks


linters = checks.local.linters
rules = linters.python_rules


class PythonRulesTests(unittest.TestCase):
    def test_selects_tool_table_or_dedicated_config(self):
        project = b'[tool.black]\nline-length = 80\n[tool.ruff.lint]\nselect = ["F"]\n'
        self.assertEqual(rules.parse("ruff", "pyproject.toml", project), {"lint": {"select": ["F"]}})
        self.assertEqual(rules.parse("ruff", ".ruff.toml", b"[lint]\n"), {"lint": {}})
        self.assertIsNone(rules.parse("mypy", "pyproject.toml", project))
        self.assertIsNone(rules.parse("flake8", "setup.cfg", b"[coverage:run]\nbranch = true\n"))
        with self.assertRaisesRegex(ValueError, "must be an object"):
            rules.parse("ruff", "pyproject.toml", b'[tool]\nruff = "not a table"\n')

    def test_flake8_options_and_target_filters(self):
        options = rules.parse("flake8", "tox.ini", b"""[flake8]
max-line-length = 100
select = F, E
extend_ignore = E203
per-file-ignores =
    src/compat.py: F401, E402
    test_*.py: F401
exclude = generated, src/old
extend-exclude = *_pb2.py
filename = *.py
""")
        self.assertEqual(options["max_line_length"], 100)
        self.assertEqual(options["select"], ["F", "E"])
        self.assertEqual(options["extend_ignore"], ["E203"])
        self.assertEqual(options["per_file_ignores"], {
            "src/compat.py": ["F401", "E402"], "test_*.py": ["F401"],
        })
        for path in ["generated/file.py", "src/old/file.py", "src/foo_pb2.py", "file.pyi"]:
            with self.subTest(path=path):
                self.assertFalse(rules.applies("flake8", options, path))
        self.assertTrue(rules.applies("flake8", options, "src/compat.py"))

    def test_mypy_ini_and_toml_options_agree(self):
        ini = b"""[mypy]
strict = true
python_version = 3.11
warn_return_any = false
enable_error_code = redundant-expr
exclude = ^generated/|^ignored[.]py$
"""
        with self.assertRaisesRegex(ValueError, "exclude"):
            rules.parse("mypy", ".mypy.ini", ini)
        ini = ini.replace(b"[.]", br"\.")
        expected = rules.parse("mypy", ".mypy.ini", ini)
        self.assertEqual(expected, rules.parse("mypy", "pyproject.toml", br"""
[tool.mypy]
strict = true
python_version = "3.11"
warn_return_any = false
enable_error_code = ["redundant-expr"]
exclude = '^generated/|^ignored\.py$'
"""))
        self.assertEqual(expected["mypy_flags"], {"warn_return_any": False})
        self.assertFalse(rules.applies("mypy", expected, "generated/deep/code.py"))
        self.assertFalse(rules.applies("mypy", expected, "ignored.py"))
        self.assertTrue(rules.applies("mypy", expected, "src/ignored.py"))
        verbose = rules.parse("mypy", "mypy.ini", br"""[mypy]
exclude = (?x)(
    ^generated/
    | ^ignored\.py$
    )
""")
        self.assertFalse(rules.applies("mypy", verbose, "generated/code.py"))

    def test_explicit_mypy_flags_matching_the_adapter_are_accepted(self):
        project = br"""[tool.mypy]
strict = true
ignore_missing_imports = true
explicit_package_bases = true
show_error_codes = true
implicit_reexport = true
allow_redefinition = true
exclude = ['^tests/', 'generated/module\.py']
"""
        config = rules.parse("mypy", "pyproject.toml", project)
        self.assertTrue(config["strict"])
        self.assertTrue(config["mypy_flags"]["implicit_reexport"])
        self.assertFalse(rules.applies("mypy", config, "tests/sample.py"))
        with self.assertRaisesRegex(ValueError, "explicit_package_bases"):
            rules.parse("mypy", "mypy.ini", b"[mypy]\nexplicit_package_bases = false\n")

    def test_pyright_jsonc_and_repository_relative_globs(self):
        options = rules.parse("pyright", "pyrightconfig.json", b"""{
            // Only project source files.
            "include": ["src", "tests/**/test_?.py"],
            "exclude": ["**/generated"],
            "ignore": ["src/local.py"],
            "typeCheckingMode": "strict",
            "pythonVersion": "3.12",
            "reportUnusedImport": "warning",
        }""")
        self.assertEqual(options["mode"], "strict")
        self.assertEqual(options["python_version"], "3.12")
        self.assertEqual(options["diagnostics"], {"reportUnusedImport": "warning"})
        for path in ["src/generated/file.py", "src/local.py", "other/file.py", "tests/test_12.py"]:
            with self.subTest(path=path):
                self.assertFalse(rules.applies("pyright", options, path))
        for path in ["src/file.py", "tests/test_1.py", "tests/nested/test_1.py"]:
            with self.subTest(path=path):
                self.assertTrue(rules.applies("pyright", options, path))
        defaults = rules.parse("pyright", "pyproject.toml", b"[tool.pyright]\ninclude = []\nexclude = []\n")
        self.assertEqual(defaults["mode"], "standard")
        self.assertFalse(rules.applies("pyright", defaults, "src/.generated/file.py"))
        self.assertTrue(rules.applies("pyright", defaults, "src/main.py"))

    def test_rejects_settings_that_cannot_be_applied_in_isolation(self):
        for tool, filename, content, setting in [
            ("flake8", "setup.cfg", b"[flake8:local-plugins]\nextension = E1 = module:run\n", "plugins"),
            ("flake8", ".flake8", b"[flake8]\noutput-file = /some/file\n", "output_file"),
            ("flake8", ".flake8", b"[flake8]\nselect = --help\n", "select"),
            ("flake8", ".flake8", b"[flake8]\nper-file-ignores = : F401\n", "per_file_ignores"),
            ("mypy", "mypy.ini", b"[mypy]\nplugins = ./plugin.py\n", "plugins"),
            ("mypy", "mypy.ini", b"[mypy-module]\nstrict = true\n", "per-module"),
            ("mypy", "pyproject.toml", b"[[tool.mypy.overrides]]\nmodule = 'pkg'\n", "overrides"),
            ("mypy", "pyproject.toml", b"[tool.mypy]\nexclude = '(a+)+b'\n", "exclude"),
            ("pyright", "pyrightconfig.json", b'{"extends":"./other.json"}', "extends"),
            ("pyright", "pyrightconfig.json", b'{"reportMissingImports":"error"}', "reportMissingImports"),
            ("pyright", "pyrightconfig.json", b'{"reportUnusedImport":"information"}', "reportUnusedImport"),
            ("pyright", "pyrightconfig.json", b'{"include":["../../others"]}', "include"),
        ]:
            with self.subTest(tool=tool, setting=setting), self.assertRaisesRegex(ValueError, setting) as error:
                rules.parse(tool, filename, content)
            self.assertNotIn("/some/file", str(error.exception))

    def test_adapter_filters_before_staging_and_keeps_manual_settings(self):
        with tempfile.TemporaryDirectory() as working:
            root = Path(working)
            options = rules.parse("flake8", ".flake8", b"[flake8]\nexclude = generated\nselect = F\n")
            options["executable"] = "/missing/flake8"
            project = {"linters": {"flake8": options}}
            self.assertFalse(linters.applies(project, "generated/example.py", early=True))
            with patch.object(linters, "_process") as process:
                self.assertEqual(linters.run(
                    root, project, {"generated/example.py": b"import os\n"}, deadline=time.monotonic() + 2,
                ), [])
                process.assert_not_called()
            options.pop("exclude")
            self.assertTrue(linters.applies(project, "generated/example.py", early=True))

    def test_temporary_storage_is_outside_the_project(self):
        with tempfile.TemporaryDirectory() as working:
            root = Path(working).resolve()
            parent = linters.temporary_parent(root)
            self.assertTrue(parent.is_dir())
            self.assertFalse(parent.is_relative_to(root))
        with self.assertRaisesRegex(linters.LintError, "outside"):
            linters.temporary_parent(Path("/"))


@unittest.skipUnless(os.environ.get("AWC_LINTER_TOOLS"), "set AWC_LINTER_TOOLS for real executables")
class InstalledPythonRulesTests(unittest.TestCase):
    def test_applies_project_rules_to_captured_bytes(self):
        tools = Path(os.environ["AWC_LINTER_TOOLS"]).resolve()
        with tempfile.TemporaryDirectory() as working:
            root = Path(working)
            (root / ".flake8").write_text("[flake8]\nignore = F401\n")
            (root / "mypy.ini").write_text("[mypy]\nplugins = missing_plugin\n")
            (root / "pyrightconfig.json").write_text('{"typeCheckingMode":"off"}')
            options = {
                "flake8": rules.parse("flake8", ".flake8", b"""[flake8]
select = F,E
per-file-ignores = src/exempt.py: F401
max-line-length = 28
"""),
                "mypy": rules.parse("mypy", "mypy.ini", b"""[mypy]
strict = true
disallow_untyped_defs = false
"""),
                "pyright": rules.parse("pyright", "pyrightconfig.json", b"""{
                    "typeCheckingMode": "off",
                    "reportUnusedImport": "warning"
                }"""),
            }
            options["flake8"]["executable"] = str(tools / "py/bin/flake8")
            options["mypy"]["executable"] = str(tools / "py/bin/mypy")
            options["pyright"].update(
                executable=str(tools / "js/node_modules/.bin/pyright"),
                node=os.environ.get("AWC_LINTER_NODE", "/opt/homebrew/bin/node"),
            )
            samples = {
                "src/main.py": b"import os\n\nx: int = 'bad'\n\n\ndef no_annotation():\n    return 0\n",
                "src/exempt.py": b"import sys\n\nname = 'a string beyond the limit'\n",
            }
            findings = linters.run(root, {"linters": options}, samples, deadline=time.monotonic() + 15)
            self.assertTrue(any("src/main.py:" in item and "[flake8] F401" in item for item in findings), findings)
            self.assertFalse(any("src/exempt.py:" in item and "[flake8] F401" in item for item in findings), findings)
            self.assertTrue(any("src/exempt.py:" in item and "[flake8] E501" in item for item in findings), findings)
            self.assertTrue(any("src/main.py:" in item and "[mypy] assignment" in item for item in findings), findings)
            self.assertFalse(any("[mypy] no-untyped-def" in item for item in findings), findings)
            self.assertTrue(any("src/main.py:" in item and "[pyright] reportUnusedImport" in item for item in findings),
                            findings)
