import os
import tempfile
import time
import unittest
from pathlib import Path

from test_commit_lint import checks

import js_lint


class JavaScriptConfigurationTests(unittest.TestCase):
    def test_selects_eslint_package_section(self):
        self.assertIsNone(js_lint.parse("eslint", "package.json", b'{"type": "module"}'))
        options = js_lint.parse("eslint", "package.json", b'{"eslintConfig": {"rules": {"semi": "error"}}}')
        self.assertEqual(options, {"legacy": True, "config": {"rules": {"semi": "error"}}})

    def test_parses_biome_jsonc(self):
        options = js_lint.parse("biome", "biome.jsonc", b'''{
            "$schema": "https://biomejs.dev/schemas/2.6.11/schema.json",
            // Includes and negations retain their native semantics.
            "files": {"includes": ["**", "!**/generated/**",],},
        }''')
        self.assertEqual(options["files"]["includes"], ["**", "!**/generated/**"])

    def test_rejects_requires_external_context(self):
        examples = [
            ("eslint", ".eslintrc.json", b'{"extends":"eslint-config-external"}'),
            ("eslint", "package.json", b'{"eslintConfig":{"parser":"./custom.cjs"}}'),
            ("eslint", ".eslintrc.yaml", b"rules: {}"),
            ("eslint", ".eslintrc.json", b'{"root": false}'),
            ("biome", "biome.json", b'{"extends":["../biome.json"]}'),
            ("biome", "biome.jsonc", b'{"overrides":[{"plugins":["outside.grit"]}]}'),
            ("biome", "biome.json", b'{"vcs":{"enabled":true,"root":"../"}}'),
            ("biome", "biome.json", b'{"files":{"includes":["!../out/**"]}}'),
            ("biome", "biome.json", b'{"tailwind":{"stylesheet":"/some/file.css"}}'),
            ("biome", "biome.json", b'{"linter":{"domains":{"types":"all"}}}'),
            ("biome", "biome.json", b'{"linter":{"rules":{"nursery":{"noFloatingPromises":"error"}}}}'),
        ]
        for tool, filename, content in examples:
            with self.subTest(filename=filename, content=content), self.assertRaises(ValueError):
                js_lint.parse(tool, filename, content)

    def test_missing_tool_is_an_incomplete_check(self):
        with tempfile.TemporaryDirectory() as working:
            with self.assertRaisesRegex(checks.local.CheckError, "eslint executable is unavailable"):
                js_lint.check(
                    Path(working), "eslint", "/no/tool/eslint", "/no/tool/node", {},
                    {"sample.js": b"debugger;"}, deadline=time.monotonic() + 2,
                )

    def test_detects_node_based_biome_launcher(self):
        with tempfile.TemporaryDirectory() as working:
            executable = Path(working) / "biome"
            executable.write_bytes(b"#!/usr/bin/env node\n")
            self.assertTrue(js_lint.needs_node("biome", str(executable)))
            executable.write_bytes(b"\x7fELF\x00")
            self.assertFalse(js_lint.needs_node("biome", str(executable)))
            self.assertTrue(js_lint.needs_node("eslint", "/any/path"))


@unittest.skipUnless(os.environ.get("AWC_JS_TOOLS"), "set AWC_JS_TOOLS for real executables")
class InstalledJavaScriptLinterTests(unittest.TestCase):
    def setUp(self):
        self.working = tempfile.TemporaryDirectory()
        self.addCleanup(self.working.cleanup)
        self.root = Path(self.working.name)
        self.binaries = Path(os.environ["AWC_JS_TOOLS"]) / "node_modules" / ".bin"
        self.node = os.environ.get("AWC_JS_NODE", "/opt/homebrew/bin/node")

    def check(self, tool, filename, content, sources):
        return js_lint.check(
            self.root, tool, str(self.binaries / tool), self.node,
            js_lint.parse(tool, filename, content), sources, deadline=time.monotonic() + 12,
        )

    def test_eslint_flat_rules_apply_to_captured_bytes_and_native_globs(self):
        (self.root / "sample.js").write_text("export const result = 1;\n")
        (self.root / "eslint.config.js").write_text("throw new Error('worktree config loaded');\n")
        raw = b"""
            import { defineConfig } from "eslint/config";
            export default defineConfig([
                { ignores: ["**/generated/**"] },
                {
                    files: ["**/*.js"],
                    languageOptions: {globals: {known: "readonly"}},
                    rules: {"no-debugger": "error", "no-unused-vars": "warn", "no-undef": "error"},
                },
                {files: ["**/*.test.js"], rules: {"no-debugger": "off"}},
            ]);
        """
        findings = self.check("eslint", "eslint.config.mjs", raw, {
            "sample.js": b"const unused = known;\ndebugger;\n",
            "generated/output.js": b"debugger;",
            "sample.test.js": b"debugger;",
        })
        self.assertEqual(findings, ["sample.js:2:1: [eslint] no-debugger Unexpected 'debugger' statement."])

    def test_eslint_legacy_core_rule_and_syntax(self):
        raw = b'{"root": true, "parserOptions": {"ecmaVersion": 2020}, "rules": {"no-debugger": "error"}}'
        findings = self.check("eslint", ".eslintrc.json", raw, {
            "legacy.js": b"const result = x?.y;\ndebugger;",
            "broken.js": b"const answer = ;",
        })
        self.assertEqual(len(findings), 2)
        self.assertIn("broken.js:1:16: [eslint] parse", findings[0])
        self.assertIn("legacy.js:2:1: [eslint] no-debugger", findings[1])

    def test_eslint_does_not_evaluate_project_config(self):
        marker = self.root / "config-executed"
        code = f'require("node:fs").writeFileSync({str(marker)!r}, "executed");'
        for raw in [
            code.encode() + b'module.exports = [{rules: {"no-debugger": "error"}}];',
            b'import rules from "./rules.mjs"; export default [{rules}];',
            b'export default [{rules: {["no-debugger"]: "error"}}];',
            b'export default [{languageOptions: {parser: {parse: "not bundled"}}}];',
            b'export default [{rules: {"some-unknown-rule": "error"}}];',
            b'export default [{rules: Object.assign({}, {"no-debugger": "error"})}];',
        ]:
            with self.subTest(config=raw), self.assertRaisesRegex(checks.local.CheckError, "unsupported"):
                self.check("eslint", "eslint.config.cjs", raw, {"sample.js": b"debugger;"})
        self.assertFalse(marker.exists())

    def test_eslint_commonjs_loads_its_parser_from_the_external_installation(self):
        parser = self.root / "node_modules" / "espree" / "index.js"
        parser.parent.mkdir(parents=True)
        marker = self.root / "workspace-parser-loaded"
        parser.write_text(f"require('node:fs').writeFileSync({str(marker)!r}, 'loaded');")
        raw = b'''"use strict"; module.exports = [{rules: {"no-debugger": "error"}}];'''
        findings = self.check("eslint", "eslint.config.cjs", raw, {"sample.js": b"debugger;"})
        self.assertIn("sample.js:1:1: [eslint] no-debugger", findings[0])
        self.assertFalse(marker.exists())

    def test_biome_filters_files_overrides_and_warnings(self):
        (self.root / "biome.json").write_text('{"linter": {"enabled": false}}')
        (self.root / "main.ts").write_text("export const clean = true;\n")
        raw = b'''{
            // The adapter gets this snapshot rather than the working configuration.
            "files": {"includes": ["**", "!**/ignored/**"]},
            "linter": {"rules": {"suspicious": {"noDebugger": "error"}}},
            "overrides": [{"includes": ["**/*.test.ts"],
                "linter": {"rules": {"suspicious": {"noDebugger": "off"}}}}],
        }'''
        findings = self.check("biome", "biome.jsonc", raw, {
            "main.ts": b"const unused: boolean = true;\ndebugger;\n",
            "main.test.ts": b"debugger;\n",
            "ignored/example.ts": b"debugger;\n",
        })
        self.assertEqual(len(findings), 1)
        self.assertIn("main.ts:2:1: [biome] lint/suspicious/noDebugger", findings[0])

    def test_biome_differentiates_invalid_rules_and_skipped_over_limit(self):
        for raw, message in [
            (b'{"linter":{"rules":{"suspicious":{"noSuchRule":"error"}}}}', "configuration"),
            (b'{"files":{"maxSize":2}}', "incomplete diagnostics"),
        ]:
            with self.subTest(config=raw), self.assertRaisesRegex(checks.local.CheckError, message):
                self.check("biome", "biome.json", raw, {"main.ts": b"debugger;\n"})


if __name__ == "__main__":
    unittest.main()
