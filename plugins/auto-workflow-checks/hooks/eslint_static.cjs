"use strict";

const fs = require("node:fs");
const { createRequire } = require("node:module");
const path = require("node:path");

const flatKeys = new Set(["name", "basePath", "files", "ignores", "languageOptions", "linterOptions", "rules", "settings"]);
const legacyKeys = new Set(["root", "rules", "globals", "parserOptions", "noInlineConfig", "reportUnusedDisableDirectives"]);
const unsafeKeys = new Set(["__proto__", "constructor", "prototype"]);
const parserKeys = new Set(["ecmaVersion", "sourceType", "ecmaFeatures"]);

function assert(condition) {
    if (!condition) {
        throw new Error("unsupported configuration");
    }
}

function literal(node, depth = 0) {
    assert(node && depth < 50);
    if (node.type === "Literal") {
        const value = node.value;
        assert(value === null || typeof value === "boolean" || typeof value === "string" || Number.isFinite(value));
        return value;
    }
    if (node.type === "UnaryExpression" && node.operator === "-" && node.argument.type === "Literal") {
        assert(Number.isFinite(node.argument.value));
        return -node.argument.value;
    }
    if (node.type === "ArrayExpression") {
        return node.elements.map(element => literal(element, depth + 1));
    }
    assert(node.type === "ObjectExpression");
    const entries = new Map();
    for (const property of node.properties) {
        assert(property.type === "Property" && !property.computed && !property.method && property.kind === "init");
        const key = property.key.type === "Identifier" ? property.key.name : String(literal(property.key, depth + 1));
        assert(!unsafeKeys.has(key) && !entries.has(key));
        entries.set(key, literal(property.value, depth + 1));
    }
    return Object.fromEntries(entries);
}

function readStatic(espree, source, legacy) {
    const ast = espree.parse(source, { ecmaVersion: "latest", sourceType: "module" });
    const statements = ast.body.filter(node => node.directive !== "use strict");
    const last = statements.pop();
    assert(last);
    if (last.type === "ExportDefaultDeclaration") {
        if (!legacy && statements.length === 1 && statements[0].type === "ImportDeclaration") {
            const imported = statements[0];
            const declaration = last.declaration;
            assert(imported.source.value === "eslint/config" && imported.specifiers.length === 1);
            const binding = imported.specifiers[0];
            assert(binding.type === "ImportSpecifier" && binding.imported.name === "defineConfig");
            assert(declaration.type === "CallExpression" && !declaration.optional
                && declaration.callee.type === "Identifier" && declaration.callee.name === binding.local.name);
            // defineConfig flattens arrays. Its helper never runs in this process.
            return declaration.arguments.map(argument => literal(argument)).flat(Infinity);
        }
        assert(statements.length === 0);
        return literal(last.declaration);
    }
    assert(statements.length === 0 && last.type === "ExpressionStatement");
    const assignment = last.expression;
    assert(assignment.type === "AssignmentExpression" && assignment.operator === "="
        && assignment.left.type === "MemberExpression" && !assignment.left.computed
        && assignment.left.object.type === "Identifier" && assignment.left.object.name === "module"
        && assignment.left.property.name === "exports");
    return literal(assignment.right);
}

function isObject(value) {
    return value !== null && typeof value === "object" && !Array.isArray(value);
}

function validateKeys(value, allowed) {
    assert(isObject(value) && Object.keys(value).every(key => allowed.has(key)));
}

function validateData(value, depth = 0) {
    assert(depth < 50);
    if (value !== null && typeof value === "object") {
        for (const [key, nested] of Object.entries(value)) {
            assert(!unsafeKeys.has(key));
            validateData(nested, depth + 1);
        }
    }
}

function configuration(espree, options) {
    const data = Object.hasOwn(options, "syntax")
        ? readStatic(espree, options.syntax, options.legacy)
        : options.config;
    validateData(data);
    if (options.legacy) {
        validateKeys(data, legacyKeys);
        assert(data.root === undefined || data.root === true);
        const parserOptions = data.parserOptions ?? {};
        validateKeys(parserOptions, parserKeys);
        const { ecmaVersion = 5, sourceType = "script", ...parserFeatures } = parserOptions;
        assert(sourceType === "script" || sourceType === "module");
        return [{
            files: ["**/*.js", "**/*.mjs", "**/*.cjs", "**/*.jsx"],
            languageOptions: { ecmaVersion, sourceType, globals: data.globals ?? {}, parserOptions: parserFeatures },
            linterOptions: {
                noInlineConfig: data.noInlineConfig ?? false,
                reportUnusedDisableDirectives: data.reportUnusedDisableDirectives ?? false,
            },
            rules: data.rules ?? {},
        }];
    }
    const entries = Array.isArray(data) ? data : [data];
    for (const entry of entries) {
        validateKeys(entry, flatKeys);
        if (Object.hasOwn(entry, "basePath")) {
            const base = entry.basePath;
            assert(typeof base === "string" && !base.startsWith("/") && !base.includes("\\")
                && !base.includes("\x00") && !base.split("/").includes(".."));
        }
        if (Object.hasOwn(entry, "languageOptions")) {
            const language = entry.languageOptions;
            validateKeys(language, new Set(["ecmaVersion", "sourceType", "globals", "parserOptions"]));
            if (Object.hasOwn(language, "parserOptions")) {
                validateKeys(language.parserOptions, parserKeys);
            }
        }
    }
    return entries;
}

async function main() {
    const [, , executable, request] = process.argv;
    let eslint;
    let espree;
    try {
        const requireInstalled = createRequire(executable);
        const packageRoot = path.resolve(path.dirname(executable), "..");
        assert(requireInstalled.resolve("eslint").startsWith(packageRoot + path.sep));
        eslint = requireInstalled("eslint");
        espree = requireInstalled("espree");
        assert(typeof eslint.ESLint === "function" && typeof espree.parse === "function");
    } catch {
        process.stdout.write("unavailable");
        return 2;
    }
    try {
        const { options, paths } = JSON.parse(fs.readFileSync(request, "utf8"));
        const cwd = path.join(process.cwd(), "source");
        const engine = new eslint.ESLint({
            cwd,
            overrideConfigFile: true,
            overrideConfig: configuration(espree, options),
            warnIgnored: false,
        });
        const output = [];
        for (const filename of paths) {
            const text = fs.readFileSync(path.join(cwd, filename), "utf8");
            const results = await engine.lintText(text, { filePath: filename });
            for (const result of results) {
                output.push({ path: filename, messages: result.messages.filter(message => message.severity === 2) });
            }
        }
        process.stdout.write(JSON.stringify(output));
        return 0;
    } catch {
        process.stdout.write("unsupported");
        return 2;
    }
}

main().then(status => { process.exitCode = status; });
