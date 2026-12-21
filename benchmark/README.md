# Compare Auto Workflow variants

The benchmark runs the same fixture in three isolated working copies and grades each artifact independently.

| Arm | Enabled workflow |
| --- | --- |
| A | Auto Workflow Goals |
| B | Goals and Checks with the two native LLM reviews |
| C | B with early project linters enabled |

Run the deterministic example from the repository root with Python 3.10+ on macOS or Linux.

```sh
python3 benchmark/run.py benchmark/demo/spec.json --out /tmp/auto-workflow-demo.json
```

The example only exercises the comparison machinery. It simulates an incorrect result followed by a successful retry in A, supplies SQLite telemetry in B and omits the cached token count in C. It runs without a model, authentication, or an active Codex profile. Use a new report path for each run.

## Run a live comparison

Create a JSON spec based on the example. Set `kind` to `live`, choose explicit trial counts and provide trusted adapter and grader executables. Use small fixtures with task material only. Keep the task prompt in the fixture and its expected behavior in the grading setup. Place the fixture under the spec directory. The adapter can initialize an identical Git baseline in every trial for tasks that need Git snapshots or early checks. Start the run with `--allow-live`.

The adapter receives a JSON object on stdin with `fixture`, `repeat`, `attempt`, `arm`, `kind`, `checks` and `early_linters`. Its working directory is the disposable fixture copy. Start the same client, model, effort, prompt, and tool configuration across arms. Enable only Goals in A. Enable Goals and Checks in B and C. Leave the local checks settings absent in B. In C configure the project entry in Checks' `local_checks.json` in its plugin data directory with the pinned Ruff executable and optional config. Run each trial with its own session. An explicit retry continues in the same trial directory and profile. Rotate arm order across fixtures and repeats. Control concurrent activity and provider caching if those differences matter to the trial.

The runner supplies a temporary `HOME`, `CODEX_HOME`, XDG paths and `TMPDIR`. Its adapter data directory is available as `CODEX_PLUGIN_DATA`. The process does not import environment credentials or copy profiles. Use a dedicated test provider or a separately and explicitly provisioned test profile for live runs. The adapter is responsible for installing, enabling and trusting the required local plugins only in the temporary profile. The runner executes trusted local programs, so isolation depends on those programs respecting their assigned paths. Give the grader read-only access to the project when provisioning a live run. Commands are executable argument lists without shell interpretation. The placeholder `{spec_dir}` expands to the spec's directory and `BENCHMARK_SPEC_DIR` is available in the child environment.

The adapter returns one JSON object. Set `completed` to true only when the expected workflow finished. In live B and C also return the `workflow_task_id` of the completed Checks task. Use a fresh workflow task ID for every retry. The runner reads two completed and confirmed approval receipts from distinct role holders in the local Checks DB. Their roles, version and generation must match the approval, and the runner recomputes the project's version after grading. Successful workflow completion and independent artifact acceptance are both required. The grader runs for each attempt, receives only the fixture ID, and independently inspects the result. It returns `{"accepted": true}` or `{"accepted": false}` and can report independently measured `defects`, `false_returns`, `fixes`, and `human_ms` per attempt. It can compare a return against the artifact and available minimized evidence to classify a false return. Omit a measure when the grader lacks evidence. Keep grader code and expected results separate from the task prompt.

## Telemetry and cost

Each adapter reply can provide `usage` as a list of authoritative per-request records. Each record has stable string IDs `task`, `agent` and `attempt`, plus `model`, `input_tokens`, `cached_tokens`, `output_tokens` and `duration_ms` when observed. Retries reuse prior IDs only for the same observations. Alternately return `checks_task_ids` to read usage from `data/checks.sqlite3` in the adapter's temporary directory. If Codex writes plugin data elsewhere within that temporary directory, pass `checks_db` relative to the adapter's temporary directory. Choose one telemetry source for the trial. An observation marked `status: "conflict"` invalidates the request across all retries. Its counters are excluded from known subtotals and complete totals stay unknown. A Checks DB may lack some native requests. Set `usage_complete` to true for an attempt only when its source covers all billed requests, including role and retry requests.

The runner deduplicates repeated event keys within each trial. Conflicting or incomplete observations yield unknown totals where they matter. Cached input is a subset of input. The spec supplies per-million-token prices and a currency label. Cost sums uncached input, cached input and output at their configured prices. Cost per independently accepted artifact includes costs of all attempts and failed trials in that arm. The report includes known subtotals and uses JSON null for unknown measurements and estimates that cannot be computed. It records attempt and grading latency separately. Provider invoices may include charges outside this calculation.

The report contains fixture labels, attempt status and numeric aggregates. The runner discards child output after extracting the defined fields and removes temporary trial workspaces. Adapters and graders should avoid persisting or exporting raw chats, code, credentials, or full logs. The synthetic example measures no effect on live quality, latency or cost.

### Native loopback adapter

Build the local plugin packages with `python3 build.py`. Start an explicitly selected local server that implements the Responses API and listens on `127.0.0.1`. The server should serve the selected model or deterministic fixture responses without proxying to an external provider.

Set the spec's adapter command to the checkout's absolute `native_adapter.py` path and add a settings file beside the spec.

```json
{
  "adapter": [
    "python3",
    "/path/to/checkout/benchmark/native_adapter.py",
    "{spec_dir}/native.json"
  ]
}
```

```json
{
  "provider": "http://127.0.0.1:8080/v1",
  "codex": "/path/to/codex",
  "model": "your-local-model",
  "effort": "low",
  "ruff": "/path/to/pinned/ruff",
  "prompt": "prompt.txt",
  "turn_timeout_seconds": 60
}
```

Replace the example paths and model with locally installed tools and the provider's model identifier. Place the selected task prompt in each fixture. Choose a runner timeout that covers plugin setup, the model turn and cleanup. An optional `ruff_config` absolute path provides the trusted config for C. The adapter starts a fresh disposable native profile per attempt, trusts the packages in that profile only after checking their installed contents, and uses the existing fixture copy for retries. Each attempt starts one native root turn. Use a grader written for the selected fixture. Label scripted provider runs `synthetic` even though Codex executes the hooks and native role lifecycle.

The adapter collects the last observed root and child token totals from native App Server notifications for all arms. Coverage and effective provider model are unknown, so complete token and cost estimates stay unknown even when some events are visible. The report retains the observed token and known cost subtotals. A provider-aware adapter can supply complete telemetry when it has corresponding evidence.
