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
Python 3.10+ on a Unix-like system. Linter executables are installed separately.
Use the private data directory Codex provides in `PLUGIN_DATA`. The usual
location for this marketplace is
`~/.codex/plugins/data/auto-workflow-checks-auto-workflow-local/`.

## Configure trusted projects

Create `local_checks.json` in the data directory. Use canonical absolute
paths. List each Git worktree separately. For Arc use the exact mount
printed by `arc root`. Keep the directory outside all selected projects,
owned by your account and private (0700 for the directory, 0600 for the file).
An absent configuration or an unlisted project enables no checks or collection.

```json
{
  "projects": {
    "/work/python": {
      "early": true,
      "ruff": "/opt/quality/bin/ruff",
      "config": "/opt/quality/ruff.toml",
      "linters": {
        "flake8": {"executable": "/opt/quality/bin/flake8", "max_line_length": 100},
        "mypy": {"executable": "/opt/quality/bin/mypy", "strict": true}
      }
    },
    "/work/arc": {
      "early": false,
      "linters": {
        "pyright": {"executable": "/opt/quality/node_modules/.bin/pyright", "node": "/opt/quality/bin/node"},
        "node": {"executable": "/opt/quality/bin/node", "module_type": "module"}
      }
    }
  }
}
```

Select tools that match your project's requirements. Use trusted installations
outside the checkout, including any installed Flake8 extensions. The hook
never infers executable commands from repository files. A project can use any
subset. Use project-wide `early: false` for commit checks only. Each entry
in `linters` can also override its own `early` default.

| Selection | Inputs | Default after edit | Supported options |
| --- | --- | --- | --- |
| `ruff` | .py, .pyi, .pyw, .ipynb | yes | Optional self-contained absolute `config`. Omit for isolated defaults. |
| `linters.flake8` | .py, .pyi, .pyw | yes | `max_line_length` from 1 to 1000 |
| `linters.mypy` | .py, .pyi | no | `strict` boolean, `python_version` |
| `linters.pyright` | .py, .pyi | no | npm Pyright, absolute `node`, `mode` off/basic/standard/strict, `python_version` |
| `linters.node` | .js, .cjs, .mjs | yes | Syntax only. `module_type` auto/module/commonjs for .js |

Ruff takes bytes on stdin with the source filename, fixes and cache disabled.
If using a project-local Ruff configuration, select its canonical path, keep
it self-contained and ensure it matches the index. The other tools run on
selected copies in a temporary directory. They have a limit of 128 files and
8 MiB per batch. The Python type checkers default to Python 3.11. Their
import analysis is limited to the selected inputs and built-in stubs. Keep
the full project checks in CI. Node checks syntax and does not infer nested
package scopes.

## What happens in Codex

- `PreToolUse` records fingerprints before a supported edit. `PostToolUse`
  pairs the return with that edit and reports findings on changed files.
  Named edits work in Git and Arc. Shell feedback is limited to direct
  `printf` and `echo` redirections with one literal target. Ambiguous writes
  receive no early feedback. The hook never scans the whole change set
  to guess what a shell command edited.
- Stage the intended changes separately. Use a plain `git commit -m "Fix rounding"`
  or `arc commit -m "Fix rounding"`. Even the first shell call gets a fresh
  preflight. Keep the Git and Arc clients on absolute search paths outside
  the checkout. Git reads local staged blob IDs via `git cat-file --batch`
  with lazy fetching and transports disabled. Arc
  supplies names via `arc diff --cached --name-status --json` and content via
  `arc show :path`. The hook checks for changes to the candidate before returning.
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
  configured projects. The staging limit is 16 MiB and the preflight has an
  18-second subprocess budget within the 30-second hook timeout.

Checks relies on Codex delivering supported tool events. It installs no VCS
hooks. Aliases, indirect scripts, other terminals and changes made after the
preflight are outside its guarantees. A clean candidate leaves the original
command and native permissions intact. Only the VCS can confirm a commit.

## Local observations

`lint.sqlite3` stores hashed session and turn identifiers, timestamps and
outcomes for early and staged checks. Temporary edit records contain hashes,
expire after a day and are consumed once. Concurrent sessions share no approvals
or mutable task state. Editing the same physical files or index concurrently
can still change their contents.

`PostModelRequest` records available model and token counts for configured
scopes. Cached input is a subset of input. Duplicate deliveries count once.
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
