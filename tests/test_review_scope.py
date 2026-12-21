"""Exercise read-only authorization before any shell command runs."""
from unittest.mock import patch
import unittest

import test_checks as fixture


class SnapshotReads(unittest.TestCase):
    def setUp(self):
        f = self.f = fixture.WorkflowTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        (f.root / ".gitignore").write_text(".env\nignored/\n")
        (f.root / ".env").write_text("synthetic private fixture\n")
        (f.root / "ignored").mkdir()
        (f.root / "ignored/hidden").write_text("synthetic fixture\n")
        (f.root / "alias").symlink_to(".env")
        (f.root / "alias-dir").symlink_to("ignored", target_is_directory=True)
        (f.root / "src").mkdir()
        (f.root / "src/note.txt").write_text("visible\n")
        f.git("add", "--", "alias", "alias-dir", "src/note.txt")

    def denied(self, fields, *commands):
        for command in commands:
            with self.subTest(command=command):
                result = self.f.shell(command, **fields)
                self.assertEqual(result.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", result)

    def test_critic_cannot_read_or_list_unbound_entries(self):
        f = self.f
        f.start()
        child = f.spawn("critic")
        (f.root / "late.txt").write_text("not in the assigned snapshot\n")
        self.denied(child, "cat .env", "head .env", "tail .env", "wc .env", "ls .env",
                    "grep -F -e synthetic .env", "cat alias", "cat alias-dir/hidden",
                    "cat late.txt", "ls", "ls .", "ls src", "ls ignored", "cat .git/config",
                    "head artifact.md .env", "ls artifact.md ignored", "cat ../other.txt")
        for command in ("cat ./artifact.md", "head src/note.txt", "tail src/note.txt", "wc artifact.md",
                        "ls artifact.md", "grep -F -e visible src/note.txt"):
            with self.subTest(command=command):
                self.assertEqual(f.shell(command, **child), {})

    def test_other_read_only_roles_use_the_same_boundary(self):
        f = self.f
        f.start("long")
        architect = f.spawn("architect")
        self.denied(architect, "cat .env", "cat alias", "ls src")
        self.assertEqual(f.shell("cat artifact.md", **architect), {})
        f.turn = "another"
        f.start()
        f.review("critic")
        verifier = f.spawn("verifier")
        self.denied(verifier, "cat .env", "head alias", "ls")
        self.assertEqual(f.shell("cat artifact.md", **verifier), {})

    def test_changed_bytes_and_replaced_parent_cannot_supply_a_read(self):
        f = self.f
        f.start()
        child = f.spawn("critic")
        f.file.write_text("changed after assignment\n")
        self.denied(child, "cat artifact.md")
        f.file.unlink()
        (f.root / ".env").write_text("test artifact\n")
        f.file.symlink_to(".env")
        (f.root / "src").rename(f.root / "saved")
        (f.root / "src").symlink_to("saved", target_is_directory=True)
        self.denied(child, "cat artifact.md", "head src/note.txt", "ls src/note.txt")

    def test_nested_cwd_is_relative_to_the_bound_git_root(self):
        f = self.f
        f.root = f.root / "src"
        f.start()
        fields = f.spawn("critic")
        self.assertEqual(f.shell("cat note.txt", **fields), {})
        self.denied(fields, "cat ../artifact.md", "cat ../.env", "ls")

    def test_tail_needs_an_unambiguous_file_operand(self):
        f = self.f
        (f.root / "+1").write_text("ordinary file\n")
        f.start()
        child = f.spawn("critic")
        self.denied(child, "tail +1")
        self.assertEqual(f.shell("tail ./+1", **child), {})

    def test_unsupported_mode_cannot_open_an_unobserved_read(self):
        f = self.f
        f.start()
        child = f.spawn("critic")
        self.denied(child | {"permission_mode": "unknown"}, "cat .env", "cat artifact.md")
        self.assertEqual(f.shell("cat artifact.md", permission_mode="acceptEdits", **child), {})

    def test_already_admitted_read_still_needs_proof_when_mode_changes(self):
        f = self.f
        f.start()
        child = f.spawn("critic")
        read = dict(tool_name="Bash", tool_input={"command": "cat artifact.md"},
                    tool_use_id="unexpected-mode", **child)
        self.assertEqual(f.event("PreToolUse", **read), {})
        f.event("PostToolUse", tool_response="partial", permission_mode="unknown", **read)
        f.finish("critic", child)
        self.assertIsNone(f.state()["critic"])

    def test_no_read_for_excluded_file_even_if_it_is_regular(self):
        f = self.f
        f.start()
        fields = f.spawn("critic")
        with patch.object(fixture.workflow.local_checks, "read_sources", side_effect=AssertionError):
            self.denied(fields, "cat .env", "cat alias", "ls .")
