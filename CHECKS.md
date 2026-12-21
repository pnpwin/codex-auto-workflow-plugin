# Auto Workflow Checks

[Design and acceptance criteria](https://github.com/pnpwin/codex-auto-workflow-plugin/issues/1) · [Comparison harness](benchmark/README.md)

Checks is an optional local add-on. Install it with **one** planning edition.
Checks leaves TODOs, Goals and model selection to Codex and the planning
edition. The main Codex agent invokes the native workers. A hook alone
cannot perform a model review. For a lightweight setup, skip the review
roles and use [local feedback](#local-feedback-alongside-goals).

## Try this checkout

Use Python 3.10+ and a Codex client with named roles, trusted command hooks, persistent
session metadata and native multi-agent V2. From the marketplace root in a
disposable profile, run the following commands. Substitute `auto-workflow`
for `auto-workflow-goals` to use the checklist edition.

```sh
python3 -B build.py --check
codex plugin marketplace add .
codex plugin add auto-workflow-goals@auto-workflow-local
codex plugin add auto-workflow-checks@auto-workflow-local
```

For an existing Git marketplace, check the selected ref and package contents.
An old pinned ref such as `v0.4.0` does not contain Checks. Install from
one source only. Before trusting the eight Checks handlers via `/hooks`,
review the Python code, the external tool paths and the configuration below.
For a scoped rollout, set `unlisted` to `"off"` before enabling the hooks.
Start a fresh local session after installation and verify hook delivery.

### Load the four experimental roles

The Checks package includes exactly four standalone TOML files in
`plugins/auto-workflow-checks/.codex/agents/`. Review them, then project
them into `.codex/agents/` of a trusted disposable project. Preserve any
existing files and resolve name conflicts explicitly. Installing the plugin
alone does not register these project roles. The test runner can instead
supply each reviewed file through the per-session `agents.<name>.config_file`
and `agents.<name>.description` options. Neither method requires a model
in the role definition. A model set in the file would override the explicit
spawn choice. See [custom subagents](https://learn.chatgpt.com/docs/agent-configuration/subagents)
and the [configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference).

Open a fresh session in the intended project. In `/hooks`, inspect the
installed commands, paths and trust status. Review the two planning hooks
and all eight Checks registrations. A missing, changed or untrusted handler
means the workflow cannot be assumed to run. No model selection, credentials
or persistent profile changes are needed for the scripted tests below.

## Use the local chat

In reviewed mode the main agent receives scope and routing guidance.
Paired edit events start tracking after a real change. This covers
`apply_patch`, named write tools and simple shell writes such as redirection.
Passive shell reads and an unrelated edit seen at Stop do not activate a
discussion. For a different editor or script, select the route up front
or explicitly dispatch the named critic after implementation.
The first named architect or critic dispatch can also start tracking.
Conversation alone does not start a review loop. For a reproducible start,
use an exact first line followed by the request, for example

```text
Checks: short
Correct the rounding in total.py. Add a failing case and verify the fix.
```

| First line | Scope |
| --- | --- |
| `Checks: short` | Main agent implements directly, then obtains both reviews. |
| `Checks: long` | Architect identifies dependencies. Main agent dispatches independent workers, waits and integrates their results before review. |
| `Checks: text report.md` | Review a single nonempty regular file in the current directory, including outside Git. Extensions are .md, .txt and .rst. No push or CI. |
| `Checks: off` | Skip Checks for this request. This grants no additional permissions. |

Direct instructions, project scope and applicable profile and AGENTS.md
rules govern delegation, role, model and reasoning effort. Inherit choices
when unspecified. Report unavailable choices and uncertainty instead of
substituting silently. If independent delegation is disallowed, do not claim
that Checks approved the task. Planning and discussion do not authorize edits.

## What counts as approval

1. Establish criteria, run the required project tests and supply results,
   including exit codes, to the reviewers. Configured fast diagnostics must
   also pass. The artifact is fingerprinted again at review and completion.
2. Use fresh native `spawn_agent` calls with unique task names. Set
   `agent_type` to `awc_architect` (dependencies and risks), `awc_worker`
   (implementation), `awc_critic` or `awc_verifier`. Put the original goal,
   criteria, scope and evidence into a normal assignment message. Follow the
   applicable routing rules for explicit `model` and `reasoning_effort`
   values. Use `fork_turns=none` for a fresh context. Wait for each required
   stage. Independent workers may run concurrently. A completed worker
   contributes only to its own architectural plan. It never approves the
   artifact. A new plan requires fresh implementation work. If the named roles
   are unavailable, report the missing capability and withhold approval.
3. The critic checks the approach, consequences and objective. Return
   `defect` for a local correction or `approach` to go back to architecture,
   with an example. Group material failures against the original criteria
   in one pass. Optional polish cannot block acceptance. After a defect,
   a recognized test suite must pass on the corrected version before the
   next critique. A fresh reviewer may still identify a distinct error.
   Repeating the same rejection after whitespace normalization, or
   returning to the same rejected file tree, stops the cycle without
   approval. This is exact evidence matching, not semantic deduplication.
4. Only after critic approval can a separate verifier compare the artifact
   with the criteria, tool calls, results and test status. For text, verify
   claims, numbers and sources. A verifier may return `defect`, `missing`
   or `blocked`. Both review roles are read-only. Their final message is
   one JSON object. Use a nonempty string or a list of nonempty strings
   for `evidence`. Report unresolved questions with `missing`. An approval
   with open gaps cannot pass.

   ```json
   {"role":"critic","verdict":"approve","evidence":"The rounding now occurs once after summing all items. The two half-cent cases meet the stated rule."}
   ```

5. On `missing`, gather relevant additional evidence through a supported
   shell call with a confirmed zero exit code. When the client supplies
   only stdout, a literal `cat FILE` can confirm that file's contents if
   the complete output matches the current snapshot byte for byte. This
   cannot establish a test exit code. Supply the output and observation ID to a fresh
   verifier on the same version. Its approval must include that ID in the
   `observation` field. The model judges relevance. New output alone does
   not confer approval. If evidence cannot be obtained, explain the gap
   and stop without approval. Repeated findings without progress or a
   repeated stop at the same state terminate the loop. Numeric retry and
   spending budgets remain open.
6. Artifact changes expire both approvals. A new task has its own lifecycle.
   A parent message, test result or CI status cannot substitute for either
   native verdict. Incomplete or unrecognized receipts do not count.

`PreToolUse` registers intended roles, checks supported sends and runs the
[commit preflight](#lint-before-a-commit) when Ruff is configured.
`PostToolUse` confirms native dispatch and groups changed files for checks.
`SubagentStart` and `SubagentStop` bind the actual agent, version and result.
`UserPromptSubmit` scopes the task. `Stop` checks completion and requests
further work when progress remains possible. `Interrupt` invalidates the
active task. `PostModelRequest` records available attempt metrics.

## Test results and file evidence

The parent runs authorized tests in the normal shell sandbox. Hooks never
run project tests or install dependencies. Use the exact suggested command
from the project root when appropriate. For an explicit unittest selection,
add the following project entry to `$PLUGIN_DATA/local_checks.json`. Merge
any existing Ruff settings into that entry. Each module is the stem of a
regular top-level Python test file under `tests/`. No shell fragments are
accepted.

```json
{"projects":{"/absolute/project":{"unittest_modules":["test_api","test_scheduler"]}}}
```

A configured selection is required before review. Only the matching runner
can confirm it. Changing that selection requires a new task. A separate
failure of a broader suite still has to be resolved. Discovery from the
repository root (`unittest-root`), discovery under `tests/` and selected
test modules have separate receipts. A passing run in one scope cannot
clear a failure in another, even after an edit. Without a selection,
Checks suggests unittest discovery for Python tests, pytest for a recognized
configuration, or the Node test runner for top-level `tests/*.test.js`.
An unrelated Python file does not establish a Python test suite. For mixed
or unrecognized layouts, follow the project's own instructions. A hint
does not replace additional checks required by the project.

Run the suite in the foreground with a long enough wait for the command
to complete. Keep writable test scratch and dependencies outside the
reviewed tree. A session handle leaves a command pending. If the final
event is unavailable, wait for the process to finish and start a fresh task.

The runner waits for its child and emits a bounded JSON record with the
test exit, counters, diagnostic category, scope and output digest. No raw
output enters the journal. `shell_exit` is unknown for stdout-only clients.
Native status fields for exact recognized commands record a process exit
but cannot supply a passing runner receipt on their own.

| Outcome | Meaning and next step |
| --- | --- |
| `passed` | A completed, nonempty run has positive coverage and no reported failures or skips. |
| `empty` | Discovery ran no tests. Check the selection even when the exit code is zero. |
| `environment` | The runtime, pytest or a confirmed external dependency is missing. Restore the environment and rerun. |
| `defect` | A test reported a failure. Compare against the base to establish whether the change caused it. |
| `inconclusive` | Evidence is partial, ambiguous or incomplete. Obtain a fresh result before approval. |

Dependency detection is intentionally narrow. It recognizes an unavailable
`yaml` import when PyYAML is declared and the recorded failures agree.
Permission errors alone cannot distinguish a bad path from a sandbox rule.
An unrelated assertion failure still counts. Only a new passing result on
the correct scope and version can resolve a failing suite.

Overlapping calls are paired by task, turn, actor, ID and command. A group
waits for all returns. A failure or an unknown result takes priority over
a concurrent pass. Editing invalidates prior evidence and keeps outstanding
returns pending. In addition to these checks, the reviewers must judge
coverage, relevance and the correctness of the solution.

Reviewers receive the bound version, available tests, final Ruff status and
counts of changes since the task began. Null means unknown. For source
evidence use one literal `cat relative/path` per call in sequence. The hook
compares the returned bytes with the reviewed manifest and provides the
digest and file change status. Discovery alone cannot confirm a file. A
partial read needs a matching read of that same file. An interrupted read
requires a fresh reviewer. The hook checks the current version again on
completion. A denial is a reason to request obtainable evidence. During
`missing`, repeating an already presented successful suite on this generation
adds no evidence. The verifier judges whether a new observation addresses
the gap.

## Hook delivery

If a file disappears or the Git file list changes during inspection,
Checks retries a complete snapshot once. Persistent motion and opaque
nested repositories produce `workspace-changing` and `nested-worktree`.
The shell return stays paired. Reading an inaccessible or moving named
document also expires approvals. A missing or changed Git root requires
a fresh task, even if the original directory later returns.
Incomplete snapshots invalidate approvals and
withhold review until a stable, complete snapshot is available. The plugin
never deletes or silently excludes unexpected files. Unexpected errors
report fixed diagnostic codes without exception text, commands or paths.

For active shell calls `shell_calls` separates entry, decision and a matching
return. A refusal requires no return. A matching event alone cannot establish
execution success. An unmatched shell result withholds approval. The ledger
uses hashes for identities and call fingerprints. The active text task still
needs the supplied basename to reopen only that file. Keep the local data
directory private.

The client can cancel a sibling invocation before the plugin starts. Such
an event is invisible to the plugin alone. Evaluate coverage with a separate
observer and distinguish an unobserved entry, an interrupted invocation, a
denial and a missing result. Report incomplete coverage even if both reviewers
approve. See the [Codex hook limitations](https://learn.chatgpt.com/docs/hooks).

## Local checks and version scope

Open a Git worktree or one of its subdirectories. The snapshot covers
the whole worktree, including file modes, contents,
symlink destinations, nonignored untracked files and divergent staged content.
It rejects conflicts, submodules and incomplete reads. It reads the tree
on disk, so large repositories can exceed the hook timeout. Filters and line
ending conversion can keep a worktree conservatively dirty. Ignored files
are outside this scope. For text mode the named document is the artifact.
The hook opens that immediate child directly and never lists the directory.
The document basename is kept in active task state and cleared on completion
or replacement. Text reviewers can use only `cat`, `head`, `tail` and `wc` on
the exact named file. Use a single basename with ASCII letters, digits,
dots, underscores, plus or minus signs. A leading minus sign, whitespace
and path separators are invalid. Missing or conflicting child identity
cannot widen that scope.

## Concurrent sessions

The canonical starting directory, native session and initial turn distinguish
tasks. Use separate native sessions for simultaneous independent requests.
One session in one directory has one active task. A later direct prompt
supersedes it. Never reuse a native task name in the same session and scope.
The client does not supply enough metadata to recover a missing launch or
to order previously unseen prompts from the same chat. A start must follow
its dispatch intent. Spawn confirmation may arrive after the child's stop.
Repeated or stale receipts do not provide new evidence.

Processes share one SQLite database. A POSIX byte-range lock serializes
one session and directory. Git and Ruff work runs outside the SQLite write
transaction. This implementation targets macOS and Linux on local storage.
The plugin does not isolate files on disk. Two worktrees have separate
file snapshots. Two tasks in one tree or sharing a document must recheck
after a physical change. Invalidation occurs on the next relevant hook,
including completion and the send preflight. There is no background watcher.

Use the following commands after rebuilding. Choose a new output file.
The process matrix supplies synthetic events to the packaged hooks. The
parallel native test runs five Codex processes with a scripted loopback
provider in a disposable profile. Neither test sends code or uses model
credentials.

```sh
python3 -B tests/checks_isolation_matrix.py --out isolation-run.json
python3 -B tests/native_checks_parallel.py
```

## Project lint selection

Choose the tools required by each project in the add-on’s trusted
`PLUGIN_DATA/local_checks.json`. Keep the data directory outside the
worktree and every configured project, including non-Git parents of nested
checkouts. Checks refuses to open its journal for overlapping paths, unreadable
JSON or an invalid projects map. Repair such configuration outside the hook.
An explicit one-turn opt-out still works for an invalid `unlisted` option.
There is no global linter list. Set `"unlisted": "off"` to skip automatic review and metric
collection for ordinary prompts outside configured roots. Omit the option
or use `"required"` to retain the original review workflow there.
An explicit reviewed route still takes precedence. The hook records an
opt-out marker for the turn so that prior approvals cannot be reused.
A package manifest, a CI file or a repository script cannot opt a
project in, install a binary or supply a command line.

Use absolute canonical roots. For Arc use the exact mount returned by
`arc root`. Install the selected versions in a trusted, external location.
For example, the following configuration uses a lightweight workflow for
a Python project and a separate, commit-only configuration for Arc.

```json
{
  "unlisted": "off",
  "projects": {
    "/work/python": {
      "review": "off",
      "early": true,
      "prompt_guidance": false,
      "ruff": "/opt/quality/bin/ruff",
      "config": "/opt/quality/example-ruff.toml",
      "linters": {
        "flake8": {"executable": "/opt/quality/bin/flake8", "max_line_length": 100},
        "mypy": {"executable": "/opt/quality/bin/mypy", "strict": true, "python_version": "3.11"}
      }
    },
    "/work/arc": {
      "review": "off",
      "early": false,
      "linters": {
        "pyright": {
          "executable": "/opt/quality/node_modules/.bin/pyright",
          "node": "/opt/quality/bin/node",
          "mode": "basic"
        },
        "node": {"executable": "/opt/quality/bin/node", "module_type": "module"}
      }
    }
  }
}
```

Choose only the tools your checks require. Running overlapping Python
linters can duplicate feedback. No installer or extra project dependency is
required for the hook itself.

| Selection | Inputs | Default after edit | Supported options |
| --- | --- | --- | --- |
| `ruff` | .py, .pyi, .pyw, .ipynb | yes | Optional self-contained absolute `config`. Omit for isolated defaults. |
| `linters.flake8` | .py, .pyi, .pyw | yes | `max_line_length` from 1 to 1000 |
| `linters.mypy` | .py, .pyi | no | `strict` boolean, `python_version` |
| `linters.pyright` | .py, .pyi | no | npm Pyright, absolute `node`, `mode` off/basic/standard/strict, `python_version` |
| `linters.node` | .js, .cjs, .mjs | yes | Syntax only. `module_type` auto/module/commonjs for .js |

Each entry inside `linters` accepts a boolean `early` override. The
project-wide `early: false` disables the early pass for all tools. It has
no effect on the staged check or the final review pass. The type checkers
target Python 3.11 by default. Override with a version supported by the
installed tool. The example shows two distinct projects to illustrate
selection. Each new Git worktree or Arc mount needs its own entry.

### Local feedback alongside Goals

* The default `review` is `required`. Existing Ruff-only configurations keep
  the reviewed workflow. `early` defaults to true.
* With `review: "off"` and at least one configured linter, an ordinary direct
  request keeps Goals and receives local lint feedback. It does not start
  a critic, verifier, test plan or Stop retry. This route cannot issue
  review approval or authorize a push. An explicit `Checks: short` or
  `Checks: long` requests the reviewed workflow in Git.
* `Checks: off` disables Checks for one request, including the commit
  preflight. It is different from the per-project review preference.
* The lightweight route pairs edits and their returns by task and tool
  identity. It compares content hashes and reports changed inputs only.
  Named edits and patches can be checked outside Git. For supported shell
  edits it compares the Git change set, without walking a non-Git directory
  or an Arc mount. Unknown edit forms or cancelled calls may give no early
  signal. The separate pre-commit check remains necessary.
* Feedback after editing is advisory. Temporary incomplete code can trigger
  it. A message on failure to run a tool reports a check problem. It never
  establishes a defect on its own.
* When a visible Flake8 E501 finding reports an overlong line, the hook
  suggests wrapping it. For a long Python string it describes how to keep
  the value, including spaces, with adjacent literals in parentheses.
  The preflight also asks for a recheck, selective staging and a retry.
  The hook never edits or stages files and cannot force a retry. The
  diagnostic supplies the limit from this project's Flake8 invocation.

### Optional Python guidance before editing

To try a short reminder in the first model request, set
`"prompt_guidance": true` in one project's existing
`PLUGIN_DATA/local_checks.json` entry. The default is false. Use the
canonical root and a trusted external executable. Keep any unrelated
entries and options. For example, a single project can use this file.

```json
{
  "projects": {
    "/work/python": {
      "review": "off",
      "prompt_guidance": true,
      "linters": {
        "flake8": {"executable": "/opt/quality/bin/flake8", "max_line_length": 88}
      }
    }
  }
}
```

In that project, try `Fix sample.py and preserve the value of TEXT.`
The existing `UserPromptSubmit` handler contributes developer context via
`additionalContext`. The user message stays intact. The hint explains
the 88-character E501 limit and how to keep spaces when wrapping a string.
If the source line itself must stay byte-for-byte identical, that requirement
still applies. Report incompatible constraints instead of weakening a check.

* Use a short direct edit request in English or Russian with one relative
  Python target (`.py`, `.pyi`, `.pyw`) on the first line. The hint skips
  questions containing `?`, absolute paths, parent traversal, symlinks,
  nested Git roots along the target path, multiple Python names and
  requests longer than 2,048 characters. It checks path metadata only.
  Detection is heuristic and can miss indirect wording or quoted requests.
* The hint uses fixed templates and selected tool settings. It cannot
  supply commands from repository content. Flake8 uses the configured
  maximum or describes its isolated default. Set an explicit maximum
  to communicate a precise limit. Ruff, mypy and Pyright have short
  tool-specific reminders. No source scan or linter runs at prompt time.
* `early` controls the post-edit pass independently. Advice does not
  confer review approval, authorize a push or bypass the staged check.
  To revert, remove only `prompt_guidance` or set it to false. Remove
  this key before using an older release that rejects unknown settings.

The local integration test uses disposable Codex profiles and a scripted
loopback provider. It checks both settings on the first request with Goals
enabled and verifies the unchanged user message.

```sh
python3 -B tests/native_guidance_smoke.py --flake8 /opt/quality/bin/flake8
```

### Scope of the checks

When Flake8 reports E999 for an unexpected character after a line
continuation, inspect the reported backslash. A shell write may have
stored escaped source literally. A patch with real line breaks can repair
that case. Preserve intentional escapes inside strings. A refused commit
also identifies the unsupported command form or an environment override.
Retry a full staged commit only when that is the intended operation.

Ruff receives validated bytes via standard input with a filename for rule
selection. It never needs to reopen the mutable source by name. Worktree
inputs share a 16 MiB limit and a time budget. A changed input triggers
a fresh check. Fixes and caching are disabled. Only compact
file/line/code/message diagnostics reach the agent. In the reviewed route,
the final pass covers changes since the baseline. A review of an existing
unchanged tree checks eligible files across the tree. External config
chains and mutable tool installations are outside the cache contract.

The additional tools receive only the selected source bytes in a fresh
temporary directory. Their limit is 128 files and 8 MiB per batch, with
512 KiB of output per process. They run with isolated settings. No install,
fix or project command runs. Use a trusted Flake8 environment, including
its installed extensions. Import checks are deliberately limited to these
inputs and built-in stubs. Missing dependencies and related unknown types
are suppressed. Full project type checks and CI are still needed. Node
uses the configured package type for .js or Node's own default in auto.
It does not infer nested package scopes. Use .cjs or .mjs for files with
different semantics.

## Lint before a commit

Each trusted linter selection enables a blocking preflight for direct
Git and Arc commits in a Checks-enabled Codex request. Use the canonical Git
worktree root or the exact directory printed by `arc root` as the project key.
For example, the following file enables both projects.

```json
{
  "projects": {
    "/work/example": {"ruff": "/opt/quality/bin/ruff"},
    "/work/arc": {"ruff": "/opt/quality/bin/ruff", "config": "/opt/quality/ci.toml"}
  }
}
```

In Codex, stage the intended files in one tool call. Use a separate call
for a plain `git commit -m "Fix rounding"` or `arc commit -m "Fix rounding"`.
The check also applies if this is the first shell call after a direct prompt.
It works independently of the review pipeline. Arc supports the commit
check and lightweight feedback on named edits. Reviewed workflows still
need a Git worktree or an explicitly named text document.

1. The hook reads changed, staged inputs for the selected tools.
   Git reads the target blob IDs from the cached diff through one
   `git cat-file --batch` process per nonempty check. It verifies the
   object IDs, types, sizes and record boundaries within the same time
   and byte limits. Incomplete data blocks the commit. The reader keeps
   no state between events. Changes in the index still invalidate the
   check. Arc uses
   `arc diff --cached --name-status --json` and `arc show :path`.
   Removed files and unrelated working edits are outside this check.
2. Ruff reads each candidate via stdin with its real filename. The hook
   respects configured exclusions and ignores working-tree ignore files for
   these tracked paths. Use a trusted self-contained config. If the selected
   config is in the project, use the canonical path of a regular file.
   The hook compares it with the index before and after linting.
3. Findings return a refusal with path, line and rule. Fix the issue,
   stage the correction and retry. A missing tool, invalid output, unreadable
   index, timeout or changed inputs also withhold the commit. Resolve the
   reported check problem before retrying. No autofix or staging is performed.
4. With no applicable files or no configured linters, this gate has no work.
   A successful check leaves the original command and normal permissions
   intact. It never grants approval to publish or counts as test evidence.

The preflight budgets 18 seconds for its subprocesses within the 30-second
hook timeout. Total candidate input and each Arc response are limited to
16 MiB. The hook keeps hashes
of Arc inputs and rereads the staged bytes for comparison. An oversized
response or an unfamiliar Arc status on an applicable input stops the attempt.

The hook handles direct, single commands on the normal index. When detected,
combined shell operations, alternate indexes, `--amend`, `-a`, interactive
selection and path arguments are refused for configured projects. Use an
explicit staging step followed by a plain commit. Use `Checks: off` only
to disable Checks for a request as a whole. It does not change permissions.

This is a Codex `PreToolUse` check, with no hooks installed in Git or Arc.
It depends on a direct prompt and delivery of a supported `Bash` event
in `default` or `acceptEdits` permission mode. Shell aliases, indirect
scripts, terminals outside Codex and changes after the preflight are outside
its guarantees. Keep repository hooks and CI for enforcement across clients.

Run the local tests and the optional native CLI smoke with a trusted Ruff
binary. The smoke uses temporary Git repositories and a scripted local
provider. It checks both directions of a partial stage and makes one real
local commit of the clean sample in addition to the test setup.

```sh
python3 -B build.py --check
python3 -B -m unittest discover -s tests -p test_commit_lint.py
python3 -B -m unittest discover -s tests -p test_project_lint.py
python3 -B -m unittest discover -s tests -p test_linter_adapters.py
python3 -B tests/native_commit_smoke.py --ruff /opt/quality/bin/ruff
python3 -B tests/native_lint_smoke.py --ruff /opt/quality/bin/ruff
python3 -B tests/native_e501_smoke.py --flake8 /opt/quality/bin/flake8 --expect-recovery
python3 -B -m unittest discover -s tests -p test_lint_batch.py
```

The edit smoke checks whether the following model request receives F401
in the early configuration only. The E501 smoke checks both following
requests with a local scripted provider. It verifies that the denied
commit did not run, then stages the wrapped text and commits it once.
The script tests message delivery and recovery mechanics only. To
include real adapter tests, set
`AWC_LINTER_TOOLS` to an external directory containing `py/bin/flake8`,
`py/bin/mypy`, and `js/node_modules/.bin/pyright`. Set `AWC_LINTER_NODE`
to the absolute Node executable.

## Delivery and limits

No push runs automatically. A direct, separate `Checks: push origin HEAD`
prompt immediately after approval can request a single supported push.
A clean committed version, the same approved HEAD, branch
and single origin destination are required. If a commit is created after
review, review the clean commit before sending. Only the exact shell
form `git push -- <effective-origin-URL> <full-commit-id>:refs/heads/<branch>`
is eligible. The mutable HEAD shorthand is rejected. Do not put credentials
in a URL. Unsupported URLs, ambiguous remote names matching the URL and
configured URL rewrites fail closed. Successful delivery still needs
the project's normal CI. No hook grants a Codex permission.

The process depends on the client actually delivering events. It cannot
control every shell wrapper, alternative transport, external application,
hosted tool or interactive session. The hook sees the reported project and
command, not the eventual network transaction. It does not sandbox another
process or prove the outgoing history. Keep normal native permissions,
remote branch protections and CI. Custom roles inherit the parent's sandbox.
Architects and reviewers can inspect one regular file from the assigned
snapshot per covered shell call in `default` or `acceptEdits` mode.
Use a literal relative path with `cat`, `head`,
`tail`, `ls`, `wc` or `grep -F -e WORD FILE`. Directory listings, links and
paths missing from the snapshot are denied. Before execution Checks reads
the selected bytes without following links and verifies the recorded digest
within the 16 MiB input limit. This preflight cannot lock the file between
the hook and the shell. Keep the checkout stable and use the native sandbox.
Request Git observations from the parent. Direct Git helpers are outside the read allowlist. Supply
tool outputs and source excerpts with the assignment. If source access is
insufficient, withhold approval and collect the missing evidence.
Missing or unstable agent metadata, hook failures and
timeouts require explicit investigation, never an assumption of approval.

The V2 adapter reads only the bounded first session metadata record of the
child transcript to match its ID, parent, depth, native role and task path.
The hook type and the role recorded in the metadata must match the typed
dispatch. The tool result must confirm the same native path and call.
Neither an assignment string nor an agent’s self-description can fill
in missing identity. This adapter requires saved sessions. The format
is client-dependent. Unsupported paths fail to produce an approval.
Keep plugin installation, data and executable directories private and
trusted. SQLite in `PLUGIN_DATA/checks.sqlite3` stores hashed identities,
fingerprints, stage and role receipts, requested model settings and
observed attempt metrics. No raw prompts, file contents, transcript text,
tool responses, secrets or full logs are needed. Cached tokens are a subset
of input. Unknown counts remain null. Without a stable request ID identical
attempts can be indistinguishable and are marked ambiguous.

### Reading lightweight observations

For configured local-only turns, `events.kind` distinguishes
`EarlyLintClean`, `EarlyLintFinding`, `EarlyLintIncomplete` and the
equivalent `CommitLint*` outcomes. They describe covered checks on edits
and staged candidates. A clean candidate does not prove a successful commit.
Ambiguous commands and unavailable tools count as incomplete. A no-op edit
or a candidate with no applicable files does not count as a clean check.
No additional service, file contents or linter messages are needed.

Read the journal locally with a read-only SQLite connection. For example,

```sql
SELECT kind, COUNT(*) AS observations, COUNT(DISTINCT task) AS tasks
FROM events
WHERE kind GLOB 'EarlyLint*' OR kind GLOB 'CommitLint*'
GROUP BY kind;
```

Only attribute model usage when native session and turn metadata match.
Lightweight checks record parent requests, including late receipts for
the just-finished turn. They do not infer usage for unbound workers.
Report missing or conflicting counters separately. Do not equate observed
token totals with billing, or a finished turn with independent acceptance.

## Reproduce the checks

```sh
python3 -B build.py --check
python3 -B -m unittest discover -s tests
python3 -B tests/native_smoke.py
python3 -B tests/native_worker_smoke.py
python3 -B tests/native_benchmark_smoke.py
python3 -B tests/native_checks_smoke.py
```

The last smoke uses a real Codex CLI, disposable profiles and two native
reviewer threads with each planning edition. The model, token counts,
fixture and attempted sends are scripted. No repository is pushed and
these tests do not establish live model quality or Desktop UI behavior.

See [hook contracts](https://learn.chatgpt.com/docs/hooks) and
[native subagents](https://learn.chatgpt.com/docs/agent-configuration/subagents).
