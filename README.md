# Codex Auto Workflow

Auto Workflow helps local Codex sessions define an engineering result, choose
an acceptance check, and track substantive multi-step work with three to six
concrete checklist items. Handle shorter work directly. The opt-in variant can
start a native Goal when a verifiable local result plausibly needs another pass.
The plugin supplies guidance to the model. Codex handles permissions, tools,
and continuation.

**[Auto Workflow Checks](CHECKS.md)** is an optional companion to either edition.
It discovers project lint rules automatically, reports issues after named
edits and checks staged content before a Git or Arc commit. No per-project
registration is needed. Checks prepares missing tools in its private data
directory at the first trusted session after install or update. See
[setup and network requirements](CHECKS.md#installation).

## Choose one variant

- **Auto Workflow** (`auto-workflow`) guides scoping and native TODOs. It can
  propose a Goal. The owner can explicitly authorize creation.
- **Automatic Goals** (`auto-workflow-goals`) authorizes automatic Goal creation
  for directly requested iterative repairs or complex work whose verification
  can determine the next action. Use the checklist alone for routine linear
  changes unless the owner explicitly requests a Goal. Existing Goals and
  explicit opt-outs take precedence. A Goal can continue after a turn and
  consume normal Codex usage.

`UserPromptSubmit` adds guidance for ordinary user turns. `SubagentStart` adds
guidance for native workers. Both return fixed text without storing the prompt,
reading session history or making network requests.

A parent can track a delegated result as a step in its checklist and verify it
before marking it complete. The parent normally owns any Goal for the overall
result. A native worker can track a checklist of its own when its runtime
exposes `update_plan`. A separate worker Goal additionally requires
a direct owner instruction authorizing continued work on that delegated result
and a runtime with native Goal tools. For a separate Desktop chat created by
an agent, pass the checklist instructions in its assignment. The initial
`UserPromptSubmit` hook did not run in two observed Desktop tests of this path.

## Install in Codex Desktop or CLI

Use a Codex client with plugins and hooks enabled, and Python 3 on the PATH.
Add the GitHub marketplace and install the checklist edition.

```sh
codex plugin marketplace add pnpwin/codex-auto-workflow-plugin --ref v0.4.0
codex plugin add auto-workflow@auto-workflow-local
```

For Automatic Goals, install `auto-workflow-goals@auto-workflow-local`
instead. Use one variant per profile. In a new interactive Codex session, use
`/hooks` to review and trust the `UserPromptSubmit` and `SubagentStart` handlers.
The installed edition uses native Goals when `features.goals` is enabled.
For Checks, replace `v0.4.0` with the full reviewed commit ID that
contains it, follow [its setup instructions](CHECKS.md#installation)
and review its hooks separately. The planning editions work without it.

If GitHub marketplace installation is unavailable, download the marketplace
ZIP from [GitHub Releases](https://github.com/pnpwin/codex-auto-workflow-plugin/releases).
Extract it and use `codex plugin marketplace add .` from the directory
containing `.agents/plugins/marketplace.json`, then install the selected
edition. The ZIP is a local marketplace for manual installation.

If the native TODO tool is unavailable, enable it in the trusted project's
`.codex/config.toml`. A global setting in `~/.codex/config.toml` applies
across projects.

```toml
[tools.update_plan]
enabled = true
```

See [Codex plugin packaging](https://developers.openai.com/plugins/build/plugins)
and [hook trust](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks).

## Delegate a Goal to a subagent

In `~/.codex/config.toml`, enable the native multi-agent runtime. Add this
setting to the existing `[features]` table if it already exists.

```toml
[features]
multi_agent_v2 = true
```

Use `codex features list` to confirm that `multi_agent_v2` and `goals` are
enabled. If `goals` is disabled, set `goals = true` in the same table. Start
a new chat after changing the settings.

To give a subagent its own native Goal, authorize it in your request and use
a full-history fork so the subagent can see that authorization. Include the
workspace scope, acceptance check, and stop condition.

> Delegate the ranking replay repair to `ranking_worker` with the full
> conversation history. I authorize that subagent to create its own native
> Goal. Change only `ranking.py` in this workspace. Verify all 30 seeds with
> `python3 -B replay.py --all`. Stop after two repair rounds if any seed
> still fails, then report the evidence to the parent.

## Verify

Use Python 3.10 or later for the test suite. Native smoke tests require a
Codex build with plugin hooks, Goals, and Multi-Agent V2.

```sh
python3 build.py --check
python3 -B -m unittest discover -s tests -v
python3 -B tests/native_smoke.py
python3 -B tests/native_worker_smoke.py
python3 -B tests/native_benchmark_smoke.py
python3 -B tests/native_lint_smoke.py --ruff "$(command -v ruff)"
```

The installation smoke checks registration and trust in a temporary profile.
The worker smoke uses a scripted loopback provider to exercise native checklist
and Goal continuation across worker turns. The [evaluation protocol](EVAL.md)
covers live model behavior and artifact quality. The [design notes](ANALYSIS.md)
describe the delegation choices.

## License

[MIT](LICENSE)
