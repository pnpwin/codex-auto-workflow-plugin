import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_commit_lint import checks

import formatters


class FormatterTests(unittest.TestCase):
    def test_only_explicit_settings_declare_check(self):
        self.assertIsNone(formatters.parse("black", "pyproject.toml", b"[tool.ruff]\n"))
        self.assertIsNone(formatters.parse("isort", ".isort.cfg", b"[other]\n"))
        self.assertEqual(formatters.parse("black", "pyproject.toml", b"[tool.black]\n"), {})
        self.assertEqual(formatters.parse("isort", ".isort.cfg", b"[settings]\n"), {})
        self.assertEqual(formatters.parse("isort", ".isort.cfg", b"""
[settings]
profile = black
known_first_party = sample, other
force_single_line = yes
"""), {"profile": "black", "known_first_party": ["sample", "other"], "force_single_line": True})

    def test_rejects_plugin_loading_external_paths_and_unknown_options(self):
        for rule in (
            'profile = "external-plugin"', 'sort_order = "external-plugin"',
            'formatter = "external-plugin"', 'skip_gitignore = true',
            'known_first_party = ["/etc/"]', 'src_paths = ["src/../../etc"]',
            'line_length = -1', 'incorrect_key = true',
        ):
            with self.subTest(rule=rule), self.assertRaises(ValueError):
                formatters.parse("isort", "pyproject.toml", f"[tool.isort]\n{rule}\n".encode())
        with self.assertRaises(ValueError):
            formatters.parse("black", "pyproject.toml", b"[tool.black]\nconfig = 'elsewhere'\n")

    def test_incomplete_process_output(self):
        results = (
            ("black", (123, "", "error: cannot format x.py")),
            ("isort", (1, "", "ERROR: outside.py Imports are incorrectly sorted and/or formatted.")),
            ("isort", (0, "", "WARNING: unable to inspect supplied file")),
        )
        for tool, result in results:
            with self.subTest(tool=tool), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "project"
                binary = Path(tmp) / tool
                binary.touch(mode=0o700)
                with patch.object(formatters.linters, "_process", return_value=result):
                    with self.assertRaises(checks.local.CheckError):
                        formatters.check(root, tool, str(binary), {}, {"a.py": b"x = 1\n"},
                                         deadline=time.monotonic() + 5)


@unittest.skipUnless(os.environ.get("AWC_FORMAT_TOOLS"), "installed Black and isort required")
class InstalledFormatterTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.tools = Path(os.environ["AWC_FORMAT_TOOLS"]) / "bin"

    def run_formatter(self, tool, options, snapshot):
        return formatters.check(self.root, tool, str(self.tools / tool), options, snapshot,
                                deadline=time.monotonic() + 8)

    def test_uses_index_or_disk_bytes_as_supplied(self):
        self.git("init", "--quiet")
        for tool, clean, dirty in (
            ("black", b"x = 1\n", b"x=1\n"),
            ("isort", b"import os\nimport sys\n", b"import sys\nimport os\n"),
        ):
            with self.subTest(tool=tool):
                file = self.root / "example.py"
                for staged, working in ((dirty, clean), (clean, dirty)):
                    file.write_bytes(staged)
                    self.git("add", "--", file.name)
                    file.write_bytes(working)
                    self.assertEqual(bool(self.run_formatter(tool, {}, {file.name: self.git("show", ":example.py")})),
                                     staged == dirty)
                    snapshot = checks.local.read_sources(self.root, [file.name])
                    self.assertEqual(bool(self.run_formatter(tool, {}, snapshot)), working == dirty)
                    self.assertEqual(file.read_bytes(), working)

    def git(self, *args):
        return subprocess.check_output(checks.local.git_command(self.root, *args),
                                       env=checks.local.git_environment())

    def test_black_applies_style_and_path_filters(self):
        options = formatters.parse("black", "pyproject.toml", b"""
[tool.black]
skip-string-normalization = true
extend-exclude = '^/generated/'
force-exclude = 'ignored[.]py$'
""")
        snapshot = {"keep.py": b"x = 'ok'\n", "generated/bad.py": b"x=1\n",
                    "ignored.py": b"x=1\n", "bad name.py": b"x=1\n"}
        self.assertEqual(self.run_formatter("black", options, snapshot),
                         ["bad name.py:1:1: [black] would reformat"])

    def test_isort_applies_style_and_exact_relative_skip(self):
        options = formatters.parse("isort", ".isort.cfg", b"""
[settings]
profile = black
force_single_line = true
extend_skip = generated/bad.py
""")
        snapshot = {"good.py": b"from os import path\nfrom os import sep\n",
                    "generated/bad.py": b"import sys\nimport os\n",
                    "bad name.py": b"from os import path, sep\n"}
        self.assertEqual(self.run_formatter("isort", options, snapshot),
                         ["bad name.py:1:1: [isort] imports would be reordered or reformatted"])
