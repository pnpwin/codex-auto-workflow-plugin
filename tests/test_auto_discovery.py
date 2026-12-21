"""The default path uses real Git indexes, with no project enrollment."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_commit_lint import LintCase, checks

discovery = checks.discovery


class DefaultCase(LintCase):
    def setUp(self):
        super().setUp()
        self.settings.unlink()
        env = patch.dict(os.environ, PATH=str(self.base) + os.pathsep + os.defpath)
        env.start()
        self.addCleanup(env.stop)

    def plan(self, rules, files, **kwargs):
        config = discovery.Rules(files, lambda paths: {p: rules[p] for p in paths if p in rules})
        return [(job.name, job.config, job.options, sorted(job.files))
                for job in discovery.select(config, files, **kwargs)]

    def edit(self, path, source, cwd=None):
        target = cwd or self.root
        args = dict(tool_name="Write", cwd=str(target), tool_input={"path": path}, tool_use_id=str(next(self.n)))
        self.assertEqual(self.event("PreToolUse", **args), {})
        (target / path).write_text(source)
        return self.event("PostToolUse", **args)


class DiscoveryTests(DefaultCase):
    def test_typescript_in_an_eslint_only_project_is_explicitly_incomplete(self):
        self.stage("export default [{rules:{semi:'error'}}];", "eslint.config.mjs")
        for suffix in ("ts", "tsx", "cts", "mts"):
            path = "source." + suffix
            response = self.edit(path, "export const x: number = 1\n")
            self.assertIn("ESLint for TypeScript", str(response))
            self.git("add", "--", path)
            self.denied(self.pre(), "ESLint for TypeScript")
            self.git("rm", "--cached", path)
        self.assertFalse(self.calls())

    def test_tools_in_sibling_repositories_are_not_automatically_selected(self):
        import arc_style
        sibling = self.base / "other"
        sibling.mkdir()
        (sibling / ".git").mkdir()
        for name in ("git", "arc", "ya", "ruff"):
            candidate = sibling / name
            candidate.write_bytes(b"\x7fELF")
            candidate.chmod(0o700)
        for directory in (sibling, self.base / "link"):
            if directory != sibling:
                directory.symlink_to(sibling)
            with patch.dict(os.environ, PATH=str(directory)):
                for name in ("git", "arc"):
                    with self.assertRaises(checks.local.CheckError):
                        checks.local.vcs_executable(name, self.root)
                with self.assertRaises(checks.local.CheckError):
                    arc_style.resolve(self.root)
                with self.assertRaises(discovery.Incomplete):
                    discovery.program("ruff", self.root, self.data)

    def test_explicit_legacy_installations_exclude_sibling_checkouts(self):
        other = self.base / "other"
        (other / ".git").mkdir(parents=True)
        self.stage("import os\n")
        for name in ("ruff", "flake8", "mypy", "pyright"):
            tool = other / name
            tool.write_bytes(self.binary.read_bytes())
            tool.chmod(0o700)
            if name == "ruff":
                self.configure(ruff=str(tool))
            else:
                options = {"executable": str(tool)}
                if name == "pyright":
                    node = self.base / "node"
                    node.write_bytes(self.binary.read_bytes())
                    node.chmod(0o700)
                    options["node"] = str(node)
                self.settings.write_text(json.dumps({"projects": {str(self.root): {"linters": {name: options}}}}))
            self.denied(self.pre(), "environment")
        self.assertFalse((other / "calls").exists())
        self.assertFalse(self.calls())

    def test_native_entry_fast_path_skips_only_unrelated_shell_calls(self):
        for name in ("PreToolUse", "PostToolUse"):
            for command, skip in [("pwd", True), ("git status", True),
                                  ("git -C repo commit -m x", False), ("arc commit", False),
                                  ("echo x > target.py", False)]:
                event = dict(tool_name="exec_command", tool_input={"cmd": command}, hook_event_name=name)
                self.assertEqual(checks._unrelated(event), skip)
        self.assertFalse(checks._unrelated(dict(tool_name="Write", hook_event_name="PreToolUse")))
        self.assertFalse(checks._unrelated(dict(hook_event_name="PostModelRequest")))

    def test_one_patch_two_worktrees_from_workspace_and_home(self):
        (self.root / "ruff.toml").write_text("bad =\n")
        for sub in ("a", "b"):
            self.git("init", "--quiet", sub)
        (self.root / "a/.flake8").write_text("[flake8]\nmax-line-length=80\n")
        for cwd, prefix in ((self.root, ""), (self.base, "work/")):
            with patch.dict(os.environ, HOME=str(self.base)):
                text = "\n".join(f"*** Update File: {prefix}{d}/item.py" for d in ("a", "b"))
                event = dict(tool_name="apply_patch", tool_use_id=str(next(self.n)), cwd=str(cwd),
                             tool_input={"patch": text})
                self.assertEqual(self.event("PreToolUse", **event), {})
                for d in ("a", "b"):
                    (self.root / d / "item.py").write_text(f"import os\n# {prefix}\n")
                result = self.event("PostToolUse", **event)["hookSpecificOutput"]["additionalContext"]
                self.assertIn("flake8 unavailable", result)
                self.assertIn("F401", result)
                self.assertIn("a/\n", result)
                self.assertIn("b/\n", result)
                self.assertEqual(self.event("PostToolUse", **event), {})
        self.assertEqual(len(self.calls()), 2)
        with sqlite3.connect(self.data/"lint.sqlite3") as db:
            self.assertEqual(db.execute("SELECT COUNT(DISTINCT turn) FROM events").fetchone()[0], 2)
        db.close()

    def test_real_linked_worktree_has_its_own_index(self):
        self.stage("x = 0\n")
        self.git("commit", "-qm", "base")
        worktree = self.base / "linked"
        self.git("worktree", "add", "--detach", "--quiet", str(worktree), "HEAD")
        self.assertTrue((worktree / ".git").is_file())
        self.assertIn("F401", str(self.edit("target.py", "import os\n", worktree)))
        self.git("-C", str(worktree), "add", "--", "target.py")
        (worktree / "target.py").write_text("x = 0\n")
        self.assertEqual(self.pre(), {})
        self.denied(self.pre(workdir=str(worktree)), "F401")

    def test_automatic_worktrees_do_not_follow_directory_links_or_read_loose_home_files(self):
        (self.root / "link").symlink_to(self.base)
        with patch.dict(os.environ, HOME=str(self.base)):
            self.assertEqual(checks.early_lint.worktrees(None, self.base, ["private.py", "other/loose.py"]), {})
            self.assertEqual(checks.early_lint.worktrees(self.root, self.root,
                             ["link/work/file.py", ".git/test.py", "../work/item.py"]), {})

    def test_edit_with_an_absolute_sibling_target_uses_that_checkout_only(self):
        other = self.base / "other"
        self.git("init", "--quiet", str(other))
        (self.root / "ruff.toml").write_text("bad =\n")
        (other / ".flake8").write_text("[flake8]\nmax-line-length=80\n")
        loose = self.base / "loose.py"
        reply = self.edit(str(other / "target.py"), "import os\n")
        self.assertIn("flake8 unavailable", str(reply))
        self.assertIn("../other/", str(reply))
        self.assertFalse(self.calls())
        self.assertFalse(checks.early_lint.worktrees(self.root, self.root,
                         [str(loose), "../other/target.py", str(self.data / "data.py")]))

    def test_pilot_installation_does_not_override_repository_lint_rules(self):
        private_ruff = self.data / checks.local.PILOT_RUFF
        private_ruff.parent.mkdir(parents=True)
        private_ruff.symlink_to(self.binary)
        self.configure(ruff=str(private_ruff), early=True)
        policy = self.settings.read_bytes()
        self.stage("[flake8]\nmax-line-length=80\n", ".flake8")
        self.stage("import os\n")
        self.denied(self.pre(), "flake8 unavailable")
        self.assertFalse(self.calls())
        self.assertEqual(self.settings.read_bytes(), policy)

    def test_legacy_timing_only_selects_automatic_rules_on_edit_and_commit(self):
        for enabled in (True, False):
            with self.subTest(early=enabled):
                binding = {"projects": {str(self.root): {"early": enabled}}}
                self.settings.write_text(json.dumps(binding))
                policy = self.settings.read_bytes()
                before = len(self.calls())
                reply = self.edit("target.py", "import os\n")
                self.assertEqual("F401" in str(reply), enabled)
                self.assertEqual(len(self.calls()), before + int(enabled))
                self.git("add", "target.py")
                (self.root / "target.py").write_text("value = 1\n")
                self.denied(self.pre(), "F401")
                self.assertEqual(self.calls()[-1], ["target.py", "import os\n"])
                self.assertEqual(self.settings.read_bytes(), policy)

    def test_empty_bindings_do_not_mask_project_rules(self):
        self.stage("[flake8]\nmax-line-length=80\n", ".flake8")
        for binding in ({}, {"linters": {}}):
            with self.subTest(binding=binding):
                self.settings.write_text(json.dumps({"projects": {str(self.root): binding}}))
                (self.root / "target.py").write_text("value = 1\n")
                self.assertIn("flake8 unavailable", str(self.edit("target.py", "import os\n")))
                self.git("add", "target.py")
                self.denied(self.pre(), "flake8 unavailable")
                self.assertFalse(self.calls())

    def test_migration_does_not_accept_malformed_bindings(self):
        for policy in (None, [], {"early": 1}, {"early": 1, "ruff": str(self.data / checks.local.PILOT_RUFF)}):
            self.settings.write_text(json.dumps({"projects": {str(self.root): policy}}))
            with self.assertRaises(checks.local.CheckError):
                checks.local.project_settings(self.root, self.data)

    def test_cache_is_bounded_to_one_snapshot_and_observes_replaced_rules(self):
        import tomllib
        doc = "[tool.ruff]\nline-length=100\n[tool.mypy]\nstrict=true\n[tool.black]\n"
        sources = {f"dir/f{n}.py": b"" for n in range(50)}
        with patch.object(tomllib, "loads", wraps=tomllib.loads) as parse:
            jobs = self.plan({"pyproject.toml": doc.encode()}, sources)
            self.assertEqual({name for name, *_ in jobs}, {"ruff", "mypy", "black"})
            parse.assert_called_once()
            self.plan({"pyproject.toml": b"[tool.isort]\n"}, sources)
            self.assertEqual(parse.call_count, 2)
        self.stage("x = 0\n")
        self.stage("line-length=78\n", "ruff.toml")
        vcs = checks.commit_lint
        with patch.object(vcs, "_git_blobs", wraps=vcs._git_blobs) as batches:
            self.assertEqual(self.pre(), {})
            self.assertEqual([set(c.args[1]) for c in batches.call_args_list], [{"target.py"}, {"ruff.toml"}])
        self.stage("bad =\n", "ruff.toml")
        self.denied(self.pre(), "configuration")

    def test_unsupported_legacy_scope_does_not_silently_run_node(self):
        js = {"pkg/lib.js": b"debugger;"}
        legacy = {"pkg/.eslintrc.json": b'{"rules":{}}'}
        for extra in ({"pkg/.eslintignore": b"*.js"}, {"eslint-suppressions.json": b"{}"},
                      {".eslintrc.json": b"{}"}):
            with self.subTest(extra=extra), self.assertRaises(discovery.Incomplete):
                self.plan(legacy | extra, js)

    def test_subtree_formatting_and_js_detection(self):
        docs = {
            "api/pyproject.toml": b"[tool.black]\n[tool.isort]\n",
            "web/eslint.config.cjs": b"module.exports = [{}]",
            "ts/biome.json": b"{}",
        }
        sources = dict.fromkeys(["api/main.py", "web/lib.js", "ts/app.ts", "src/z.js", "src/z.ts"], b"")
        for early in (True, False):
            jobs = self.plan(docs, sources, early=early)
            self.assertEqual({name: paths for name, _, _, paths in jobs}, {
                "black": ["api/main.py"], "isort": ["api/main.py"], "ruff": ["api/main.py"],
                "eslint": ["web/lib.js"], "biome": ["ts/app.ts"], "node": ["src/z.js"],
            })

    def test_incomplete_check_cannot_hide_a_verified_finding(self):
        self.stage("import os\n")
        self.stage("[tool.mypy]\nstrict=true\n", "pyproject.toml")
        message = self.denied(self.pre(), "F401")
        self.assertIn("mypy unavailable", message)
        self.assertNotIn("No code defect", message)

    def test_excluded_target_does_not_require_a_missing_tool(self):
        self.stage("[flake8]\nexclude=target.py\n", ".flake8")
        self.stage("import os\n")
        self.assertEqual(self.pre(), {})
        self.assertFalse(self.calls())
        self.assertFalse((self.data / "lint.sqlite3").exists())

    def test_changed_program_is_not_a_valid_result(self):
        self.stage("answer = 2\n")
        def replaced(*args, **kwargs):
            self.binary.write_text("changed")
            return [], 0
        with patch.object(checks.local, "run_ruff", side_effect=replaced):
            self.denied(self.pre(), "changed")

    def test_unverified_arc_markers_do_not_activate_native_tools(self):
        other = self.base / "other"
        other.mkdir()
        (other / ".arc").mkdir()
        (other / ".arcadia.root").touch()
        with patch.object(checks.commit_lint, "_arc", return_value=os.fsencode(self.root)), \
                patch.object(discovery, "program", side_effect=AssertionError):
            self.assertIn("Arc index unavailable", str(self.edit("main.go", "package y", other)))
            self.denied(self.pre("arc commit -m arc", workdir=str(other)), "Arc index unavailable")

    def test_no_setup_is_needed_for_both_sides_of_a_partial_commit(self):
        self.assertIn("F401", str(self.edit("target.py", "import os\n")))
        self.git("add", "target.py")
        bad = self.git("write-tree")
        file = self.root / "target.py"
        file.write_text("x = 2\n")
        self.denied(self.pre(), "F401")
        self.assertEqual(self.git("write-tree"), bad)
        self.git("add", "target.py")
        clean = self.git("write-tree")
        file.write_text("import os\n")
        self.assertEqual(self.pre(), {})
        self.assertEqual(self.git("write-tree"), clean)
        self.assertEqual(file.read_text(), "import os\n")
        self.assertEqual(self.calls()[-2:], [["target.py", "import os\n"], ["target.py", "x = 2\n"]])
        self.assertFalse(self.settings.exists())

    def test_routing_is_per_file_and_stage(self):
        configs = {
            "pyproject.toml": b"[tool.ruff]\n[tool.mypy]\nstrict=true\n",
            "src/pyproject.toml": b"[project]\nname='unrelated'\n",
            "src/.flake8": b"[flake8]\nmax-line-length=91\n",
            "src/ruff.toml": b"line-length=100\n",
            "src/.ruff.toml": b"line-length=92\n",
            "src/pyrightconfig.json": b'{"typeCheckingMode":"basic"}',
            "src/package.json": b'{"type":"module"}',
            "package.json": b'{"type":"commonjs"}',
        }
        paths = {p: b"" for p in ("root.py", "src/q.py", "src/pkg/n.py", "src/q.js", "q.js")}
        early = self.plan(configs, paths, early=True)
        self.assertEqual({name for name, *_ in early}, {"ruff", "flake8", "node"})
        self.assertIn(("ruff", "src/.ruff.toml", {"line-length": 92}, ["src/pkg/n.py", "src/q.py"]), early)
        self.assertIn(("node", None, {"module_type": "module"}, ["src/q.js"]), early)
        self.assertIn(("node", None, {"module_type": "commonjs"}, ["q.js"]), early)
        jobs = self.plan(configs, paths)
        self.assertIn(("mypy", "pyproject.toml", {"strict": True}, ["root.py", "src/pkg/n.py", "src/q.py"]), jobs)
        right, = [job for job in jobs if job[0] == "pyright"]
        self.assertEqual((right[1], right[2]["mode"], right[3]),
                         ("src/pyrightconfig.json", "basic", ["src/pkg/n.py", "src/q.py"]))

    def test_arc_formatting_and_python_lint_are_independent(self):
        files = {"module.py": b"import os\n", "a.go": b"", "a.cpp": b""}
        for early in (True, False):
            for rules, tool in [({}, "ruff"), ({"setup.cfg": b"[flake8]\nmax-line-length=80\n"}, "flake8")]:
                jobs = self.plan(rules, files, arc=True, early=early)
                self.assertEqual({name: paths for name, _, _, paths in jobs},
                                 {"ya": sorted(files), tool: ["module.py"]})

    def test_nearest_flake8_alone_and_no_unrequested_fallback(self):
        for config in [".flake8", "setup.cfg", "tox.ini"]:
            jobs = self.plan({config: b"[flake8]\nmax-line-length=82"}, {"a.py": b"unused"})
            ((name, key, options, paths),) = jobs
            self.assertEqual((name, key, options["max_line_length"], paths), ("flake8", config, 82, ["a.py"]))
        self.assertEqual(self.plan({"pyproject.toml": b"[project]\nname='basic'"},
                                   {"app/x.py": b""}), [("ruff", None, {}, ["app/x.py"])])

    def test_mixed_index_honors_staged_rules_and_ignores_untracked_rules(self):
        self.stage("[lint]\nignore=['F401']\n", "ruff.toml").write_text("bad =\n")
        self.stage("import os\n")
        (self.root / ".ruff.toml").write_text("bad =\n")
        seen = []

        def observe(root, settings, files, *, source, timeout):
            seen.append((next(iter(files)), source, settings[1].read_bytes()))
            self.assertNotEqual(root, self.root)
            return [], 0

        with patch.object(checks.local, "run_ruff", side_effect=observe):
            self.assertEqual(self.pre(), {})
        self.assertEqual(seen, [("target.py", b"import os\n", b"[lint]\nignore=['F401']\n")])

    def test_staged_rule_change_while_running_invalidates_preflight(self):
        self.stage("x = 1\n")

        def mutate(*args, **kwargs):
            self.stage("line-length=78\n", ".ruff.toml")
            return [], 0

        with patch.object(checks.local, "run_ruff", side_effect=mutate):
            self.denied(self.pre(), "changed")

    def test_deleted_staged_rule_never_falls_back_to_disk(self):
        self.stage("line-length=88\n", "ruff.toml")
        self.git("commit", "-qm", "base")
        self.git("rm", "--cached", "ruff.toml")
        (self.root / "ruff.toml").write_text("invalid =\n")
        self.stage("import os\n")
        self.denied(self.pre(), "F401")

    def test_extend_inside_project_reads_staged_version_only(self):
        (self.root / "lib").mkdir()
        self.stage("line-length=98\n", "shared.toml").write_text("bad syntax\n")
        self.stage('extend="../shared.toml"\n', "lib/ruff.toml")
        self.stage("x = 2\n", "lib/sample.py")

        def observe(root, settings, files, **kwargs):
            self.assertEqual((root.parent / "shared.toml").read_text(), "line-length=98\n")
            return [], 0

        with patch.object(checks.local, "run_ruff", side_effect=observe):
            self.assertEqual(self.pre(), {})
        self.stage('extend="shared.toml"\n', "shared.toml")
        self.denied(self.pre(), "Recursive")
        self.stage('extend="/private/other.toml"\n', "lib/ruff.toml")
        self.denied(self.pre(), "relative")

    def test_pinned_ruff_reads_extends_from_the_same_snapshot_as_the_source(self):
        config = self.stage('extend="shared.toml"\n', "ruff.toml")
        self.configure(config=str(config))
        shared = self.stage("line-length=79\n", "shared.toml")
        shared.write_text("line-length=120\n")
        self.stage("import os\n").write_text("x = 2\n")
        seen = []

        def observe(cwd, settings, files, *, source, **kwargs):
            self.assertNotEqual(cwd, self.root)
            seen.append(((settings[1].parent / "shared.toml").read_text(), source))
            return [], 0

        with patch.object(checks.local, "run_ruff", side_effect=observe):
            self.assertEqual(self.pre(), {})
            self.assertEqual(self.edit("target.py", "x = 5\n"), {})
        self.assertEqual(seen, [("line-length=79\n", b"import os\n"), ("line-length=120\n", b"x = 5\n")])
        outer = self.base / "outer.toml"
        outer.write_text('extend="other.toml"\n')
        self.configure(config=str(outer))
        self.denied(self.pre(), "external Ruff configuration")

    def test_repo_binary_and_symbolic_config_cannot_be_used(self):
        marker = self.root / "ran"
        exe = self.root / "ruff"
        exe.write_text(f"#!/bin/sh\ntouch {marker}\n")
        exe.chmod(0o700)
        self.stage("import os\n")
        with patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"]):
            self.denied(self.pre(), "F401")
        self.assertFalse(marker.exists())
        (self.root / "ruff.toml").symlink_to(self.base / "not-a-rule")
        self.git("add", "ruff.toml")
        self.denied(self.pre(), "configuration")
        self.assertEqual(len(self.calls()), 1)

    def test_missing_tool_and_bad_config_never_report_success(self):
        self.stage("import os\n")
        self.binary.unlink()
        self.denied(self.pre(), "ruff unavailable")
        self.stage("bad =\n", "pyproject.toml")
        self.denied(self.pre(), "configuration")
        self.assertIn("incomplete", str(self.edit("target.py", "pass\n")))
        with sqlite3.connect(self.data/"lint.sqlite3") as db:
            self.assertEqual(dict(db.execute("SELECT kind, COUNT(*) FROM events GROUP BY kind")),
                             {"CommitLintIncomplete": 2, "EarlyLintIncomplete": 1})
        db.close()

    def test_plain_folder_edit_and_different_repository_do_not_inherit_config(self):
        folder = self.base / "plain"
        folder.mkdir()
        (self.root / "pyproject.toml").write_text("bad =\n")
        self.assertIn("F401", str(self.edit("item.py", "import os\n", folder)))
        self.assertFalse((folder / "local_checks.json").exists())
        self.git("init", "--quiet", str(folder))
        self.assertIn("F401", str(self.edit("new.py", "import os\n", folder)))
        self.assertEqual(len(self.calls()), 2)

    def test_stage_isolation_fresh_plugin_data_and_nothing_in_project(self):
        self.stage("import os\n")
        path = self.base / "fresh" / "plugins" / "data" / "checks"
        event = dict(tool_name="exec_command", tool_use_id="c", session_id="s", turn_id="t",
                     tool_input={"cmd": "git commit -m sample", "workdir": str(self.root)},
                     cwd=str(self.root), hook_event_name="PreToolUse")
        reply = subprocess.check_output(
            [sys.executable, "-I", "-B", str(Path(checks.__file__))],
            input=json.dumps(event), env=dict(os.environ, PLUGIN_DATA=str(path)), text=True)
        self.denied(json.loads(reply), "F401")
        self.assertTrue((path / "lint.sqlite3").is_file())
        self.assertEqual(self.git("status", "--porcelain").decode().splitlines(), ["A  target.py"])


@unittest.skipUnless(os.environ.get("AWC_LINTER_TOOLS"), "set AWC_LINTER_TOOLS for real executables")
class ActualDiscoveryTests(DefaultCase):
    def setUp(self):
        super().setUp()
        tools = Path(os.environ["AWC_LINTER_TOOLS"]).resolve()
        node = Path(os.environ.get("AWC_LINTER_NODE", "/opt/homebrew/bin/node"))
        self.envpath = patch.dict(os.environ, PATH=os.pathsep.join(map(str, [
            tools / "py/bin", tools / "js/node_modules/.bin", node.parent, *os.get_exec_path()])))
        self.envpath.start()
        self.addCleanup(self.envpath.stop)

    def test_unconfigured_baseline_does_not_add_import_order_or_exception_style(self):
        self.stage("import sys\nimport os\n\nprint(sys, os)\n")
        self.assertEqual(self.pre(), {})
        self.stage("[lint]\nselect=['I']\n", "ruff.toml")
        self.denied(self.pre(), "I001")

    def test_real_different_sibling_rules_and_staged_versions(self):
        for name in ("strict", "loose"):
            (self.root / name).mkdir()
            self.stage("import os\n", f"{name}/a.py").write_text("pass\n")
        self.stage("[lint]\nignore=['F401']\n", "loose/.ruff.toml").write_text("[lint]\n")
        self.stage("[lint]\n", "strict/ruff.toml").write_text("[lint]\nignore=['F401']\n")
        message = self.denied(self.pre(), "F401")
        self.assertIn("strict/a.py:1:", message)
        self.assertNotIn("loose/a.py", message)
        self.stage("pass\n", "strict/a.py").write_text("import os\n")
        self.assertEqual(self.pre(), {})

    def test_real_flake8_and_typed_tools(self):
        self.stage("[flake8]\nmax-line-length = 36\n", ".flake8")
        self.stage("[tool.mypy]\nstrict = true\n[tool.pyright]\ntypeCheckingMode = 'strict'\n", "pyproject.toml")
        body = 'a: int = "deliberately wrong type and long message"\n'
        early = str(self.edit("a.py", body))
        self.assertIn("E501", early)
        self.assertNotIn("assignment", early)
        self.git("add", "a.py")
        message = self.denied(self.pre(), "E501")
        self.assertIn("[mypy]", message)
        self.assertIn("[pyright]", message)

    def test_node_respects_staged_package_type(self):
        self.stage('{"type":"module"}', "package.json").write_text('{"type":"commonjs"}')
        self.stage("export const value = 2;\n", "index.js")
        self.assertEqual(self.pre(), {})
        self.stage('{"type":"commonjs"}', "package.json").write_text('{"type":"module"}')
        self.denied(self.pre(), "SyntaxError")

    @unittest.skipUnless(os.environ.get("AWC_JS_TOOLS"), "installed JS lint tools required")
    def test_typescript_biome_pass_does_not_mask_an_unverified_eslint_policy(self):
        commands = Path(os.environ["AWC_JS_TOOLS"]) / "node_modules/.bin"
        self.stage('export default [{files:["**/*.ts"],rules:{"no-debugger":"error"}}];', "eslint.config.js")
        self.stage('{"linter":{"rules":{"suspicious":{"noDebugger":"error"}}}}', "biome.json")
        with patch.dict(os.environ, PATH=str(commands) + os.pathsep + os.environ["PATH"]):
            outcome = str(self.edit("test.ts", "debugger;\n"))
            self.assertIn("noDebugger", outcome)
            self.assertIn("ESLint for TypeScript", outcome)
            self.git("add", "test.ts")
            self.assertIn("noDebugger", self.denied(self.pre(), "ESLint for TypeScript"))
            self.stage("export const value = 2;\n", "test.ts")
            self.assertIn("incomplete", self.denied(self.pre(), "ESLint for TypeScript"))

    @unittest.skipUnless(os.environ.get("AWC_JS_TOOLS"), "installed JS lint tools required")
    def test_real_js_mixed_git_index_and_independent_subtrees(self):
        commands = Path(os.environ["AWC_JS_TOOLS"]) / "node_modules/.bin"
        with patch.dict(os.environ, PATH=str(commands) + os.pathsep + os.environ["PATH"]):
            for name in ("js", "ts"):
                (self.root / name).mkdir()
            js = 'export default [{rules: {"no-debugger": "error"}}];'
            ts = '{"linter":{"rules":{"suspicious":{"noDebugger":"error"}}}}'
            self.stage(js, "js/eslint.config.mjs")
            self.stage(ts, "ts/biome.jsonc")
            for path, code in (("js/lib.js", "no-debugger"), ("ts/lib.ts", "noDebugger")):
                self.assertIn(code, str(self.edit(path, "debugger;\n")))
                self.git("add", path)
                (self.root / path).write_text("export const value = 1;\n")
            (self.root / "js/eslint.config.mjs").write_text("throw 1;")
            (self.root / "ts/biome.jsonc").write_text("{}")
            message = self.denied(self.pre(), "js/lib.js:1:1: [eslint] no-debugger")
            self.assertIn("ts/lib.ts:1:1: [biome] lint/suspicious/noDebugger", message)
            self.git("add", "js/lib.js", "ts/lib.ts")
            for path in ("js/lib.js", "ts/lib.ts"):
                (self.root / path).write_text("debugger;\n")
            self.assertEqual(self.pre(), {})

    @unittest.skipUnless(os.environ.get("AWC_FORMAT_TOOLS"), "installed Black and isort required")
    def test_real_formatters_apply_subtree_settings_to_the_index(self):
        commands = Path(os.environ["AWC_FORMAT_TOOLS"]) / "bin"
        with patch.dict(os.environ, PATH=str(commands) + os.pathsep + os.environ["PATH"]):
            (self.root / "src").mkdir()
            self.stage("[tool.black]\n[tool.isort]\n", "src/pyproject.toml").write_text("")
            self.stage("import sys\nimport os\n\nprint( os,sys )\n", "src/lib.py").write_text(
                "import os\nimport sys\n\nprint(os, sys)\n")
            message = self.denied(self.pre(), "src/lib.py:1:1: [black]")
            self.assertIn("src/lib.py:1:1: [isort]", message)
            self.git("add", "src/lib.py")
            (self.root / "src/lib.py").write_text("import sys\nimport os\n")
            self.assertEqual(self.pre(), {})
