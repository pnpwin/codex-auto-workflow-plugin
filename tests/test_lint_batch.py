"""Read staged Git blobs in a bounded batch."""
import os
import selectors
import time
from unittest.mock import patch

from test_commit_lint import LintCase, checks

commit = checks.commit_lint
local = checks.local


class BatchTests(LintCase):
    def test_batch_reads_distinct_names_same_binary_and_empty(self):
        cases = {
            "empty.py": b"", "a b.py": b"v = 1", "same.py": b"v = 1",
            "bytes.py": b"line\n\x00\xff\n" + b"k" * 170000 + b"\n",
        }
        for name, body in cases.items():
            (self.root / name).write_bytes(body)
        self.git("add", "--", *cases)
        files = commit._git_files(self.root, time.monotonic() + 10, {"ruff": str(self.binary)})
        self.assertEqual(len(files), 4)
        (self.root / "a b.py").write_text("different\n")
        with patch.object(commit.subprocess, "Popen", wraps=commit.subprocess.Popen) as spawn:
            self.assertEqual(commit._git_blobs(self.root, files, time.monotonic() + 10), cases)
            spawn.assert_called_once()
            self.assertEqual(spawn.call_args.args[0][-2:], ["cat-file", "--batch"])
            self.assertEqual(spawn.call_args.kwargs["env"]["GIT_NO_REPLACE_OBJECTS"], "1")

    def test_over_budget_does_not_authorize_or_run_ruff(self):
        self.stage("x = 0\n", "a.py")
        self.stage("y = 0\n", "b.py")
        with patch.object(local, "MAX_INPUT_BYTES", 10):
            self.denied(self.pre(), commit.INDEX)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.pre(), {})

    def test_failure_after_an_earlier_valid_blob(self):
        self.stage("safe=1\n")
        real = commit._git_files
        def damaged(*args):
            return real(*args) | {"bad.py": "f" * 40}
        with patch.object(commit, "_git_files", side_effect=damaged):
            self.denied(self.pre(), commit.INDEX)
        self.assertEqual(self.calls(), [])

    def test_index_changed_between_batch_and_second_listing(self):
        self.stage("value = 1\n")
        original = commit._git_blobs

        def moving(*args):
            blobs = original(*args)
            self.stage("import os\n")
            return blobs
        with patch.object(commit, "_git_blobs", side_effect=moving):
            self.denied(self.pre(), commit.CHANGED)
        self.denied(self.pre(), "F401")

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
