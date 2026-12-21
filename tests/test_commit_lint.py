"""Commit preflights use staged bytes, never execute a user's shell command."""
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/auto-workflow-checks/hooks"))
import checks


class LintCase(unittest.TestCase):
    """One temporary worktree, trusted policy and byte-checking Ruff substitute per test."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "work"
        self.data = self.base / "data"
        self.root.mkdir()
        self.data.mkdir(mode=0o700)
        self.settings = self.data / "local_checks.json"
        self.binary = self.base / "ruff"
        # Deliberately fail if the hook submits paths on disk or enables edits.
        self.binary.write_text(
            "#!" + sys.executable + "\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "assert args[0] == 'check' and args[-1] == '-'\n"
            "assert {'--no-fix', '--no-fix-only', '--no-cache'} <= set(args)\n"
            "f = args[args.index('--stdin-filename') + 1]\n"
            "s = sys.stdin.buffer.read()\n"
            "with Path(__file__).with_name('calls').open('a') as out:\n"
            "    print(json.dumps([Path(f).name, s.decode()]), file=out)\n"
            "bad = b'import os' in s\n"
            "print(json.dumps([dict(filename=f, code='F401', location={'row': 1}, "
            "message='Unused import')] if bad else []))\n"
            "sys.exit(int(bad))\n"
        )
        self.binary.chmod(0o700)
        self.configure()
        self.n = itertools.count()
        self.turn = "one"
        self.env = patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                              GIT_TERMINAL_PROMPT="0")
        self.env.start()
        self.addCleanup(self.env.stop)
        self.git("init", "--quiet")

    def configure(self, **options):
        self.settings.write_text(json.dumps({
            "projects": {str(self.root): {"ruff": str(self.binary), **options}},
        }))

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Test",
                                        "-c", "user.email=nobody@example.invalid",
                                        "-c", "commit.gpgSign=false", *args], cwd=self.root)

    def stage(self, source, name="target.py"):
        file = self.root / name
        file.write_text(source)
        self.git("add", "--", name)
        return file

    def event(self, name, **details):
        return checks.handle(dict(hook_event_name=name, session_id="s", turn_id=self.turn,
                                    permission_mode="default", cwd=str(self.root)) | details, self.data)

    def pre(self, command='git commit -m "fix"', **options):
        return self.event("PreToolUse", tool_name="Bash", tool_use_id=str(next(self.n)),
                          tool_input={"command": command, **options})

    def denied(self, reply, fragment):
        decision = reply["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn(fragment, decision["permissionDecisionReason"])
        return decision["permissionDecisionReason"]

    def calls(self):
        log = self.base / "calls"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


class CommitTests(LintCase):
    def test_git_rejects_oversized_stdout_and_stderr(self):
        for stream in ("stdout", "stderr"):
            with self.subTest(stream=stream):
                command = [sys.executable, "-c", (
                    f"import sys, time; print('x' * 4096, file=sys.{stream}, flush=True); time.sleep(10)"
                )]
                with patch.object(checks.local, "git_command", return_value=command), \
                        patch.object(checks.local, "MAX_INPUT_BYTES", 1024), \
                        patch.object(checks.local.linters, "MAX_OUTPUT", 1024):
                    with self.assertRaisesRegex(checks.local.SnapshotError, "Git ls-files could not complete") as error:
                        checks.local._git(self.root, "ls-files", timeout=2)
                    self.assertIn("output limit", str(error.exception.__cause__))

    def test_preflight_uses_local_objects_and_an_external_vcs(self):
        environment = checks.local.git_environment()
        self.assertEqual(environment["GIT_NO_LAZY_FETCH"], "1")
        self.assertEqual(environment["GIT_ALLOW_PROTOCOL"], "")
        for name in ("git", "arc"):
            with self.subTest(name=name):
                tool = self.root / name
                tool.write_text("test data")
                tool.chmod(0o700)
                with patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.defpath):
                    with self.assertRaises(checks.local.CheckError):
                        checks.local.vcs_executable(name, self.root)
                tool.unlink()
                with patch.dict(os.environ, PATH="." + os.pathsep + os.defpath):
                    with self.assertRaises(checks.local.CheckError):
                        checks.local.vcs_executable(name, self.root)

    def test_bad_index_clean_disk_first_commit_then_retry(self):
        f = self.stage("import os\n")
        f.write_text("answer = 42\n")
        self.denied(self.pre(), "target.py:1: F401")
        self.assertEqual(self.git("show", ":target.py"), b"import os\n")
        self.assertEqual(f.read_text(), "answer = 42\n")
        self.git("add", "target.py")
        self.assertEqual(self.pre(), {})
        self.assertEqual(self.calls(), [["target.py", "import os\n"], ["target.py", "answer = 42\n"]])

    def test_clean_index_dangling_worktree_and_no_untouched_inputs(self):
        self.stage("import os\n", "old.py")
        self.git("commit", "-qm", "base")
        self.stage("x = 0\n", "space файл.py").write_text("import os\n")
        self.stage("x = 1\n", "-dash.py").unlink()
        (self.root / "ignored.py").write_text("import os\n")
        self.assertEqual(self.pre("git commit -qm 'subject; not a command'"), {})
        self.assertCountEqual(self.calls(), [["space файл.py", "x = 0\n"], ["-dash.py", "x = 1\n"]])

    def test_rename_checks_destination_and_ignores_removal(self):
        self.stage("import os\n", "gone.py")
        self.stage("import os\n", "old.txt")
        self.git("commit", "-qm", "base")
        self.git("mv", "old.txt", "renamed.py")
        self.git("rm", "--cached", "--quiet", "gone.py")
        self.denied(self.pre(), "renamed.py:1: F401")
        self.assertEqual(self.calls(), [["renamed.py", "import os\n"]])

    def test_empty_and_docs_only_do_not_need_the_binary(self):
        self.binary.unlink()
        self.assertEqual(self.pre(), {})
        self.stage("import os\n", "example.md")
        self.assertEqual(self.pre(), {})

    def test_legacy_empty_project_map_uses_discovery(self):
        self.stage("import os\n")
        self.settings.write_text('{"projects":{}}')
        with patch.dict(os.environ, PATH=str(self.base) + os.pathsep + os.defpath):
            self.denied(self.pre(), "F401")
            self.denied(self.pre("git commit -a"), "candidate")
        self.assertEqual(len(self.calls()), 1)

    def test_plain_reads_help_and_dry_run_do_not_invoke_ruff(self):
        self.stage("import os\n")
        for cmd in ("git status", "git log --oneline", "echo 'git commit'", "echo git commit",
                    "git commit --dry-run", "git commit -h", "arc help commit", "git show HEAD:commit"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.pre(cmd), {})
        self.assertFalse(self.calls())

    def test_unknown_candidate_requires_separate_staging(self):
        self.stage("good = 1\n")
        for cmd in ("git add . && git commit -m update", "git commit -- target.py", "git commit -am fix",
                    "git commit -m ok -a", "git commit --only target.py", "git commit --patch",
                    "git commit --pathspec-from-file=list", "git commit --amend --no-edit",
                    "git commit --dry-run && git commit", "git add .\ngit commit -m fix",
                    "GIT_INDEX_FILE=other git commit", "git commit -m \"$(git add .)\""):
            with self.subTest(cmd=cmd):
                self.denied(self.pre(cmd), "candidate")
        self.assertFalse(self.calls())

    def test_explicit_workdir_cannot_select_a_checkout_inside_profile_data(self):
        nested = self.data / "inner"
        (nested / ".git").mkdir(parents=True)
        with patch.object(checks.commit_lint, "_check", side_effect=AssertionError):
            self.denied(self.pre(workdir=str(nested)), "environment")

    def test_nested_directory_and_explicit_workdir(self):
        (self.root / "sub").mkdir()
        self.stage("import os\n")
        self.denied(self.pre("git commit", workdir=str(self.root / "sub")), "F401")
        self.denied(self.pre("git -C sub commit -m update"), "F401")

    def test_missing_ruff_is_an_environment_problem(self):
        self.stage("import os\n")
        self.binary.unlink()
        reason = self.denied(self.pre(), "environment")
        self.assertNotIn(str(self.base), reason)
        self.assertNotIn("F401", reason)

    def test_tool_error_and_incomplete_json_are_not_findings(self):
        self.stage("x = 3\n")
        for script in ("echo malformed", "echo private >&2; exit 2", "echo '[]'; exit 1"):
            self.binary.write_text("#!/bin/sh\n" + script + "\n")
            reason = self.denied(self.pre(), "environment")
            self.assertNotIn("private", reason)

    def test_change_during_lint_requires_retry(self):
        self.stage("good = 1\n")
        original = checks.local.run_ruff

        def mutate(*args, **kwargs):
            result = original(*args, **kwargs)
            self.stage("import os\n")
            return result

        with patch.object(checks.local, "run_ruff", side_effect=mutate):
            self.denied(self.pre(), "changed")
        self.denied(self.pre(), "F401")

    def test_unstaged_configuration_cannot_suppress_findings(self):
        cfg = self.stage("[lint]\n", "ruff.toml")
        self.configure(config=str(cfg))
        self.stage("import os\n")
        cfg.write_text('exclude = ["target.py"]\n')
        self.denied(self.pre(), "F401")
        cfg.unlink()
        self.denied(self.pre(), "F401")
        self.stage("pass\n")
        self.assertEqual(self.pre(), {})
        self.assertEqual(len(self.calls()), 3)

    def test_change_only_to_staged_config_requires_retry(self):
        cfg = self.stage('[lint]\n', 'ruff.toml')
        self.configure(config=str(cfg))
        self.stage("good = 1\n")
        original = checks.local.run_ruff

        def change_rules(*args, **kwargs):
            result = original(*args, **kwargs)
            self.stage('select = ["F"]\n', "ruff.toml")
            cfg.write_text("[lint]\n")
            return result

        with patch.object(checks.local, "run_ruff", side_effect=change_rules):
            self.denied(self.pre(), "config")
        self.assertEqual(len(self.calls()), 1)

    def test_project_configuration_must_not_follow_unstaged_link(self):
        cfg = self.stage('[lint]\n', 'ruff.toml')
        self.configure(config=str(cfg))
        self.stage("import os\n")
        other = self.base / "other.toml"
        other.write_text('exclude = ["target.py"]\n')
        cfg.unlink()
        cfg.symlink_to(other)
        self.denied(self.pre(), "F401")
        self.assertEqual(len(self.calls()), 1)
        self.assertTrue(cfg.is_symlink())
        self.assertEqual(other.read_text(), 'exclude = ["target.py"]\n')

    def test_multiple_roots_do_not_hide_a_checked_candidate(self):
        other = self.base / "other"
        other.mkdir()
        self.git("init", "--quiet", str(other))
        self.stage("import os\n")
        self.denied(self.pre("git -C ../other commit -m noop && git commit -m two"), "candidate")
        self.denied(self.pre("git -C ../other -C ../work commit -m one"), "F401")
        self.denied(self.pre("git commit", workdir=str(self.root)), "F401")

    def test_alternate_git_index_denied(self):
        self.stage("import os\n")
        with patch.dict(os.environ, GIT_INDEX_FILE=str(self.base / "otherindex")):
            self.denied(self.pre(), "candidate")
        self.assertFalse(self.calls())

    def test_scoped_transport_config_preserves_the_index_check(self):
        # Desktop supplies two sets of transport settings, including an empty helper.
        config = {"GIT_CONFIG_COUNT": "10"}
        keys = ("credential.{}.helper", "credential.{}.helper", "credential.{}.useHttpPath",
                "http.{}.proactiveAuth", "http.{}.followRedirects")
        for i in range(10):
            scope = f"https://host{i // 5}.example.invalid"
            config[f"GIT_CONFIG_KEY_{i}"] = keys[i % 5].format(scope)
            config[f"GIT_CONFIG_VALUE_{i}"] = ("", "fixture", "true", "basic", "false")[i % 5]
        f = self.stage("import os\n")
        f.write_text("answer = 42\n")
        with patch.dict(os.environ, config):
            self.denied(self.pre(), "target.py:1: F401")
            self.assertFalse(set(config) & checks.local.git_environment().keys())
        self.stage("answer = 42\n").write_text("import os\n")
        with patch.dict(os.environ, config):
            self.assertEqual(self.pre(), {})
            for name in ("GIT_INDEX_FILE", "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE",
                         "GIT_CONFIG_PARAMETERS"):
                with self.subTest(name=name), patch.dict(os.environ, {name: "other"}):
                    self.denied(self.pre(), "candidate")
        self.assertEqual([body for _, body in self.calls()], ["import os\n", "answer = 42\n"])

    def test_unknown_or_incomplete_git_config_stops_before_lint(self):
        self.stage("answer = 42\n")
        with patch.dict(os.environ, GIT_CONFIG_COUNT="0"):
            self.assertEqual(self.pre(), {})
        pair = dict(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="credential.example.helper",
                    GIT_CONFIG_VALUE_0="private-placeholder")
        for bad in ({"GIT_CONFIG_COUNT": "-1"}, {"GIT_CONFIG_COUNT": "many"},
                    {"GIT_CONFIG_COUNT": "2"}, {"GIT_CONFIG_COUNT": "0"},
                    {"GIT_CONFIG_KEY_0": "core.worktree"}, {"GIT_CONFIG_KEY_0": "http.example.proxy"},
                    {"GIT_CONFIG_KEY_0": "credential.helper"}, {"GIT_CONFIG_KEY_0": "http..followRedirects"},
                    {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_1": "core.bare", "GIT_CONFIG_VALUE_1": "true"}):
            with self.subTest(bad=bad), patch.dict(os.environ, pair | bad):
                reason = self.denied(self.pre(), "candidate")
                self.assertNotIn("private-placeholder", reason)
        with patch.dict(os.environ, pair):
            del os.environ["GIT_CONFIG_VALUE_0"]
            self.denied(self.pre(), "candidate")
        self.assertEqual(len(self.calls()), 1)

    def test_timeout_and_binary_change_hold_commit(self):
        self.stage("x = 1\n")
        original = checks.local.run_ruff

        def timeout(*args, source, timeout):
            return original(*args, source=source, timeout=0)

        def change(*args, **kwargs):
            result = original(*args, **kwargs)
            self.binary.write_text("#!/bin/sh\nexit 1\n")
            return result

        with patch.object(checks.local, "run_ruff", side_effect=timeout):
            self.denied(self.pre(), "environment")
        with patch.object(checks.local, "run_ruff", side_effect=change):
            self.denied(self.pre(), "changed")

    def test_arc_input_changes_during_lint(self):
        index = self.arc_fixture()
        index.write_text("answer = 42\n")
        original = checks.local.run_ruff

        def change(*args, **kwargs):
            result = original(*args, **kwargs)
            index.write_text("import os\n")
            return result

        with patch.object(checks.local, "run_ruff", side_effect=change):
            self.denied(self.pre("arc commit -m update"), "changed")
        self.denied(self.pre("arc commit -m update"), "F401")

    def test_quoted_literal_message_and_real_operators(self):
        self.stage("good = 1\n")
        for cmd in ("git commit -m ';'", "git commit -m '$5'", 'git commit -m "fix A && B"',
                    "git commit -m 'line one\nline two'"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.pre(cmd), {})
        self.assertEqual(len(self.calls()), 4)
        self.denied(self.pre("git commit -m ok && git status"), "candidate")

    def test_cd_into_configured_project_cannot_skip_lint(self):
        self.stage("import os\n")
        self.denied(self.pre("cd work && git commit -m single", workdir=str(self.base)), "candidate")

    def test_arc_limits_large_inputs(self):
        index = self.arc_fixture()
        index.write_bytes(b"x" * 2048)
        with patch.object(checks.commit_lint, "MAX_ARC_BYTES", 1024):
            self.denied(self.pre("arc commit -m update"), "index")
        self.assertFalse(self.calls())

    def arc_fixture(self):
        self.root = self.base / "arc-work"
        self.root.mkdir()
        self.configure()
        arc = self.base / "arc"
        arc.write_text(
            "#!" + sys.executable + "\n"
            "from pathlib import Path\n"
            "import sys\n"
            "base = Path(__file__).parent\n"
            "args = sys.argv[1:]\n"
            "if args == ['root']: print(base / 'arc-work')\n"
            "elif args == ['diff', '--cached', '--name-status', '--json']:\n"
            "    print((base / 'names').read_text())\n"
            "elif args == ['show', ':lib/item 1.py']:\n"
            "    sys.stdout.buffer.write((base / 'index').read_bytes())\n"
            "else:\n"
            "    (base / 'unexpected-arc').touch()\n"
            "    sys.exit(71)\n"
        )
        arc.chmod(0o700)
        env = patch.dict(os.environ, PATH=str(self.base) + os.pathsep + os.environ["PATH"])
        env.start()
        self.addCleanup(env.stop)
        (self.base / "names").write_text(json.dumps([{"names": [
            {"type": "file", "status": "modified", "path": "lib/item 1.py"},
            {"type": "file", "status": "deleted", "path": "deleted.py"},
            {"type": "file", "status": "added", "path": "new.md"},
        ]}]))
        path = self.root / "lib/item 1.py"
        path.parent.mkdir()
        path.write_text("answer = 42\n")
        return self.base / "index"

    def test_arc_new_file_status_from_nonempty_native_index(self):
        index = self.arc_fixture()
        names = self.base / "names"
        listing = json.loads(names.read_text())
        listing[0]["names"][0]["status"] = "new file"
        names.write_text(json.dumps(listing))
        index.write_text("import os\n")
        self.denied(self.pre("arc commit -m probe"), "F401")
        index.write_text("good = 1\n")
        (self.root / "lib/item 1.py").write_text("import os\n")
        self.assertEqual(self.pre("arc commit -m probe"), {})
        listing[0]["names"][0]["status"] = "unsupported"
        names.write_text(json.dumps(listing))
        self.denied(self.pre("arc commit -m probe"), "index")

    def test_arc_index_even_without_git_task(self):
        index = self.arc_fixture()
        index.write_text("import os\n")
        self.denied(self.pre("arc commit -m 'one'"), "lib/item 1.py:1: F401")
        index.write_text("good = 1\n")
        (self.root / "lib/item 1.py").write_text("import os\n")
        self.assertEqual(self.pre("arc commit -m 'two'"), {})
        self.assertFalse((self.base / "unexpected-arc").exists())
        self.assertEqual(len(self.calls()), 2)

    def test_arc_unreadable_malformed_or_ambiguous_never_pass(self):
        self.arc_fixture()
        self.denied(self.pre("arc commit"), "index")
        for raw in ('{}', '[]', 'unexpected', '[{"names":[{}]}]',
                    '[{"names":[{"status":"added","type":"file","path":"../out.py"}]}]'):
            (self.base / "names").write_text(raw)
            self.denied(self.pre("arc commit"), "index")
        for command in ("arc commit -a", "arc commit lib/item.py", "arc add . && arc commit"):
            self.denied(self.pre(command), "candidate")
        self.assertFalse((self.base / "unexpected-arc").exists())
        self.assertFalse(self.calls())


if __name__ == "__main__":
    unittest.main()
