# Auto Workflow Checks

Checks is an optional Codex add-on for early feedback and staged lint. It works
alongside either planning edition. It has no prompt handler. It never writes
source files, stages fixes, runs a project test command or publishes changes.

## Installation

Choose a reviewed revision of this marketplace containing Checks. See the
[installation instructions](README.md) for the marketplace and the two
planning editions. With the marketplace registered, run

```sh
codex plugin add auto-workflow-checks@auto-workflow-local
```

Use Python 3.11.4+ with `venv` and `ensurepip` on macOS or Linux. Review the
four Checks entries in `/hooks`. Each selects `python3` from Homebrew or
standard system directories and runs `-I -B "$PLUGIN_ROOT/hooks/checks.py"`.
This keeps project virtual environments out of hook startup. Start a new session after
trusting them. Native `plugin add` installs the package. The first trusted
`SessionStart` prepares missing tools before the first model request. After
upgrading the marketplace and reinstalling Checks, review any changed hooks
and start a new session. No per-project setup is needed.

For a local checkout, the following command installs or updates the plugin
and prepares the tools immediately. Run it at the root of the reviewed
checkout. It leaves hook trust to the user and refuses to replace a different
marketplace registration, including a pinned Git source.

```sh
python3 -I -B install_checks.py
```

### What activation installs

Checks uses the private `managed` directory under the Codex-provided
`PLUGIN_DATA`, usually
`~/.codex/plugins/data/auto-workflow-checks-auto-workflow-local/`.
It reuses a complete host tool family. If any member is missing it prepares
the whole family privately to keep the runtime and dependencies together.

- Python includes Ruff, Flake8, mypy, Black and isort. Installation uses
  hash-locked wheels from PyPI, with no source builds.
- JavaScript includes a checksum-verified Node distribution from nodejs.org
  and locked Pyright, ESLint and Biome packages from registry.npmjs.org.
  npm lifecycle scripts are disabled. The bundled Node download supports
  x64 and arm64 macOS and glibc Linux.
- Arc requires an existing Arc client, working mount and installed native
  `ya`. On a recognized Arc installation, Checks asks that client for the
  matching Ruff, Black, yoimports, clang-format and strictfmt resources.
  This uses `ya tool --print-path` in an empty temporary root and a private
  standalone cache, independent of the shared cache service.

Activation needs network access to the relevant package sources on a cold
start or when dependencies change. It uses no project install commands,
modifies no global tools and does not change the working tree. Concurrent
sessions share a setup lock. A new set becomes active only after validation.
Older generations remain available to in-flight checks. Subsequent sessions
reuse matching sets and repair missing executables. Failed setup reports
the affected family and retries on a later startup or resume. An unavailable
required check stops the commit. Neither editing a file nor committing it
triggers package installation.

## Automatic selection

No project list or Checks configuration is needed. The hook starts at each
named file, checks known filenames in its ancestors, and stops at the nearest
Git worktree (including linked ones), Arc mount or plain project directory.
Different tools can inherit rules from different directories. A nested
`pyproject.toml` without a matching table does not mask an outer table.
The hook never walks an entire repository or the home directory. From HOME
only an explicitly named nested worktree or command working directory is eligible.

| Project evidence | After an edit | Before a plain staged commit |
| --- | --- | --- |
| `.ruff.toml`, `ruff.toml` or `[tool.ruff]` | Ruff | Ruff |
| `[flake8]` in `setup.cfg`, `tox.ini` or `.flake8` | Flake8 | Flake8 |
| `mypy.ini`, `.mypy.ini`, `[tool.mypy]` or `[mypy]` in `setup.cfg` | — | mypy |
| `pyrightconfig.json` or `[tool.pyright]` | — | Pyright |
| `[tool.black]`, `.isort.cfg` or `[tool.isort]` | Black or isort in check mode | Same |
| Static ESLint config, legacy JSON or `eslintConfig` | ESLint for JS/JSX | Same |
| `biome.json` or `biome.jsonc` | Biome lint for JS/JSX/TS/TSX | Same |
| No matching Python linter | Isolated Ruff with E4, E7, E9 and F | Same |
| No JS linter for `.js`, `.mjs` or `.cjs` | Node syntax check using the nearest package type | Same |
| Arc Python, Go and supported C/C++ paths | Native `ya style` | Same, with index bytes |

Arc uses native formatting in place of separate Black and isort runs.
Python lint is independent of formatting. Ruff remains the fallback when
there is no project Ruff or Flake8 policy. Without VCS there
is only post-edit feedback. Unsupported file types do not generate clean receipts.

### Tools and trust

The hook uses one matching managed generation per family throughout a check.
With no managed generation it looks under `PLUGIN_DATA/tools/bin`, the legacy
private Ruff installation, and absolute PATH entries outside the project.
Arc formatting always requires its private generation. A stale dependency lock
or an incomplete update cannot grant a clean result using older tools.
The automatic path skips binaries in project checkouts. Git installations
of Homebrew, pyenv and nvm can also provide host tools. For pyenv and nvm,
use the actual versioned bin directories under `~/.pyenv/versions`
and `~/.nvm/versions/node`. Checks accepts standard release paths and the
supported npm launchers. It skips manager shims and nested checkouts.
Use trusted host installations, including Flake8 extensions. Node is needed for npm Pyright,
ESLint and the npm Biome wrapper. Arc requires an installed Arc client and
native ya. A symlinked Arcadia launcher can identify an existing native ya
cache entry. Checks never executes the checkout's launcher or installs project
dependencies. A missing selected program names the missing tool in the
diagnostic. It does not silently substitute different rules.

- The adapters use a declarative subset. Flake8 supports code selection,
  ignores, filters and line limits. The type checkers handle common strictness,
  version, path and diagnostic settings on selected files and built-in stubs.
  They do not model the entire dependency graph. The default type target is
  Python 3.11. Ruff accepts in-project relative `extend` chains. Black and isort
  check captured sources, so package detection is limited to that snapshot.
- ESLint uses the parser in the installed package to extract literal data from
  supported JS/ESM/CommonJS configurations. The project JS is never evaluated.
  Dynamic imports, custom parsers/plugins, legacy cascades, auxiliary ignore
  or suppression files, TypeScript/YAML config syntax and project-aware Biome
  rules can require a full project check. Unsupported detected settings yield
  an incomplete check. A TypeScript file with ESLint settings reports an
  incomplete ESLint check because the adapter cannot run project parsers.
  The Biome adapter checks TypeScript independently when configured.
- The hook caches directory choices, parsed settings and executable identities
  within one invocation. It rechecks the input and rules before reporting
  success. No cache of project contents or approvals crosses hook invocations.
  Limits include 2 MiB of configuration, 128 files and 8 MiB per isolated
  adapter batch. A real project CI run is still useful.
- Upgrading from 0.1.2 requires no new file. Unlisted projects now participate.
  Empty project entries, entries with only `early: true` and empty linter
  maps use automatic discovery. With no tool selection, `early: false` disables edit feedback
  only. Staged checks still use project rules. The 0.1.2 pilot binding
  (`early: true` plus the private `tools/ruff-0.14.10/bin/ruff` path)
  also switches to automatic discovery. Other explicit tool selections
  in `local_checks.json` retain their existing policy.
  Pinned Ruff files inside a worktree and their relative `extend` chains
  come from the same snapshot as the code, even when missing on disk.
  An explicitly pinned file outside the project must be self-contained.
  Keep plugin data private and outside the worktrees.

## What happens in Codex

- `PreToolUse` records fingerprints before a supported edit. `PostToolUse`
  pairs the return with that edit and reports findings on changed files.
  Named edits can span nested worktrees and explicitly named absolute paths
  in sibling checkouts. Shell feedback is limited to direct
  `printf` and `echo` redirections with one literal target. Ambiguous writes
  receive no early feedback. The hook never scans the whole change set
  to guess what a shell command edited.
- Stage the intended changes separately. Use a plain `git commit -m "Fix rounding"`
  or `arc commit -m "Fix rounding"`. Even the first shell call gets a fresh
  preflight. Keep the Git and Arc clients on absolute search paths outside
  the checkout. Git reads local staged blob IDs via `git cat-file --batch`
  with lazy fetching and transports disabled. Git also reads configuration
  blobs from the index. Unstaged configuration edits cannot change the result.
  Arc supplies names via `arc diff --cached --name-status --json`. Checks
  asks `arc ls-files --cached` about the exact candidate rule paths, then
  reads both rules and sources via `arc show :path`. It rechecks these bytes
  and the index listing before returning.
- The native formatter runs in a private temporary tree with a temporary
  home, a copy of the supported style defaults, the relevant ancestor files
  and a limited set of style options from `ya.conf`. It receives the captured
  source over stdin. Checks compares the result byte for byte even when
  the formatter returns zero. Checks uses the prepared native cache. On
  macOS the formatter runs under an additional policy blocking direct IP
  traffic and direct writes to the selected tool cache. Other systems do not
  get this macOS policy. The native Arc client and its filesystem still
  require the usual working mount and may use their own caches and network.
- Checks inspects each selected file in full. An existing violation outside
  the edited lines can also block a commit. Review the diagnostics before
  staging a fix.
- A finding blocks the command and reports the file, line, rule and suggested
  action. Fix and restage the affected files before retrying. Tool failures,
  invalid configuration, timeouts and unstable or unreadable indexes also stop
  the commit. Resolve the reported environment or index problem first.
- Desktop can supply scoped HTTP transport settings via `GIT_CONFIG_COUNT`.
  Checks recognizes only the scoped credential helper, useHttpPath, proactiveAuth
  and followRedirects options. It strips inherited Git settings from preflight
  subprocesses. Incomplete pairs, unknown options, explicit index or worktree
  overrides and inline configuration still stop the commit.
- Recognized ambiguous commands, such as a combined stage and commit,
  `--amend`, `-a`, alternate indexes and path selection, are refused in
  detected worktrees. The staging limit is 16 MiB and the preflight has an
  18-second subprocess budget within the 30-second hook timeout.

Checks relies on Codex delivering supported tool events. It installs no VCS
hooks. Aliases, indirect scripts, other terminals and changes made after the
preflight are outside its guarantees. A clean candidate leaves the original
command and native permissions intact. Only the VCS can confirm a commit.

## Local observations

`lint.sqlite3` stores hashed session and turn identifiers, timestamps and
outcomes for early and staged checks. Temporary edit records contain hashes,
expire after a day and are consumed once. The next edit removes expired
records. The event counters have no automatic retention limit.
Concurrent sessions share no approvals
or mutable task state. Editing the same physical files or index concurrently
can still change their contents.

`PostModelRequest` records available model and token counts in recognized
projects. Cached input is a subset of input. Duplicate deliveries count once.
Missing or conflicting observations cannot support complete totals or a billing
estimate. No prompt, command, source, path, diagnostic text or tool output is
stored. The add-on sends no telemetry. To inspect counts locally, open the
database read-only in SQLite and run

```sql
SELECT kind, COUNT(*) FROM events GROUP BY kind;
```

## Verification

Run the following from the repository root. The optional CLI check uses a
temporary profile, a scripted provider and a local Git fixture.

```sh
python3 -B build.py --check
python3 -B -m unittest discover -s tests -v
python3 -B tests/native_lint_smoke.py --ruff /absolute/path/to/ruff
python3 -B tests/native_lint_smoke.py --install-tools
```

The last command exercises online setup with no preinstalled linters or
Node on the temporary user's PATH. The `--ruff` smoke is offline and leaves
the activation hook untrusted.

For the optional installed-tool suites, `AWC_LINTER_TOOLS` points to a directory
containing `py/bin/{ruff,flake8,mypy}` and `js/node_modules/.bin/pyright`.
`AWC_JS_TOOLS` contains `node_modules/.bin/{eslint,biome}`. `AWC_FORMAT_TOOLS`
contains `bin/{black,isort}`. For Node outside Homebrew set `AWC_LINTER_NODE`
and `AWC_JS_NODE` to its absolute path. These variables are for tests only.
