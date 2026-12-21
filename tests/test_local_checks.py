import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.checks import local_checks


class LocalChecksTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.root = self.directory / "work"
        self.root.mkdir()
        self.data = self.directory / "data"
        self.data.mkdir()
        self.git("init", "--quiet")
        self.git("config", "user.name", "Local checks tests")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.hooksPath", os.devnull)
        self.git("config", "core.filemode", "true")
        (self.root / "example.py").write_text("value = 1\n")
        self.git("add", "example.py")
        self.git("commit", "--quiet", "-m", "baseline")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args], check=True, capture_output=True,
        ).stdout

    def snapshot(self):
        return local_checks.snapshot(self.root)

    def test_exact_content_preserves_approval_when_staged_and_committed(self):
        clean = self.snapshot()
        self.assertTrue(clean.clean)
        (self.root / "example.py").write_text("value = 2\n")
        working = self.snapshot()
        self.assertFalse(working.clean)
        self.assertNotEqual(clean.version, working.version)
        self.git("add", "example.py")
        self.assertEqual(self.snapshot().version, working.version)
        self.git("commit", "--quiet", "-m", "change")
        accepted = self.snapshot()
        self.assertEqual(accepted.version, working.version)
        self.assertTrue(accepted.clean)
        self.assertNotEqual(accepted.head, working.head)

    def test_partially_staged_change_invalidates_approval(self):
        file = self.root / "example.py"
        file.write_text("value = 3\n")
        self.git("add", "example.py")
        file.write_text("value = 1\n")
        baseline = self.snapshot()
        self.assertFalse(baseline.clean)
        self.git("restore", "--staged", "example.py")
        self.assertNotEqual(self.snapshot().version, baseline.version)
        self.assertTrue(self.snapshot().clean)

    def test_ignored_untracked_and_deleted_entries(self):
        (self.root / ".gitignore").write_text("ignored.py\n")
        (self.root / "added.py").write_text("added = 1\n")
        (self.root / "ignored.py").write_text("secret = 1\n")
        dirty = self.snapshot()
        self.assertFalse(dirty.clean)
        self.assertIn("added.py", dirty.files)
        self.assertNotIn("ignored.py", dirty.files)
        old = {hashlib.sha256(path.encode()).hexdigest(): digest for path, digest in dirty.files.items()}
        (self.root / "example.py").unlink()
        (self.root / "added.py").write_text("added = 2\n")
        updated = self.snapshot()
        self.assertNotEqual(updated.version, dirty.version)
        self.assertEqual(local_checks.changed(old, updated.files), ["added.py"])
        self.assertNotIn("example.py", updated.files)

    def test_staged_deletion_with_file_still_present_is_detected(self):
        clean = self.snapshot()
        self.git("rm", "--cached", "example.py")
        dirty = self.snapshot()
        self.assertFalse(dirty.clean)
        self.assertEqual(dirty.files, clean.files)
        self.assertNotEqual(dirty.version, clean.version)

    def test_symlink_content_is_bound_without_following_target(self):
        target = self.directory / "external"
        target.write_text("outside")
        link = self.root / "local.py"
        link.symlink_to(target)
        untracked = self.snapshot()
        target.write_text("changed outside")
        self.assertEqual(self.snapshot(), untracked)
        link.unlink()
        link.symlink_to(self.directory / "different")
        self.assertNotEqual(self.snapshot().version, untracked.version)

    def test_file_mode_is_bound(self):
        clean = self.snapshot()
        (self.root / "example.py").chmod(0o755)
        actual = self.snapshot()
        self.assertFalse(actual.clean)
        self.assertNotEqual(actual.version, clean.version)

    def test_non_git_and_nested_scope_fail_closed(self):
        nested = self.root / "nested"
        nested.mkdir()
        for path in (nested, self.directory):
            with self.subTest(path=path):
                with self.assertRaises(local_checks.SnapshotError):
                    local_checks.snapshot(path)

    def test_unmerged_index_fails_closed(self):
        oid = self.git("rev-parse", "HEAD:example.py").strip().decode()
        subprocess.run(
            ["git", "-C", str(self.root), "update-index", "--index-info"],
            input=f"0 {'0' * len(oid)}\texample.py\n100644 {oid} 1\texample.py\n",
            text=True,
            check=True,
        )
        with self.assertRaisesRegex(local_checks.SnapshotError, "conflicted"):
            self.snapshot()

    def configure_ruff(self, config=None):
        project = {"ruff": str(self.directory / "ruff")}
        if config is not None:
            project["config"] = str(config)
        (self.data / "local_checks.json").write_text(
            json.dumps({"projects": {str(self.root): project}}),
        )

    def test_literal_push_url_cannot_also_name_another_remote(self):
        url = "https://example.invalid/repo"
        self.git("remote", "add", "origin", url)
        head = self.git("rev-parse", "HEAD").decode().strip()
        branch = self.git("symbolic-ref", "HEAD").decode().strip()
        approval = local_checks.destination(self.root)
        command = f"git push -- {url} {head}:{branch}"
        self.assertTrue(local_checks.matches_push(self.root, head, approval, command))
        self.git("config", "remote.unrelated.url", "https://unrelated.invalid/repo")
        self.assertTrue(local_checks.matches_push(self.root, head, approval, command))
        for key in ("url", "pushurl"):
            with self.subTest(key=key):
                option = f"remote.{url}.{key}"
                self.git("config", option, "https://elsewhere.invalid/repo")
                self.assertFalse(local_checks.matches_push(self.root, head, approval, command))
                self.git("config", "--unset", option)

    def test_ruff_never_reopens_a_path_swapped_after_validation(self):
        self.configure_ruff()
        target = self.root / "example.py"
        outside = self.directory / "outside.py"
        outside.write_text("external = True\n")

        def replace_before_run(args, **kw):
            target.unlink()
            target.symlink_to(outside)
            self.assertEqual(kw["input"], b"value = 1\n")
            self.assertEqual(args[-1], "-")
            return subprocess.CompletedProcess(args, 0, "[]")

        with patch.object(local_checks.subprocess, "run", side_effect=replace_before_run):
            with self.assertRaises(local_checks.WorkspaceBusy):
                local_checks.check(self.root, ["example.py"], self.data)
        self.assertEqual(outside.read_bytes(), b"external = True\n")

    def test_trust_boundary_and_cache_identity(self):
        self.configure_ruff()
        executable = self.directory / "ruff"
        executable.write_bytes(b"fixture")
        old = local_checks.lint_identity(self.root, self.data)
        executable.write_bytes(b"updated")
        self.assertNotEqual(local_checks.lint_identity(self.root, self.data), old)
        executable.unlink()
        executable.symlink_to(self.root / "example.py")
        with self.assertRaises(local_checks.CheckError):
            local_checks.lint_identity(self.root, self.data)

    @patch.object(local_checks.subprocess, "run")
    def test_checks_are_opt_in(self, run):
        self.assertEqual(local_checks.check(self.root, ["example.py"], self.data), [])
        run.assert_not_called()

    @patch.object(local_checks.subprocess, "run")
    def test_grouped_diagnostics_are_deduplicated_and_read_only(self, run):
        self.configure_ruff()
        (self.root / "-more.py").write_text("more = True\n")
        (self.root / "link.py").symlink_to(self.root / "example.py")
        record = {
            "filename": str(self.root / "example.py"), "location": {"row": 3},
            "code": "F821", "message": "Undefined name",
        }
        run.side_effect = [subprocess.CompletedProcess([], 0, "[]"),
                           subprocess.CompletedProcess([], 1, json.dumps([record, record]))]
        result = local_checks.check(
            self.root, ["example.py", "example.py", "absent.py", "link.py", "-more.py"], self.data,
        )
        self.assertEqual(result, ["example.py:3: F821 Undefined name"])
        self.assertEqual(run.call_count, 2)
        self.assertEqual([call.kwargs["input"] for call in run.call_args_list],
                         [b"more = True\n", b"value = 1\n"])
        args = run.call_args.args[0]
        self.assertEqual(args[-3:], ["--stdin-filename", str(self.root / "example.py"), "-"])
        self.assertIn("--isolated", args)
        self.assertNotIn("--no-respect-gitignore", args)
        self.assertIn("--no-fix", args)
        self.assertIn("--no-fix-only", args)
        self.assertIn("--no-cache", args)
        self.assertNotIn("shell", run.call_args.kwargs)

    @patch.object(local_checks, "_diagnostics", return_value=[])
    def test_changed_ruff_config_includes_existing_python(self, diagnostics):
        config = self.root / "ruff.toml"
        config.write_text("[lint]\n")
        self.configure_ruff(config=config)
        original = subprocess.run

        def run(args, **kwargs):
            if args[0] == str(self.directory / "ruff"):
                self.assertIn(str(config), args)
                self.assertEqual(args[-3:], ["--stdin-filename", str(self.root / "example.py"), "-"])
                self.assertEqual(kwargs["input"], b"value = 1\n")
                return subprocess.CompletedProcess(args, 0, "[]")
            return original(args, **kwargs)

        with patch.object(local_checks.subprocess, "run", side_effect=run):
            self.assertEqual(local_checks.check(self.root, ["ruff.toml"], self.data), [])
        diagnostics.assert_called_once()

    @patch.object(local_checks.subprocess, "run")
    def test_failed_or_incomplete_ruff_result_raises(self, run):
        self.configure_ruff()
        for code, output in [(2, ""), (1, "[]"), (0, "truncated")]:
            with self.subTest(code=code, output=output):
                run.return_value = subprocess.CompletedProcess([], code, output)
                with self.assertRaises(local_checks.CheckError):
                    local_checks.check(self.root, ["example.py"], self.data)


if __name__ == "__main__":
    unittest.main()
