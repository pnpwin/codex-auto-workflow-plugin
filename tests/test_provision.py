"""Offline installation, update and isolation tests. No package manager or network."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import io
import importlib.util
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from test_commit_lint import checks
import provision


class ToolSetupTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.base = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.root, self.data = self.base / "workspace", self.base / "profile"
        self.root.mkdir()
        (self.root / ".git").mkdir()
        self.managed = self.data / "managed"
        self.created = []
        self.autopath = self.base / "host"
        self.autopath.mkdir()
        stack.enter_context(patch.dict(os.environ, PATH=str(self.autopath), PLUGIN_DATA=str(self.data)))
        self.commands = stack.enter_context(patch.object(provision, "_run"))
        for group in provision.GROUPS:
            stack.enter_context(patch.object(provision, "_" + group, self.fake_install(group)))

    @staticmethod
    def binaries(bin_dir, names):
        bin_dir.mkdir(parents=True, exist_ok=True)
        for name in names:
            binary = bin_dir / name
            binary.write_bytes(b"fixture")
            binary.chmod(0o700)

    def fake_install(self, group):
        def install(directory, private, deadline):
            self.created.append(group)
            self.binaries(directory / "bin", provision.GROUPS[group])
        return install

    def start(self, source="startup"):
        return checks.main({"hook_event_name": "SessionStart", "cwd": str(self.root), "source": source})

    def test_activation_prepares_missing_family_once_and_never_touches_host(self):
        self.binaries(self.autopath, provision.GROUPS["javascript"])
        self.assertEqual(self.start(), {})
        self.assertEqual(self.created, ["python"])
        self.assertEqual(self.commands.call_count, len(provision.GROUPS["python"]))
        before = os.readlink(self.managed / "python")
        self.assertEqual(self.start("resume"), {})
        self.assertEqual(os.readlink(self.managed / "python"), before)
        self.assertFalse((self.data / "local_checks.json").exists())
        self.assertEqual(self.created, ["python"])
        self.assertEqual(checks.discovery.program("node", self.root, self.data), str(self.autopath / "node"))
        self.assertTrue(Path(checks.discovery.program("mypy", self.root, self.data)).is_relative_to(self.data))

    def test_no_download_for_complete_host_or_unrelated_events(self):
        for names in provision.GROUPS.values():
            self.binaries(self.autopath, names)
        self.assertEqual(self.start(), {})
        with patch.object(provision, "ensure", side_effect=AssertionError):
            for source in ("compact", "fork", "clear"):
                self.assertEqual(self.start(source), {})
            for event in ("PreToolUse", "PostToolUse", "PostModelRequest"):
                checks.main({"hook_event_name": event, "cwd": str(self.root), "tool_name": "Write",
                             "tool_input": {"path": "example.py"}})
        self.assertEqual(self.created, [])

    def test_git_installed_pyenv_and_nvm_supply_tools_without_download(self):
        home = self.base / "home"
        python = home / ".pyenv/versions/3.14.4/bin"
        node = home / ".nvm/versions/node/v24.15.0/bin"
        for manager in (".pyenv", ".nvm"):
            (home / manager / ".git").mkdir(parents=True)
        self.binaries(python, provision.GROUPS["python"])
        self.binaries(node, ["node"])
        for name, script in (("pyright", "pyright/index.js"), ("eslint", "eslint/bin/eslint.js"),
                             ("biome", "@biomejs/biome/bin/biome")):
            target = node.parent / "lib/node_modules" / script
            self.binaries(target.parent, [target.name])
            (node / name).symlink_to(os.path.relpath(target, node))
        with patch.dict(os.environ, HOME=str(home), PATH=os.pathsep.join(map(str, (python, node)))):
            self.assertEqual(self.start(), {})
            self.assertEqual(self.created, [])
            for name in ("black", "isort", "node", "pyright", "eslint", "biome"):
                with self.subTest(name=name):
                    self.assertTrue(checks.discovery.program(name, self.root, self.data))
            self.assertEqual(checks.local.ruff_settings(self.root, {"ruff": str(python / "ruff")}),
                             (python / "ruff", None))
            checks.local.linters.identity(self.root, {"linters": {
                "mypy": {"executable": str(python / "mypy")},
                "pyright": {"executable": str((node / "pyright").resolve()), "node": str(node / "node")},
            }})

    def test_manager_exception_is_scoped_to_trusted_versioned_tools(self):
        home = self.base / "home"
        manager = home / ".pyenv"
        (manager / ".git").mkdir(parents=True)
        real = manager / "versions/3.14.4/bin"
        self.binaries(real, ["black", "git", "arc", "ya"])
        with patch.dict(os.environ, HOME=str(home)):
            self.assertTrue(checks.local.installed_tool(real / "black", self.root, lint_tool="black"))
            for directory in (manager / "shims", manager / "plugins/versions/3.14.4/bin",
                              home / "other/.pyenv/versions/3.14.4/bin"):
                self.binaries(directory, ["black"])
                if not directory.is_relative_to(manager):
                    (home / "other/.pyenv/.git").mkdir()
                self.assertFalse(checks.local.installed_tool(directory / "black", self.root, lint_tool="black"))
            for name in ("git", "arc", "ya", "codex"):
                (self.autopath / name).symlink_to(real / "black")
                self.assertFalse(checks.local.installed_tool(self.autopath / name, self.root))
            for name in ("git", "arc", "ya"):
                self.assertFalse(checks.local.installed_tool(real / name, self.root))
            self.assertFalse(checks.local.installed_tool(real / "black", manager, lint_tool="black"))
            sibling = self.base / "sibling"
            self.binaries(sibling, ["isort"])
            (real / "isort").symlink_to(sibling / "isort")
            self.assertFalse(checks.local.installed_tool(real / "isort", self.root, lint_tool="isort"))
            (sibling / ".git").mkdir()
            self.assertFalse(checks.local.installed_tool(real / "isort", self.root, lint_tool="isort"))
            real.parent.chmod(0o777)
            self.assertFalse(checks.local.installed_tool(real / "black", self.root, lint_tool="black"))
            real.parent.chmod(0o700)
            (real.parent / ".git").mkdir()
            self.assertFalse(checks.local.installed_tool(real / "black", self.root, lint_tool="black"))

    def test_nvm_requires_the_matching_git_release_and_npm_script(self):
        manager = self.base / "home/.nvm"
        release = manager / "versions/node/v24.15.0"
        self.binaries(release / "bin", ["node"])
        (manager / ".arc").mkdir()
        (manager / ".arcadia.root").touch()
        with patch.dict(os.environ, HOME=str(manager.parent)):
            self.assertFalse(checks.local.installed_tool(release / "bin/node", self.root, lint_tool="node"))
            (manager / ".git").mkdir()
            entry = release / "bin/pyright"
            for target in (release.parent / "v22.1.1/lib/node_modules/pyright/index.js",
                           release / "lib/node_modules/eslint/bin/eslint.js"):
                self.binaries(target.parent, [target.name])
                entry.symlink_to(target)
                self.assertFalse(checks.local.installed_tool(entry, self.root, lint_tool="pyright"))
                entry.unlink()

    def test_parallel_sessions_publish_one_complete_installation(self):
        barrier = threading.Barrier(4)

        def activate(_):
            barrier.wait(timeout=10)
            return self.start()

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(activate, range(4))), [{}] * 4)
        self.assertCountEqual(self.created, provision.GROUPS)
        self.assertEqual(len(list(self.managed.iterdir())), 4)

    def test_incomplete_update_leaves_old_generation_available_until_retry(self):
        self.assertEqual(self.start(), {})
        current = self.managed / "python"
        original = current.resolve()
        locks = self.base / "locks"
        locks.mkdir()
        for name in provision.LOCKFILE.values():
            (locks / name).write_bytes((provision.LOCKS / name).read_bytes())
        with (locks / "requirements.txt").open("a") as out:
            out.write("\n# new lock\n")
        with patch.object(provision, "LOCKS", locks):
            self.commands.side_effect = OSError("private failure marker")
            result = self.start()
            self.assertEqual(set(result), {"systemMessage"})
            self.assertIn("python", result["systemMessage"])
            self.assertNotIn("private", result["systemMessage"])
            self.assertEqual(current.resolve(), original)
            with self.assertRaisesRegex(checks.discovery.Incomplete, "setup incomplete"):
                checks.discovery.program("ruff", self.root, self.data)
            self.assertEqual(len(list(self.managed.iterdir())), 4)
            self.commands.side_effect = None
            self.assertEqual(self.start(), {})
            self.assertNotEqual(current.resolve(), original)
        self.assertEqual(self.created.count("javascript"), 1)
        self.assertTrue((original / "bin/ruff").is_file())

    def test_deleted_binary_triggers_repair_outside_the_lint_path(self):
        self.assertEqual(self.start(), {})
        (self.managed / "python/bin/mypy").unlink()
        with self.assertRaises(checks.discovery.Incomplete):
            checks.discovery.program("mypy", self.root, self.data)
        self.assertEqual(self.start(), {})
        self.assertEqual(self.created.count("python"), 2)
        self.assertTrue((self.managed / "python/bin/mypy").is_file())

    def test_removed_generation_is_rebuilt_on_startup_only(self):
        self.assertEqual(self.start(), {})
        current = self.managed / "javascript"
        original = current.resolve()
        shutil.rmtree(original)
        with self.assertRaisesRegex(checks.discovery.Incomplete, "setup incomplete"):
            checks.discovery.program("node", self.root, self.data)
        self.assertEqual(self.start(), {})
        self.assertNotEqual(current.resolve(), original)
        self.assertEqual(self.created.count("javascript"), 2)
        self.assertEqual(self.created.count("python"), 1)

    def test_native_client_prepares_its_resources_and_repairs_them_privately(self):
        import arc_style
        ya = self.base / "native"
        ya.write_bytes(b"fixture")
        requested = []

        def native(label, args, cwd, deadline, env):
            name = args[-1]
            self.assertEqual(args[-4:-1], ["tool", "--disable-fastpath", "--print-path"])
            self.assertFalse(cwd.is_relative_to(self.root))
            self.assertIn("tools_cache = false", (cwd / "ya.conf").read_text())
            self.assertNotIn("YA_TOKEN", env)
            self.assertNotIn("PYTHONPATH", env)
            cache = Path(env["YA_CACHE_DIR_TOOLS"])
            self.assertTrue(cache.is_relative_to(self.managed))
            target = cache / "v3" / name / "bin"
            self.binaries(target, [name])
            (target.parent / "INSTALLED").write_bytes(b"2")
            requested.append(name)
            return 0, str(target / name).encode(), b""

        with patch.object(provision, "_native_client", return_value=str(ya)), \
                patch.object(provision.local.linters, "bounded_process", side_effect=native), \
                patch.dict(os.environ, YA_TOKEN="marker"):
            self.assertEqual(self.start(), {})
            cache = provision.arc_cache(self.data, str(ya))
            self.assertEqual(self.start("resume"), {})
            self.assertEqual(requested, list(arc_style.FORMATTERS))
            (cache / "bin/black").resolve().unlink()
            with self.assertRaises(checks.local.CheckError):
                provision.arc_cache(self.data, str(ya))
            self.assertEqual(self.start(), {})
            self.assertNotEqual(cache, provision.arc_cache(self.data, str(ya)))
            marker = self.managed / "arc/v3/ruff/INSTALLED"
            marker.write_bytes(b"1")
            with self.assertRaises(checks.local.CheckError):
                provision.arc_cache(self.data, str(ya))
            marker.unlink()
            with self.assertRaises(checks.local.CheckError):
                provision.arc_cache(self.data, str(ya))
            self.assertEqual(self.start(), {})
            ya.write_bytes(b"updated-native")
            self.assertEqual(self.start(), {})
            self.assertEqual(requested, list(arc_style.FORMATTERS) * 4)

    def test_foreign_arc_tool_is_never_chmodded_or_activated(self):
        ya = self.base / "native"
        ya.write_bytes(b"fixture")
        program = self.root / "ruff"
        program.write_bytes(b"fixture")
        program.chmod(0o755)
        with patch.object(provision, "_native_client", return_value=str(ya)), \
                patch.object(provision.local.linters, "bounded_process",
                             return_value=(0, str(program).encode(), b"")):
            self.assertIn("arc", self.start()["systemMessage"])
        self.assertEqual(program.stat().st_mode & 0o777, 0o755)
        self.assertFalse((self.managed / "arc").exists())
        self.assertTrue((self.managed / "python/bin/mypy").is_file())

    def test_rejects_managed_link_into_project_and_foreign_pointer(self):
        self.data.mkdir(mode=0o700)
        self.managed.symlink_to(self.root)
        self.assertIn("systemMessage", self.start())
        self.managed.unlink()
        self.managed.mkdir(mode=0o700)
        (self.managed / "python").symlink_to(self.root)
        self.assertIn("systemMessage", self.start())
        with self.assertRaisesRegex(checks.discovery.Incomplete, "setup incomplete"):
            checks.discovery.program("ruff", self.root, self.data)
        self.assertEqual(self.created, [])
        self.assertEqual(list(self.root.iterdir()), [self.root / ".git"])

    def test_single_check_pins_its_runtime_across_a_concurrent_refresh(self):
        self.assertEqual(self.start(), {})
        tools = checks.discovery.Tools(self.root, self.data)
        eslint = Path(tools("eslint"))
        # A missing, unrelated member triggers a new generation during this check.
        (self.managed / "javascript/bin/biome").unlink()
        self.assertEqual(self.start(), {})
        node = Path(tools("node"))
        self.assertEqual(node.parent, eslint.parent)
        self.assertNotEqual(node.parent, (self.managed / "javascript/bin").resolve())
        tools.verify()

    def test_absent_arc_setup_does_not_run_on_a_shared_cache(self):
        import arc_style
        job = checks.discovery.Job("ya", None, {}, {"example.go": b"package sample\n"})
        tools = checks.discovery.Tools(self.root, self.data)
        with patch.object(arc_style, "resolve", return_value=str(__file__)), \
                patch.object(arc_style, "check", side_effect=AssertionError):
            with self.assertRaisesRegex(checks.discovery.Incomplete, "Arc formatter setup"):
                checks.discovery._execute(self.root, tools, None, job, time.monotonic() + 1)

    def test_plain_project_cannot_contain_new_or_existing_profile(self):
        directory = self.base / "plain"
        nested = directory / "src"
        nested.mkdir(parents=True)
        (directory / "pyproject.toml").write_text("[tool.mypy]\n")
        for data in (nested / "data", directory / "other"):
            with self.subTest(data=data), self.assertRaises(ValueError):
                checks.prepare_data(data, nested)
            self.assertFalse(data.exists())
            data.mkdir(mode=0o700)
            with self.assertRaises(ValueError):
                checks.prepare_data(data, nested)
            self.assertFalse(list(data.iterdir()))

    def test_first_activation_at_home_allows_standard_and_custom_profiles(self):
        home = self.base / "home"
        home.mkdir()
        for folder in (".codex", "other"):
            profile = home / folder
            data = profile / "plugins/data/checks"
            with patch.dict(os.environ, HOME=str(home), CODEX_HOME=str(profile), PLUGIN_DATA=str(data)):
                self.assertEqual(checks.main({"hook_event_name": "SessionStart", "cwd": str(home)}), {})
            self.assertTrue((data / "managed/python/bin/mypy").is_file())

    def test_nested_plain_project_does_not_count_sibling_venv_as_host(self):
        project = self.base / "plain"
        nested = project / "src"
        nested.mkdir(parents=True)
        (project / "pyproject.toml").write_text("[tool.ruff]\n")
        runtime = project / ".venv/bin"
        for names in provision.GROUPS.values():
            self.binaries(runtime, names)
        with patch.dict(os.environ, PATH=str(runtime)):
            self.assertEqual(checks.main({"hook_event_name": "SessionStart", "cwd": str(nested)}), {})
        self.assertCountEqual(self.created, provision.GROUPS)

    def test_rejects_workspace_and_skips_path_executables_from_a_checkout(self):
        with patch.dict(os.environ, PLUGIN_DATA=str(self.root / "profile")):
            self.assertIn("systemMessage", self.start())
        self.assertFalse((self.root / "profile").exists())
        for names in provision.GROUPS.values():
            self.binaries(self.root, names)
        with patch.dict(os.environ, PATH=str(self.root)):
            self.assertEqual(self.start(), {})
        self.assertCountEqual(self.created, provision.GROUPS)


class InstallerContractTests(unittest.TestCase):
    def test_rejects_checkout_profile_before_contacting_cli(self):
        script = Path(__file__).resolve().parents[1] / "install_checks.py"
        spec = importlib.util.spec_from_file_location("installer", script)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        with tempfile.TemporaryDirectory() as temp, patch.object(installer, "codex") as call:
            root = Path(temp).resolve() / "repo"
            root.mkdir()
            other = root.parent / "profile"
            other.mkdir()
            (other / "plugins").symlink_to(root)
            for home in (root / "inside", other):
                with patch.object(installer, "ROOT", root), patch.dict(os.environ, CODEX_HOME=str(home)), \
                        self.assertRaisesRegex(SystemExit, "separate Codex profile"):
                    installer.install()
            call.assert_not_called()
            self.assertEqual(list(root.iterdir()), [])
        home = script.parent / "valid"
        with patch.dict(os.environ, CODEX_HOME="relative"), \
                patch.object(installer.shutil, "which", return_value=str(script)), \
                patch.object(checks.local, "installed_tool", return_value=True), \
                patch.object(installer.subprocess, "check_output", return_value=b"{}") as cli:
            installer.codex(home, "marketplace", "list")
        self.assertEqual(cli.call_args.kwargs["env"]["CODEX_HOME"], str(home))

    def test_locks_use_known_artifacts(self):
        packages = json.loads((provision.LOCKS / "package-lock.json").read_bytes())["packages"]
        for key, package in packages.items():
            if key:
                self.assertTrue(package["resolved"].startswith("https://registry.npmjs.org/"))
                self.assertRegex(package["integrity"], r"^sha512-[A-Za-z0-9+/]+=*$")
        pinned = (provision.LOCKS / "requirements.txt").read_text().replace("\\\n", " ")
        for requirement in pinned.splitlines():
            self.assertRegex(requirement, r"^[A-Za-z0-9_.-]+==[0-9.]+ .*--hash=sha256:[0-9a-f]{64}")
        self.assertTrue(all(name + "==" in pinned for name in provision.GROUPS["python"]))

    def test_inherited_settings_are_not_forwarded_to_installers(self):
        with tempfile.TemporaryDirectory() as work:
            private = Path(work)
            with patch.dict(os.environ, PIP_INDEX_URL="private", NODE_OPTIONS="private", NPM_TOKEN="private"), \
                    patch.object(provision.local.linters, "bounded_process", return_value=(0, b"", b"")) as run:
                provision._run(["test"], private, private, time.monotonic() + 1)
            env = run.call_args.args[4]
            self.assertNotIn("private", env.values())
            self.assertEqual(env["HOME"], work)
            self.assertEqual(env["PIP_CONFIG_FILE"], os.devnull)

    def test_bad_node_checksum_prevents_extraction(self):
        stream = io.BytesIO(b"unexpected response")
        stream.url = f"https://nodejs.org/dist/{provision.NODE}/node-{provision.NODE}-linux-x64.tar.xz"
        with tempfile.TemporaryDirectory() as work, patch.object(provision, "_platform", return_value="linux-x64"), \
                patch("urllib.request.urlopen", return_value=stream), patch("tarfile.open") as extract:
            with self.assertRaisesRegex(checks.local.CheckError, "checksum"):
                provision._node(Path(work), Path(work), time.monotonic() + 5)
            extract.assert_not_called()
