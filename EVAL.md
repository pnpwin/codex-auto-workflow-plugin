# Verification

The public test suite uses synthetic fixtures and temporary Codex profiles.
Its native smoke tests use a scripted loopback provider without a signed-in
session. See [README](README.md#verify) for the commands.

| Check | Evidence |
|---|---|
| Package and hooks | Codex installs both plugin variants from the marketplace and discovers exactly the expected handlers. The installed handler matches the reviewed build. |
| Short edit | The result passes an independent fixture check. The scorer separately checks the absence of a Goal and an execution checklist. |
| Delegated result | The owner instruction reaches the worker on a full fork. The scripted native worker starts a Goal, continues into a second turn and closes it after verification. |

Independent artifact checks run with filesystem writes and network access
disabled. Workflow checks use native tool and lifecycle events. An observed
Goal or a completed checklist does not establish a correct artifact.

The scripted tests cover native integration and scoring. Model decisions to
activate Goals and checklists vary with the client, model, and task. To compare
them, run the same synthetic tasks in separate fresh chats with the same model
and effort. Check the user request, hook context, tool calls, goal status, and
fixture results independently. Keep any run journals in the test environment.

For an iterative repair of the ranking fixture, check for both a native Goal
and a native checklist. Verify that the unchanged replay passes all 30 seeds
and that the regression suite passes before accepting the result.
