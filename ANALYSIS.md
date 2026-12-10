# Design notes: DeepSeek Harness and Codex

## DeepSeek Harness

DeepSeek Harness asks the model to identify a longer-lived objective in a
direct user request and skips Goal for work that should finish in a single
turn. Its round driver handles continuation separately. The TODO instructions
skip trivial work and recommend concrete steps with at most one in progress.
[Goal guidance](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/goal/tool-goal/src/index.ts#L53-L56) ·
[Round driver](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/goal/goal-round-driver/README.md#L10-L12) ·
[TODO guidance](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/todo/tool-todo/src/index.ts#L84-L138)

DeepSeek Harness limits Goal creation to the top-level agent responding to
direct human input. Its continuation driver applies a separate check for
finishing an active Goal.
[Goal authority](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/goal/tool-goal/src/authority.ts#L60-L99)

## Codex

Codex has a native execution [checklist tool](https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide#update-plan)
and a separate Plan Mode. In the [versioned plan handler](https://github.com/openai/codex/blob/rust-v0.174.0/codex-rs/core/src/tools/handlers/plan.rs#L78-L87),
`update_plan` is unavailable during Plan Mode. The
[Goal contract](https://github.com/openai/codex/blob/rust-v0.174.0/codex-rs/ext/goal/src/spec.rs#L22-L52)
requires explicit user or higher-level instructions for creation; an ordinary
task does not imply a persistent Goal.

Auto Workflow adds guidance through the supported
[`UserPromptSubmit` hook](https://learn.chatgpt.com/docs/hooks#userpromptsubmit).
The Automatic Goals variant is a separate opt-in. The model still calls the
native tools, and Codex owns state and continuation.

## Task structure and delegation

The `update_plan` schema in [the Desktop runtime revision](https://github.com/openai/codex/blob/097a2c3a077df104c771fd85e4707ed8030b0579/codex-rs/core/src/tools/handlers/plan_spec.rs#L6-L54)
accepts a flat array of steps with statuses. The plugin uses three to six
concrete steps and includes a worker hook. Use one entry per
checkable milestone in substantive work. A delegated milestone can have
its own checklist in the worker's context. The parent marks the milestone
complete after checking the worker's evidence.

| Work | Checklist | Automatic Goal |
|---|---|---|
| One-step edit | Work directly | None |
| Routine linear change | Three to six meaningful steps | None |
| Iterative repair or complex integration | Three to six checkable milestones | Parent owns the Goal when verification can drive another pass |
| Bounded assignment | Parent verifies delivery. Worker may use a checklist within its scope. | Parent may track a qualifying overall result |
| Independently continued worker result | Worker tracks and verifies the assigned result | Separate worker Goal only with explicit owner authorization and native runtime support |

Native workers can receive fixed guidance through [`SubagentStart`](https://learn.chatgpt.com/docs/hooks#subagentstart).
The hook payload identifies the worker and its role. It does not establish that
the owner requested independent continuation. For a worker Goal, the owner
instruction must be visible as an actual trusted instruction and cover that
specific delegated result. In a clean child context that lacks it, the worker
can execute the assignment and return evidence. The [Goal extension](https://github.com/openai/codex/blob/097a2c3a077df104c771fd85e4707ed8030b0579/codex-rs/ext/goal/src/extension.rs#L100-L109)
conditions availability on persistent thread state. Tool availability and
continuation after the initial turn need separate verification.

An independent Desktop chat created through app tools can receive different
first-turn hooks. Include the result, scope, verifier, stop condition, and
checklist guidance in the assignment. A direct owner request can authorize
persistence when the client supports it.
