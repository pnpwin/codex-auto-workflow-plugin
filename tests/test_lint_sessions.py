"""Black-box scope, redelivery and minimal local telemetry for Checks."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from unittest.mock import patch

from test_commit_lint import LintCase, checks


class LocalHooks(LintCase):
    def setUp(self):
        super().setUp()
        self.db = self.data / "lint.sqlite3"
        self.other = self.base / "other"
        (self.other / ".git").mkdir(parents=True)
        self.project = {"early": True, "ruff": str(self.binary)}
        self.settings.write_text(json.dumps({"projects": {
            str(self.root): self.project, str(self.other): self.project}}))

    def payload(self, name, **details):
        return dict(hook_event_name=name, session_id="shared", turn_id="first",
                    cwd=str(self.root), permission_mode="default",
                    tool_name="Write", tool_use_id="w", tool_input={"file_path": "private.py"}) | details

    def send(self, name, **details):
        return checks.handle(self.payload(name, **details), self.data)

    def usage(self, **kw):
        return self.send("PostModelRequest", **(dict(model="local-model", request_id="same",
                         token_usage=dict(input_tokens=50, cached_input_tokens=40, output_tokens=2)) | kw))

    def rows(self, sql):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute(sql).fetchall()

    def counts(self):
        return dict(self.rows("SELECT kind, count(*) FROM events GROUP BY kind"))

    def test_idle_at_home_and_no_prompt_handler_or_unrelated_usage(self):
        (self.base / "nested").mkdir()
        with patch.dict(os.environ, HOME=str(self.base)):
            for name in ("PreToolUse", "PostToolUse", "PostModelRequest"):
                self.assertEqual(self.send(name, cwd=str(self.base)), {})
            self.assertEqual(self.send("PostModelRequest", cwd=str(self.base / "nested")), {})
        self.assertEqual(self.send("UserPromptSubmit", prompt="Fix the faulty function in item.py"), {})
        self.assertFalse(self.db.exists())

    def test_only_completed_checks_count_and_no_diagnostics_are_stored(self):
        for call, content in enumerate(("import os\n", "import os\n", "value = 1\n")):
            key = str(call)
            self.send("PreToolUse", tool_use_id=key)
            (self.root / "private.py").write_text(content)
            output = self.send("PostToolUse", tool_use_id=key)
            self.assertEqual("F401" in str(output), call == 0)
            self.git("add", "private.py")
            if call == 0:
                self.denied(self.pre(), "F401")
        self.assertEqual(self.pre(), {})
        self.assertEqual(self.counts(), {"EarlyLintFinding": 1, "EarlyLintClean": 1,
                                         "CommitLintFinding": 1, "CommitLintClean": 1})
        values = str(self.rows("SELECT * FROM events") + self.rows("SELECT * FROM pending"))
        for raw in ("import os", "git commit", "private.py", "F401", str(self.root), "shared", "first"):
            self.assertNotIn(raw, values)
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)

    def test_no_input_and_missing_tool_do_not_count_as_clean(self):
        self.stage("text", "readme.md")
        self.assertEqual(self.pre(), {})
        self.binary.unlink()
        self.send("PreToolUse")
        (self.root / "private.py").write_text("value = 1\n")
        self.assertIn("incomplete", str(self.send("PostToolUse")))
        self.git("add", "private.py")
        self.denied(self.pre(), "environment")
        self.assertEqual(self.counts(), {"EarlyLintIncomplete": 1, "CommitLintIncomplete": 1})

    def test_preflight_survives_an_unusable_journal(self):
        self.stage("import os\n")
        unrelated = self.base / "private"
        unrelated.write_bytes(b"untouched")
        self.db.symlink_to(unrelated)
        self.denied(self.pre(), "F401")
        self.assertEqual(unrelated.read_bytes(), b"untouched")

    def test_project_own_data_and_untrusted_policy_cannot_run_tools(self):
        self.stage("import os\n")
        data = self.root / "data"
        data.mkdir(mode=0o700)
        (data / "local_checks.json").write_bytes(self.settings.read_bytes())
        event = self.payload("PreToolUse", tool_name="Bash", tool_input={"command": "git commit -m private"})
        for config in (data, self.data):
            if config == self.data:
                self.settings.chmod(0o666)
            self.denied(checks.handle(event, config), "environment")
            self.assertFalse((config / "lint.sqlite3").exists())
            self.assertFalse(self.calls())

    def test_cross_session_turn_agent_and_project_events_cannot_claim_an_edit(self):
        self.send("PreToolUse")
        (self.root / "private.py").write_text("import os\n")
        (self.other / "private.py").write_text("import os\n")
        for override in (dict(session_id="another"), dict(agent_id="child"), dict(turn_id="later"),
                         dict(tool_use_id="other"), dict(cwd=str(self.other)), dict(cwd=str(self.base))):
            self.assertEqual(self.send("PostToolUse", **override), {})
        self.assertEqual(self.calls(), [])
        self.assertIn("F401", str(self.send("PostToolUse")))
        self.send("PreToolUse")
        (self.root / "private.py").write_text("import os\n# replay\n")
        self.assertEqual(self.send("PostToolUse"), {})
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.counts(), {"EarlyLintFinding": 1})

    def test_shell_edits_in_one_tree_report_only_their_own_files(self):
        def shell(when, session, command):
            return self.send(when, session_id=session, tool_name="Bash", tool_input={"command": command})

        edits = {"a": "printf 'import os\\n' > a.py", "b": 'echo "import os" > b.py'}
        for session, command in edits.items():
            self.assertEqual(shell("PreToolUse", session, command), {})
        for filename in ("a.py", "b.py"):
            (self.root / filename).write_text("import os\n")
        for session, command in reversed(list(edits.items())):
            feedback = str(shell("PostToolUse", session, command))
            self.assertIn(session + ".py:1: F401", feedback)
            self.assertNotIn(("a" if session == "b" else "b") + ".py", feedback)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(self.counts(), {"EarlyLintFinding": 2})

    def test_ambiguous_edits_do_not_scan_neighbouring_changes(self):
        for command in ("printf text > $name.py", "echo x > a.py && echo y > b.py", "echo '> a.py'",
                        "python -c 'p.write_text(data)'", "echo x > *.py", "echo msg # > someone-else.py"):
            call = dict(tool_name="Bash", tool_input={"command": command}, tool_use_id=command)
            self.assertEqual(self.send("PreToolUse", **call), {})
            (self.root / "someone-else.py").write_text(f"import os\n# {command}\n")
            self.assertEqual(self.send("PostToolUse", **call), {})
        self.assertEqual(self.calls(), [])

    def test_unmatched_project_does_not_inherit_the_callers_telemetry(self):
        target = self.base / "unlisted"
        (target / ".git").mkdir(parents=True)
        for command in (f"git -C '{target}' commit -a", f"git -C '{target}' commit"):
            self.send("PreToolUse", tool_name="Bash", tool_input={"command": command})
        with patch.object(checks.commit_lint, "_arc", return_value=os.fsencode(target)):
            result = self.send("PreToolUse", tool_name="Bash", tool_input={"command": "arc commit"})
            self.denied(result, "index")
        expected = checks.digest(checks.hashlib.sha256(b"shared").hexdigest(), "first", str(target))
        self.assertEqual(self.rows("SELECT DISTINCT turn FROM events"), [(expected,)])
        self.assertEqual(self.counts(), {"CommitLintIncomplete": 2})

    def test_bad_workdir_outside_project_cannot_create_receipts(self):
        for command, workdir in (("git commit", "absent"), ("git -C absent commit", ".")):
            self.send("PreToolUse", cwd=str(self.base), tool_name="Bash",
                      tool_input={"workdir": workdir, "command": command})
        self.assertFalse(self.db.exists())

    def test_nested_worktree_discovers_its_own_policy_even_under_a_pinned_parent(self):
        for subdir in ("nested", "second"):
            folder = self.root / subdir
            folder.mkdir()
            if subdir == "nested":
                (folder / ".git").mkdir()
                (folder / ".flake8").write_text("[flake8]\nmax-line-length=80\n")
            else:
                self.settings.write_text(json.dumps({"projects": {
                    str(self.root): self.project, str(folder): self.project}}))
            call = dict(tool_use_id=subdir, tool_input={"file_path": subdir + "/item.py"})
            self.send("PreToolUse", **call)
            (folder / "item.py").write_text("import os\n")
            with patch.dict(os.environ, PATH=os.defpath):
                result = self.send("PostToolUse", **call)
            if subdir == "nested":
                self.assertIn("flake8 unavailable", str(result))
            else:
                self.assertEqual(result, {})
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.counts(), {"EarlyLintIncomplete": 1})

    def test_replaced_path_between_inspection_and_open_is_not_linted(self):
        self.send("PreToolUse")
        target = self.root / "private.py"
        target.write_text("value = 1\n")
        other = self.root / "replacement"
        other.write_text("import os\n")
        original = os.open

        def swap(path, *args, **kwargs):
            if path == target.name and kwargs.get("dir_fd") is not None:
                other.replace(target)
            return original(path, *args, **kwargs)

        with patch.object(os, "open", side_effect=swap):
            self.assertIn("incomplete", str(self.send("PostToolUse")))
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.counts(), {"EarlyLintIncomplete": 1})

    def test_cancelled_and_expired_tool_results_never_consume_new_edits(self):
        with patch.object(checks.time, "time", return_value=100):
            self.send("PreToolUse", tool_use_id="old")
        self.send("PreToolUse", tool_use_id="new")
        self.send("PreToolUse", tool_use_id="cancel")
        (self.root / "private.py").write_text("import os\n")
        self.assertEqual(self.send("PostToolUse", tool_use_id="old"), {})
        self.assertEqual(self.send("PostToolUse", tool_use_id="cancel", interrupted=True), {})
        self.assertEqual(self.send("PostToolUse", tool_use_id="cancel"), {})
        self.assertIn("F401", str(self.send("PostToolUse", tool_use_id="new")))
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.counts(), {"EarlyLintFinding": 1})

    def test_no_sql_lock_is_held_while_a_linter_runs(self):
        def other_session(*args, **kwargs):
            self.usage(session_id="independent")
            self.assertEqual(self.counts(), {"Usage": 1})
            return [], 0
        self.send("PreToolUse")
        (self.root / "private.py").write_text("value = 1\n")
        with patch.object(checks.local, "run_ruff", side_effect=other_session):
            self.assertEqual(self.send("PostToolUse"), {})
        self.assertEqual(self.counts(), {"EarlyLintClean": 1, "Usage": 1})

    def test_usage_counts_retries_once_and_flags_conflicts_and_missing_data(self):
        for _ in range(2):
            self.usage()
        self.usage(agent_id="child")
        self.usage(turn_id="second")
        self.usage(attempt_number=2)
        self.usage(request_id=None)
        self.usage(token_usage={"input_tokens": 51})
        self.assertEqual(self.counts(), {"Usage": 3, "UsageConflict": 1, "UsageUnknown": 1})
        self.assertEqual(self.rows("SELECT SUM(input_tokens), SUM(cached_tokens), SUM(output_tokens) "
                                   "FROM events"), [(150, 120, 6)])

    def test_simultaneous_processes_on_one_journal(self):
        env = dict(os.environ, PLUGIN_DATA=str(self.data), HOME=str(self.base))

        def run(event):
            output = subprocess.check_output([sys.executable, "-I", str(Path(checks.__file__))],
                                             input=json.dumps(event), env=env, text=True, timeout=15)
            return json.loads(output)

        contexts = [dict(cwd=str(p), session_id=s) for p in (self.root, self.other, self.base)
                    for s in ("a", "b")]
        with ThreadPoolExecutor(max_workers=6) as pool:
            for name in ("PreToolUse", "PostToolUse"):
                events = [self.payload(name, **c) for c in contexts]
                outputs = list(pool.map(run, events))
                if name == "PreToolUse":
                    self.assertFalse(any(outputs))
                    for p in (self.root, self.other, self.base):
                        (p / "private.py").write_text("import os\n")
                    contexts.reverse()
                else:
                    self.assertEqual(["F401" in str(v) for v in outputs], [False] * 2 + [True] * 4)
        self.assertEqual(self.counts(), {"EarlyLintFinding": 4})
        self.assertEqual(self.rows("SELECT COUNT(DISTINCT session), COUNT(DISTINCT turn) FROM events"),
                         [(2, 4)])
