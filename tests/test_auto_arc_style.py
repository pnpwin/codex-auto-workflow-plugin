"""Verify staged-byte handling and trust boundaries for the Arc formatter."""

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from test_commit_lint import checks

import arc_style

CheckError = checks.local.CheckError


class ArcStyleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "work"
        self.root.mkdir()
        self.binary = self.base / "ya"

    def formatter(self, body):
        self.binary.write_text(
            f"#!{sys.executable}\n"
            "import os, sys, time\n"
            "from pathlib import Path\n"
            "assert sys.argv[1:4] == ['--no-report','--no-logs','--no-respawn']\n"
            "command, mode, option = sys.argv[4:]\n"
            "assert (command, mode) == ('style', '--check')\n"
            "assert option.startswith('--stdin-filename=')\n"
            "filename = Path(option.split('=', 1)[1])\n"
            "assert filename.is_absolute()\n"
            "source = sys.stdin.buffer.read()\n"
            + body
        )
        self.binary.chmod(0o700)

    def check(self, sources, *, timeout=10, configs=None):
        configs = configs or {}
        rules = checks.discovery.Rules(sources, lambda names: {k: configs[k] for k in names if k in configs},
                                        arc=True)
        # These Python stubs must work in an existing sandbox, which cannot
        # attach a second macOS profile. Real ya is exercised in a disposable mount.
        with patch.object(arc_style, "_launch_prefix", return_value=[]):
            return arc_style.check(self.root, str(self.binary), sources, rules=rules,
                                   deadline=time.monotonic() + timeout, cache=self.base / "tools")

    def test_native_ya_prefix_restricts_ip_in_both_directions(self):
        with patch.object(sys, "platform", "darwin"):
            prefix = arc_style._launch_prefix("/test/tool cache")
        self.assertEqual(prefix[:4], ["/usr/bin/sandbox-exec", "-D", "TOOL_CACHE=/test/tool cache", "-p"])
        self.assertIn('(deny file-write* (subpath (param "TOOL_CACHE")))', prefix[4])
        for rule in ('(deny network-outbound (remote ip "*:*"))', '(deny network-inbound (local ip "*:*"))'):
            self.assertIn(rule, prefix[4])

    def test_selects_default_formats_and_relevant_policy_paths(self):
        for path in ("a.py", "pkg/b.go", "c.C", "d.c", "e.cc", "f.cpp", "g.cxx",
                     "inc/a.h", "inc/b.hh", "inc/c.hpp", "inc/d.hxx"):
            self.assertTrue(arc_style.applies(path), path)
        for path in ("doc.md", "rules.yaml", "a.pyi", "ya.make", "a.tcc", "plain"):
            self.assertFalse(arc_style.applies(path), path)
        sources = {"cloud/team/a.py": b"pass", "cloud/elsewhere/doc.md": b""}
        names = arc_style.config_paths(sources)
        self.assertTrue({"ya.conf", "build/conf/autoincludes.json", "cloud/team/ruff.toml",
                         "cloud/pyproject.toml", "build/config/tests/ruff/ruff.toml"} <= names)
        self.assertTrue(names.isdisjoint({"cloud/elsewhere/ruff.toml", "ya", "cloud/team/a.py"}))
        self.assertIn("cloud/.clang-format", arc_style.config_paths(["cloud/foo/test.cc"]))
        self.assertIn("ya.conf", arc_style.config_paths(["cloud/test.go"]))
        self.assertFalse(arc_style.config_paths(["readme.md"]))

    def test_isolates_format_rules_and_never_uses_live_settings_or_source(self):
        (self.root / "ruff.toml").write_text("line-length=100\n")
        (self.root / "a.py").write_text("other\n")
        self.formatter(
            "assert Path.cwd() == Path.home() / 'source'\n"
            "assert not filename.exists()\n"
            "assert Path('ruff.toml').read_text() == 'extend=\"shared.toml\"'\n"
            "assert Path('shared.toml').read_text() == 'line-length=79'\n"
            "assert 'private' not in Path('ya.conf').read_text()\n"
            "assert not Path('ya').exists()\n"
            "sys.stdout.buffer.write(source)\n"
        )
        self.assertEqual(self.check({"a.py": b"pass\n"}, configs={
            "ruff.toml": b'extend="shared.toml"', "shared.toml": b"line-length=79",
            "ya.conf": b'private = "setting"\n', "ya": b"unused",
        }), [])
        self.assertEqual((self.root / "ruff.toml").read_text(), "line-length=100\n")

    def test_invalid_style_includes_and_defaults_stop_before_launch(self):
        for key, raw in (("build/conf/autoincludes.json", b'["../other"]'),
                         ("build/config/tests/py_style/default_configs.json", b'{"ruff": "/other"}'),
                         ("ya.conf", b'[style]\nunknown = 2')):
            with self.subTest(key=key), self.assertRaisesRegex(CheckError, "configuration"):
                self.formatter("sys.stdout.buffer.write(source)\n")
                self.check({"x.py": b"pass\n"}, configs={key: raw})

    def test_arc_config_listing_is_scoped_and_never_expands_an_empty_set(self):
        module = checks.commit_lint
        read = module._arc_rules
        with patch.object(module, "_arc", side_effect=[b"lib/ruff.toml\n", b"captured"]) as invoke:
            self.assertEqual(read(self.root, 123, set()), {})
            invoke.assert_not_called()
            self.assertEqual(read(self.root, 123, {"lib/ruff.toml", "pyproject.toml"}),
                             {"lib/ruff.toml": b"captured"})
            self.assertEqual(invoke.call_args_list[0].args[2:],
                             ("ls-files", "--cached", "--", "lib/ruff.toml", "pyproject.toml"))
            self.assertEqual(invoke.call_args.args[2:], ("show", ":lib/ruff.toml"))
        with patch.object(module, "_arc", return_value=b"other.toml\n"), self.assertRaises(CheckError):
            read(self.root, 123, {"ruff.toml"})

    def test_compares_stdin_output_with_staged_bytes_and_uses_the_source_directory(self):
        source_dir = self.root / "source"
        source_dir.mkdir()
        source_file = source_dir / "-module with spaces.py"
        source_file.write_bytes(b"live = 99\n")
        staged = b"# keep\r\nvalue=  2\r\n"
        formatted = b"# keep\r\nvalue = 2\n"
        self.formatter(
            "assert Path.cwd() == filename.parent\n"
            "assert filename.name == '-module with spaces.py'\n"
            "assert 'YA_SOURCE_ROOT' not in os.environ and 'PYTHONPATH' not in os.environ\n"
            "assert os.environ['YA_NO_RESPAWN'] == '1'\n"
            f"assert source == {staged!r}\n"
            f"sys.stdout.buffer.write({formatted!r})\n"
        )
        with patch.dict(os.environ, {"YA_SOURCE_ROOT": "/elsewhere", "PYTHONPATH": "/elsewhere"}):
            self.assertEqual(self.check({
                "source/-module with spaces.py": staged,
                "other.yaml": b"ignore",
            }), ["source/-module with spaces.py:2:1: [ya style] "
                 "Formatting differs. Apply the project formatter to the affected lines."])
        self.assertEqual(source_file.read_bytes(), b"live = 99\n")

    def test_handles_missing_live_directories_without_creating_them(self):
        self.formatter(
            "assert Path.cwd() == filename.parent and not filename.exists()\n"
            "sys.stdout.buffer.write(source)\n"
        )
        self.assertEqual(self.check({"dir/sub/new.go": b"package new\n", "zero.py": b""}), [])
        self.assertFalse((self.root / "dir").exists())

    def test_rejects_escaping_and_nested_worktree_paths(self):
        self.formatter("sys.stdout.buffer.write(source)\n")
        (self.root / "link").symlink_to(self.base, target_is_directory=True)
        nested = self.root / "nested"
        nested.mkdir()
        (nested / ".arcadia.root").touch()
        for path in ("../escape.py", "/absolute.py", "link/source.py", "nested/source.py"):
            with self.subTest(path=path), self.assertRaises(CheckError):
                self.check({path: b"pass\n"})

    def test_returns_known_formatter_parse_errors_with_source_positions(self):
        self.formatter(
            "if source == b'ruff':\n"
            "    print(f'E | error while running ruff format --stdin-filename {filename} on file "
            '\"{filename}\": error: Failed to parse {filename.name}:2:1: unexpected EOF\', file=sys.stderr)\n'
            "elif source == b'black':\n"
            "    print(f'E | error while running black on file "
            '\"{filename}\": error: cannot format -: Cannot parse: 1:0\', file=sys.stderr)\n'
            "else:\n"
            "    print(f'E | error while running yoimports on file \"{filename}\": yoimports: "
            "error while processing stdin: can\\'t parse source code: 2:12: expected token', file=sys.stderr)\n"
            "print('Traceback (most recent call last):', file=sys.stderr)\n"
            "sys.exit(1)\n"
        )
        self.assertEqual(self.check({"b.py": b"ruff", "a.py": b"black", "c.go": b"go"}), [
            "a.py:1:1: [ya style] Syntax error",
            "b.py:2:1: [ya style] Syntax error: unexpected EOF",
            "c.go:2:12: [ya style] Syntax error: expected token",
        ])

    def test_fails_incomplete_without_forwarding_tool_stderr(self):
        self.formatter("pass\n")
        with self.assertRaisesRegex(CheckError, "may have skipped the file or removed all content"):
            self.check({"a.py": b"import os\n"})
        for body in ("print('private log content', file=sys.stderr); sys.exit(1)\n",
                     "print('private log content', file=sys.stderr)\n",
                     "print('unverified stdout'); sys.exit(3)\n"):
            self.formatter(body)
            with self.subTest(body=body), self.assertRaisesRegex(CheckError, "did not complete") as cm:
                self.check({"a.py": b"pass\n"})
            self.assertNotIn("private log content", str(cm.exception))

    def test_bounds_input_output_and_elapsed_time(self):
        self.formatter("sys.stdout.buffer.write(b'x' * 128)\n")
        with patch.object(arc_style, "MAX_OUTPUT_GROWTH", 16):
            with self.assertRaisesRegex(CheckError, "output limit"):
                self.check({"a.py": b"pass\n"})
        with patch.object(checks.local, "MAX_INPUT_BYTES", 1):
            with self.assertRaisesRegex(CheckError, "Too many bytes"):
                self.check({"a.py": b"pass\n"})
        self.formatter("time.sleep(30)\n")
        started = time.monotonic()
        with self.assertRaisesRegex(CheckError, "time limit"):
            self.check({"a.py": b"pass\n"}, timeout=0.1)
        self.assertLess(time.monotonic() - started, 3)

    def test_resolves_only_the_cached_native_binary_for_the_installed_launcher(self):
        installed = self.base / "bin"
        installed.mkdir()
        home = self.base / "home"
        home.mkdir()
        (self.root / ".arcadia.root").touch()
        digest = "123456789012345678901234567890ab"
        platform_map = {"data": {arc_style._platform(): {"md5": digest}}}
        launcher = self.root / "ya"
        launcher.write_text(
            "#!/bin/sh\nexit 99\nPLATFORM_MAP = " + json.dumps(platform_map, indent=4) + "\n"
        )
        launcher.chmod(0o700)
        (installed / "ya").symlink_to(launcher)
        cache = home / ".ya" / "tools"
        expected = cache / f"{digest[:10]}_d" / "ya-bin"
        other = cache / "0000000000_d" / "ya-bin"
        for binary in (expected, other):
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b"\x7fELF")
            binary.chmod(0o700)
        with patch.object(Path, "home", return_value=home), patch.dict(os.environ, {"PATH": str(installed)}):
            self.assertEqual(arc_style.resolve(self.root), str(expected))
            expected.chmod(0o722)
            with self.assertRaisesRegex(CheckError, "native ya is unavailable"):
                arc_style.resolve(self.root)
            expected.unlink()
            expected.symlink_to(other)
            with self.assertRaisesRegex(CheckError, "native ya is unavailable"):
                arc_style.resolve(self.root)


if __name__ == "__main__":
    unittest.main()
