"""Parity of the staged reader, passive hook state, and actionable E501 messages."""
from contextlib import closing
import json
import os
import selectors
import sqlite3
import time
import unittest
from unittest.mock import patch

import test_commit_lint as fixture
from test_checks import workflow

commit = workflow.commit_lint
local = workflow.local_checks


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.CommitTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.root = self.f.root

    def test_batch_reads_distinct_names_same_binary_and_empty(self):
        cases = {
            "empty.py": b"", "a b.py": b"v = 1", "same.py": b"v = 1",
            "bytes.py": b"line\n\x00\xff\n" + b"k" * 170000 + b"\n",
        }
        for name, body in cases.items():
            (self.root / name).write_bytes(body)
        self.f.git("add", "--", *cases)
        files = commit._git_files(self.root, time.monotonic() + 10, {"ruff": str(self.f.binary)})
        self.assertEqual(len(files), 4)
        (self.root / "a b.py").write_text("different\n")
        with patch.object(commit.subprocess, "Popen", wraps=commit.subprocess.Popen) as spawn:
            self.assertEqual(commit._git_blobs(self.root, files, time.monotonic() + 10), cases)
            spawn.assert_called_once()
            self.assertEqual(spawn.call_args.args[0][-2:], ["cat-file", "--batch"])
            self.assertEqual(spawn.call_args.kwargs["env"]["GIT_NO_REPLACE_OBJECTS"], "1")

    def test_over_budget_does_not_authorize_or_run_ruff(self):
        self.f.stage("x = 0\n", "a.py")
        self.f.stage("y = 0\n", "b.py")
        with patch.object(local, "MAX_INPUT_BYTES", 10):
            self.f.denied(self.f.pre(), commit.INDEX)
        self.assertEqual(self.f.calls(), [])
        self.assertEqual(self.f.pre(), {})

    def test_failure_after_an_earlier_valid_blob(self):
        self.f.stage("safe=1\n")
        real = commit._git_files
        def damaged(*args):
            return real(*args) | {"bad.py": "f" * 40}
        with patch.object(commit, "_git_files", side_effect=damaged):
            self.f.denied(self.f.pre(), commit.INDEX)
        self.assertEqual(self.f.calls(), [])

    def test_index_changed_between_batch_and_second_listing(self):
        self.f.stage("value = 1\n")
        original = commit._git_blobs

        def moving(*args):
            blobs = original(*args)
            self.f.stage("import os\n")
            return blobs
        with patch.object(commit, "_git_blobs", side_effect=moving):
            self.f.denied(self.f.pre(), commit.CHANGED)
        self.f.denied(self.f.pre(), "F401")

    def test_corrupt_batch_frames_are_refused(self):
        key = b"a"*40
        for wire in (b"", b"bad\n", key + b" blob 8\none", key + b" tree 0\n\n",
                     b"b"*40 + b" blob 0\n\n", key + b" blob 1\naX", key + b" blob -1\n",
                     key + b" blob 0\n\nextra", key + b" blob 400\n", b"a"*130):
            r, w = os.pipe()
            with os.fdopen(r, "rb") as reader, selectors.DefaultSelector() as selector:
                with os.fdopen(w, "wb") as writer:
                    writer.write(wire)
                selector.register(reader, selectors.EVENT_READ)
                with self.subTest(wire=wire), self.assertRaises(ValueError):
                    commit._read_blob(r, selector, key, 100, time.monotonic()+1)

    def test_timeout_if_writer_never_completes(self):
        r, w = os.pipe()
        with os.fdopen(r, "rb") as reader, os.fdopen(w, "wb"), selectors.DefaultSelector() as selector:
            selector.register(reader, selectors.EVENT_READ)
            with self.assertRaises(TimeoutError):
                commit._read_blob(r, selector, b"a"*64, 40, time.monotonic()+0.03)

    def test_invalid_headers_across_read_boundaries(self):
        key = b"a"*40
        for suffix in (b" " * 120 + b"blob 0", b" blob 00", b"\tblob 0", b" blob  0"):
            wire = key + suffix + b"\n\n"
            def fragmented(fd, limit):
                nonlocal wire
                size = min(limit, 49)
                part, wire = wire[:size], wire[size:]
                return part
            with patch.object(commit.os, "read", side_effect=fragmented):
                with selectors.DefaultSelector() as sel, patch.object(sel, "select", return_value=[True]):
                    with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                        commit._read_blob(-1, sel, key, 100, time.monotonic()+1)

    def test_stalled_reader_cannot_hold_request_pipe(self):
        r, w = os.pipe()
        with os.fdopen(r, "rb"), os.fdopen(w, "wb"):
            os.set_blocking(w, False)
            for block in (65536, 1024, 1):
                try:
                    while os.write(w, b"a" * block):
                        pass
                except BlockingIOError:
                    continue
            with self.assertRaises(TimeoutError):
                commit._send_oid(w, b"a"*40, time.monotonic()+0.03)

    def test_header_in_multiple_chunks_sha256(self):
        key = b"a"*64
        frame = [key[:25], key[25:] + b" blob 3", b"\na\n", b"b\n"]
        with patch.object(commit.os, "read", side_effect=frame):
            with selectors.DefaultSelector() as sel, patch.object(sel, "select", return_value=[True]):
                self.assertEqual(commit._read_blob(-1, sel, key, 3, time.monotonic()+2), b"a\nb")


class FeedbackAndLedgerTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.CommitTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.configure(review="off")
        self.f.request()

    def test_read_only_command_preserves_admission_without_task_rewrite(self):
        with closing(sqlite3.connect(self.f.data / "checks.sqlite3")) as db:
            db.executescript("CREATE TABLE task_writes(id TEXT); CREATE TRIGGER watch_update "
                             "AFTER UPDATE ON tasks BEGIN INSERT INTO task_writes VALUES(new.id); END;")
            tool = dict(tool_name="Bash", tool_use_id="inspect", tool_input={"command":"git status"})
            self.assertEqual(self.f.event("PreToolUse", **tool), {})
            self.assertEqual(self.f.event("PostToolUse", **tool, status="completed"), {})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM task_writes").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT decision,returned FROM shell_calls").fetchall(), [("pass", 1)])
            self.f.denied(self.f.event("PreToolUse", **tool), "Duplicate")
            self.assertEqual(self.f.event("Stop"), {})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM task_writes").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks WHERE active=1").fetchone()[0], 0)

    def test_no_phantom_tip_on_other_rules(self):
        for findings in ([], ["f.py:5 F401"], ["f.py:1:2: [flake8] E302 before"],
                         ["E501.py:1:2: [mypy] assignment"], ["flake8 missing"]):
            self.assertEqual(local.linters.wrap_hint(findings), "")

    def test_e501_guidance_for_specific_findings_only(self):
        msg = "sample.py:1:80: [flake8] E501 line too long (85 > 79 characters)"
        hint = local.linters.wrap_hint([msg, msg])
        self.assertIn("adjacent literals", hint)
        self.assertIn("exact value", hint)
        self.assertEqual(hint.count("adjacent literals"), 1)
        self.assertNotIn("sample.py", hint)
        self.f.stage("value = 1\n")
        with patch.object(local, "run_ruff", return_value=([msg], None)):
            denial = self.f.denied(self.f.pre(), "E501")
        self.assertIn("stage only", denial)
        self.assertIn("retry", denial)
        self.assertIn(msg, denial)
        self.assertNotIn("NOTE", denial)
        with closing(sqlite3.connect(self.f.data / "checks.sqlite3")) as db:
            state = json.loads(db.execute("SELECT state FROM tasks WHERE active=1").fetchone()[0])
            self.assertNotIn(msg, json.dumps(state))
        self.assertEqual(self.f.pre(), {})
