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

Open a fresh Codex session and review the three commands in `/hooks`.
Each uses `python3 -I -B "$PLUGIN_ROOT/hooks/checks.py"`. The hook requires
Python 3.11+ for TOML discovery on a Unix-like system. Install the relevant
lint executables once on the host. Checks never installs them during a hook.
Use the private data directory Codex provides in `PLUGIN_DATA`. The usual
location for this marketplace is
`~/.codex/plugins/data/auto-workflow-checks-auto-workflow-local/`.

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
| No matching Python linter | Isolated Ruff defaults | Same |
| No JS linter for `.js`, `.mjs` or `.cjs` | Node syntax check using the nearest package type | Same |
| Arc Python, Go and supported C/C++ paths | Native `ya style` | Same, with index bytes |

Arc uses native formatting in place of separate Black and isort runs.
Python lint is independent of formatting. Ruff remains the fallback when
there is no project Ruff or Flake8 policy. Without VCS there
is only post-edit feedback. Unsupported file types do not generate clean receipts.

### Tools and trust

The hook looks for installed tools under `PLUGIN_DATA/tools/bin`, the legacy
private Ruff installation, and absolute PATH entries outside the project.
The automatic path skips binaries in project checkouts. Use trusted host
installations, including Flake8 extensions. Node is needed for npm Pyright,
ESLint and the npm Biome wrapper. Arc requires an installed Arc client and
native ya. A symlinked Arcadia launcher can identify an existing native ya
cache entry. Checks does not run the checkout's launcher, install dependencies
or run npm scripts. A missing selected program names the missing tool in the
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
  Entries containing only `early: true` and the private
  `tools/ruff-0.14.10/bin/ruff` installation use automatic mode too. Other
  explicit entries in `local_checks.json` retain their existing policy.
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
  the formatter returns zero. The installed ya tool cache is reused. On
  macOS the formatter runs under an additional policy blocking direct IP
  traffic and direct writes to the shared tool cache. Other systems do not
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
```

For the optional installed-tool suites, `AWC_LINTER_TOOLS` points to a directory
containing `py/bin/{ruff,flake8,mypy}` and `js/node_modules/.bin/pyright`.
`AWC_JS_TOOLS` contains `node_modules/.bin/{eslint,biome}`. `AWC_FORMAT_TOOLS`
contains `bin/{black,isort}`. For Node outside Homebrew set `AWC_LINTER_NODE`
and `AWC_JS_NODE` to its absolute path. These variables are for tests only.
