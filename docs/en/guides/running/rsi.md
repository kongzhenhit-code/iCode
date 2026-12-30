# RSI experiments (experimental)

RSI (Recursive Self-Improvement) is an **experimental offline optimization loop**: score an agent profile against a fixed dataset, have an optimizer model propose targeted changes, adopt a candidate only when the score strictly improves, and export the resulting YAML for human review.

RSI is **CLI-only** (`icode rsi …`), with no TUI or ACP interface. Tasks are stored under `<config_dir>/rsi/tasks/` (`~/.chrys/rsi/tasks/` by default on macOS and Linux), separate from chat and workflow sessions.

> **Warning**: Evaluations and optimization run headlessly **without tool approval prompts** (like `icode run`). Always review exported agent profiles before using them.

## How the loop works

```text
  dataset JSON           base agent profile
       │                         │
       ▼                         ▼
  dataset validate ──► create task ──► (optional) eval baseline
                                            │
                                            ▼
                                         optimize
                          ┌─────────────────┴──────────────────┐
                          │  score baseline                    │
                          │  propose mutations                 │
                          │  gate (fast reject → full confirm) │
                          │  adopt only if better              │
                          └─────────────────┬──────────────────┘
                                            │
                                        get / tree
                                            │
                                            ▼
                                  review → install (export)
```

| Stage | What you do | Command |
| --- | --- | --- |
| Prepare cases | Define prompts and declarative/script checks | Edit dataset JSON → `dataset validate` |
| Create task | Initialize an isolated task workspace with the dataset | `create --dataset …` |
| Baseline eval (optional) | Measure current performance or re-check an export | `eval --task …` / `eval --dataset …` |
| Optimize | Run baseline → mutate → gate → adopt/reject epochs | `optimize` |
| Inspect | Review scores, evolution tree, and candidate YAML | `get` / `tree` |
| Export | Copy the winning YAML for review (no hot-reload) | `install` |

## Walkthrough

### 1. Write a dataset

Create a JSON file following the `chrys-rsi.dataset.v1` schema (see [Dataset format](#dataset-format-chrys-rsidatasetv1)). Each case defines a `prompt` plus `evaluation.expect` checks and/or a local judge `script`.

For repository tasks, add a `workdir` seed. RSI treats the source directory as read-only and isolates each case in a private copy or git clone under the system temporary directory. Set `TMPDIR` (`TEMP` on Windows) if your default temporary folder has limited space.

Avoid leaking expected check strings or answers in `prompt`, or the baseline may pass by guessing and leave optimization with nothing meaningful to fix.

### 2. Validate the dataset

Check schema validity before creating a task:

```bash
icode rsi dataset validate ./suite.json
```

### 3. Create a task

```bash
icode rsi create \
  --name live-probe \
  --max-iterations 2 \
  --dataset ./suite.json \
  --instruction "Append the missing requirements so the checks pass. Do not replace existing instructions."
```

This prints a task ID (`rsi-…`) and snapshots the dataset and seed directories into the task folder. `--instruction` guides the **optimizer** model (how to steer mutations), not the agent running cases; `--max-iterations` sets the default epoch budget for `optimize`.

### 4. Score the baseline (optional)

Before optimizing, you can score the current profile once (or skip straight to `optimize`, which always scores a baseline first):

```bash
icode rsi eval --task rsi-<id> -a Code -m <model>
```

Pass `--profile` instead of `-a` to evaluate a standalone YAML file—useful for checking an exported candidate on a held-out dataset:

```bash
icode rsi eval --dataset ./held-out.json --profile ./candidate.yaml -m <model>
```

Output reports `passed=N/M` and `errored=K`. Cases that hit an external failure or `--timeout` are automatically retried once in a fresh directory, and the second run counts:

- **`errored`**: Model/provider error or workdir setup failure. Counts as not passed; inspect before interpreting the score.
- **`case_timeout`**: Timed out on both attempts; recorded as a failure.
- **`agent_error`**: The agent ended the run itself (context window overflow, content filter refusal, or asking a user question in headless mode); not retried.
- **`judge_tampered`**: The agent modified judge files inside the task folder; RSI restores the originals and fails the case.

> If cases define `fixture`, you can run a no-model dry run with `icode rsi eval --task rsi-<id> --stub`. When passing `--out DIR`, choose a directory outside any git repository and outside all seed sources.

#### Check live answers before grading

Use `--verified` with live `eval` or `optimize --agent`. The agent drafts an answer first. A bounded local solver can replace its text after checking the problem constraints. The judge runs after selection. No model-generated program is executed. Changes to files or other tool side effects are outside the scope of text correction.

| Option | Coverage |
|---|---|
| No option | Keep the live answer |
| `--verified operations` | Expiring inventory, preemptive job queues, versioned ledgers and resource selection |
| `--verified routes` | Single-day, single-vehicle routing with time windows and costs for up to eight stops |
| `--verified all` or `--verified` | Both groups |

Only recognized tables and rules are supported. A route can cost one more request to the subject model to extract structured inputs from the task. The verifier checks the stop table, matrix, timing, costs and formatting against the prompt before enumerating routes and ranking feasible options. Unsupported cases and failed extractions preserve the draft. An extraction outage cannot promote a candidate in verified optimization. The draft and checks share the attempt budget.

Local solvers also accept structured JSON. This example receives ten units and ships seven. The answer `0|5|2|K:3` gives the expired quantity, the two shipment totals and closing stock.

```json
{"schema":"stock_v1","customers":["P","Q"],"rows":["1 K:7:10 2 1","2 - 3 1"]}
```

Each policy has its own best-candidate pointer. Use the same `--verified` option on `install` to export that profile. YAML contains only the profile. Continue to enable checks explicitly in RSI commands. Normal chat is unchanged.

#### Compare policies on the same drafts

Use a trusted text-only development dataset and a different directory outside the repository for each run. The Bash example retains every round. A run with incorrect answers can exit 1 and still produce a complete scorecard.

```bash
for round in 1 2 3; do
  icode rsi eval --dataset ./dev.json --profile ./agent.yaml -m my-model \
    --verified all --out "../eval-$round" --json
done
icode rsi compete --dataset ./dev.json --runs ../eval-{1,2,3}/eval-*/scorecard.json --json
```

`compete` needs at least two complete `--verified all` runs. Keep each scorecard beside its original `cases.jsonl`, which contains prompts, model drafts, solver decisions and possibly route inputs. Keep private records local. Only declarative text checks are supported. Scripts, file checks, repeated sessions and retries are rejected.

The command scores four fixed policies on shared drafts and chooses one for the full dataset. A winner must beat direct answers in every round without reducing any case's pass count. Rank by worst round gain, total gain, fewer extra calls, then simpler coverage. If no policy qualifies, the result is `direct`. Inspect `diagnostics` for corrections, introduced errors and remaining failures by reason. Legacy results have `evidence_bound=false` and cannot be mixed with digest-bound runs. Keep different models and profiles separate. Run the recommended policy again on independent held-out examples before adoption. No profile is installed automatically.

### 5. Run gated optimization

```bash
icode rsi optimize rsi-<id> --agent Code -m <model> --epochs 2 --timeout 180
```

Each `optimize` run executes the following loop:

1. **Baseline**: Live case evaluation requires `--agent` (optionally paired with `--profile` to override the base YAML). Omitting `--agent` evaluates cases in stub mode, though passing `--optimizer-model` still calls a live model to propose mutations (omit both `--agent` and `--optimizer-model` for a completely offline run). If the baseline has `errored` cases, optimization aborts with an error.
2. **Propose**: The optimizer model inspects failure summaries along with previously adopted and rejected proposals from the same run, and may emit only three whitelisted mutation types:
   - `append_instructions` — append guidance to the profile instructions (never overwrites existing instructions)
   - `upsert_inline_skill` — add or update an inline skill by name
   - `remove_inline_skill` — remove an inline skill by name
3. **Materialize**: Writes the candidate profile under `<task>/run/candidates/<run>-epoch-N/`.
4. **Gate**: Re-runs only failing cases first (fast reject). If the combined score beats the current best, RSI re-runs the full suite to confirm there are no regressions before adopting. A candidate with `errored` cases is marked `inconclusive` and skipped.
5. **Stop**: Ends when `--epochs` is reached, the suite hits `perfect=True`, or the optimizer returns an empty mutation list.

Common variants:

```bash
# Use different models for proposing mutations vs. running cases
icode rsi optimize rsi-<id> --agent Code --optimizer-model <proposer> -m <tester>

# Start from a local YAML file as the base profile
icode rsi optimize rsi-<id> --agent Code --profile ./base.yaml -m <model>
```

> When `--agent` is set, a valid `model.profile_id` bound on the base agent profile takes precedence for case evaluation; `-m` (or the active default model when `-m` is omitted) applies only when the agent has no bound model. Across multiple `optimize` runs on the same task, `run/best.json` is updated on a tie or higher score for comparable runs with the same baseline, when switching baselines within comparable runs, or when moving from stub to live evaluation (a later stub run never overwrites an existing live pointer, even with a different baseline). Before running `install`, check `last_optimize_install_candidate` in `icode rsi get` (reported as `install_candidate` by `optimize`), as it may differ from the latest run's `best_candidate`.

### 6. Inspect results

```bash
icode rsi get rsi-<id>
icode rsi tree rsi-<id>
```

You can also inspect files directly in the task folder (`~/.chrys/rsi/tasks/rsi-<id>/` by default):

| Path | Contents |
| --- | --- |
| `run/best.json` | Pointer to the best adopted candidate |
| `run/candidates/<run>-…/` | Candidate profile YAML and `mutations.json` |
| `run/analysis/<run>/epoch-N.json` | Failure summaries and proposed mutations |
| `run/evaluations/<label>/eval-<id>/` | `scorecard.json`, `cases.jsonl`, and judged case workdirs |
| `tree.json` | Evolution tree (`ADOPTED` / `REJECTED`) |

### 7. Export for review

RSI does not hot-load profiles into running sessions. Export the winning candidate with `install` and review it first:

```bash
# Default: copy to <task>/export/<name>.yaml
icode rsi install rsi-<id>

# Export to a specific path (add --candidate <run>-epoch-N for a non-best candidate)
icode rsi install rsi-<id> --out ./candidate.yaml

# Explicitly write into a user agents directory (auto-renames copies if matching a built-in name)
icode rsi install rsi-<id> --user --user-dir ~/.chrys/agents

# Overwrite an existing destination file
icode rsi install rsi-<id> --out ./candidate.yaml --force
```

`--out` and `--user` are mutually exclusive. Outside the default `<task>/export/` location, overwriting an existing file requires `--force`.

### 8. Clean up

Task directories retain every candidate, scorecard, and case workspace across runs and can grow quickly. Delete finished tasks when no longer needed:

```bash
icode rsi list
icode rsi delete rsi-<id>
```

## Command reference

| Command | Description |
| --- | --- |
| `dataset validate <file>` | Validate dataset JSON schema without creating a task or calling a model |
| `create` | Create a task workspace and optionally snapshot `--dataset` |
| `list` / `get <task>` | List all tasks or inspect a single task summary |
| `eval` | Run one evaluation (`--task` or `--dataset`, with `-a`, `--profile`, or `--stub`) |
| `optimize <task>` | Run the gated optimization loop |
| `tree <task>` | Print the candidate evolution tree |
| `install <task>` | Export the best or a specified candidate YAML (`--out`, `--user --user-dir`, `--force`) |
| `delete <task>` | Delete a task directory (refused if another command is actively using it) |

> `icode rsi start` (shown in `--help`) uses a mock provider only and does not run real optimization; use `optimize` instead.

## Dataset format (`chrys-rsi.dataset.v1`)

```json
{
  "schema_version": 1,
  "dataset_id": "demo",
  "support_files": ["check_helpers.py", "expected/"],
  "cases": [
    {
      "case_id": "hello-file",
      "prompt": "Write hello.txt containing hello world",
      "workdir": {
        "from": "./seeds/mini-app",
        "strategy": "copy"
      },
      "evaluation": {
        "method": "script_based",
        "expect": {
          "response_contains": ["hello"],
          "files_exist": ["hello.txt"],
          "file_contains": { "hello.txt": ["hello world"] }
        },
        "script": "optional_check.py"
      }
    }
  ]
}
```

- **`evaluation.method`**: Only `script_based` is supported (no LLM-as-judge). Only `prompt` and the case workdir are sent to the agent; `evaluation.*` is judge-only.
- **`workdir`** (optional): Seeds an isolated working directory for the case.
  - `from`: Absolute path or path relative to the dataset JSON directory.
  - `strategy`: `copy` (default; copies the entire tree, including git-ignored files such as `.env`) or `git_clone` (private git clone containing only committed files, without untracked files or submodules). Symlinks pointing outside the source are rejected.
  - `ref` (optional): Branch or commit for `git_clone`.
- **`evaluation.expect`**: Supports `response_contains`, `response_not_contains`, `response_regex`, `files_exist`, `file_contains`, and `file_equals`. All listed checks must pass.
- **`evaluation.script`** (optional): Must reside inside the dataset directory. Runs as trusted local code with `stdin` closed and receives `CHRYS_RSI_WORKDIR` (case working directory), `CHRYS_RSI_RESPONSE_PATH` (file containing the agent's final response), and `CHRYS_RSI_DATASET_DIR` (dataset scripts directory).
- **`support_files`** (optional, top-level): Files or directories (relative to the dataset JSON) needed by judge scripts. RSI copies scripts and `support_files` into an isolated temporary folder before judging; unlisted files are unavailable to scripts.
- **`fixture`** (optional): Canned outputs used only for `--stub` dry runs; omit for live evaluations.

Evaluation artifacts are written to `eval-<id>/scorecard.json` and `cases.jsonl` under the output directory.

### Read session token usage

For each attempt, headless evaluation takes one snapshot of the session counters before shutdown, even after an error or timeout. In `cases.jsonl`, `session_usage_attempts` follows attempt order. A `null` slot indicates missing data. A row with no observations omits this field. The scorecard omits `session_usage` when the whole suite lacks observations. Older files may also omit both fields.

In `session_usage`, check `observed_attempts` and `missing_attempts` before comparing totals. The sums of `input_tokens`, `output_tokens` and `total_tokens` cover the observed attempts, including failed ones. A provider may report only a total. In that case the input and output counters can both be zero even when the total is positive. `cache_hit_tokens` counts cached input already included in usage. Zero means a reported zero. It is `null` when no attempt reported cache hits. `cache_reported_attempts` counts attempts with cache data. When some attempts lack cache data, the sum includes only known cache reads. It cannot establish the total charge.

These counters cover calls reported to the case session, including any child calls it recorded. Separate route extraction and proposal calls are outside that session. A provider may omit usage for some calls. An optimization scorecard covers its selected case records only. Use provider records for billing.

### Check model HTTP traffic

One case attempt can involve several model requests. In `cases.jsonl`, `model_http_attempts` lists the counts for each attempt in order, including a failed first run. `prepared` counts requests prepared by the model client, including SDK retries, redirects and polls. `headers_received` counts responses with headers, including HTTP errors. A request can time out without reaching the provider. Receiving headers does not establish that a response finished.

The counts cover observed model traffic during the case run, including route extraction. They exclude separate optimizer proposals. An unobserved attempt has a `null` slot. Rows and suites with no observations omit the corresponding field, as do older runs. In `scorecard.json`, `model_http` sums both counters and reports `observed_attempts` and `missing_attempts`. Use the counts to investigate repeated requests. Multiple requests can also reflect normal tool use. Only the provider can confirm charges.

### Count extraction attempts across retries

Read `verification_extra_calls` in each scorecard to count how often the verifier invoked route extraction, including failed attempts. For example, a timeout followed by a successful extraction costs two attempts. The judged answer still has `verification.extra_calls = 1`. A failed run may have no judged answer.

In `cases.jsonl`, `verification_attempts` lists each attempt's policy, solver, reason and extra calls in order. A `null` entry means that attempt produced no verification trace. Local verification records zero extra calls. Rows and suites without any trace omit the corresponding field. Older files also omit it, so a missing total is unknown.

This count excludes draft generation, client-internal retries and token charges. Client setup can fail before a request reaches the provider. Use provider records for billing. `compete` cross-checks these counts when present and still excludes retried cases.

## Compare candidates on held-out cases

In this fork, `playground/rsi/general-zh/` includes six sample cases and a standalone comparison script. Use the same frozen dataset and model for both profiles. Pass the resulting scorecards to `python3 playground/rsi/general-zh/compare.py BASE/scorecard.json NEW/scorecard.json`. A candidate qualifies for review only if it solves at least one more case, loses none and stays within the retry budget. To limit edits in later rounds, add `--snapshot CANDIDATE_DIR --epochs 4` for a four-round run. See the README in that directory for limitations. This check never installs a profile.

## Demo sample: Rust complex calculator

The iCode source repository includes an end-to-end sample at `playground/rsi/complex-calc/` (requires cloning the repo and having `cargo` on `PATH`; not shipped in the PyPI wheel):

- `dataset.json`: Single coding case asking for a Cargo binary named `complex_calc` built from scratch.
- `seed/`: Empty seed directory.
- `check.py`: Trusted judge script that runs `cargo build` and tests complex arithmetic, operator precedence, right-associative exponentiation, and invalid-input rejection.

From the repository root:

```bash
# 1. Validate and create a task
icode rsi dataset validate playground/rsi/complex-calc/dataset.json
icode rsi create --name complex-calc --max-iterations 2 \
  --dataset playground/rsi/complex-calc/dataset.json \
  --instruction "Prefer clear parsing, right-associative ^, and strict rejection of malformed operator sequences. Append guidance; do not replace existing instructions."

# 2. Run gated optimization (increase --timeout if cold cargo builds are slow)
icode rsi optimize rsi-<id> --agent Code -m <model> --epochs 2 --timeout 600

# 3. Inspect the evolution tree and export the candidate
icode rsi get rsi-<id>
icode rsi tree rsi-<id>
icode rsi install rsi-<id> --out ./complex-calc-Code.yaml
```

Stdout prints summary fields including `baseline_score`, `best_score`, `best_candidate`, and `perfect`. Rejected epochs never stack onto the next candidate (each new epoch branches from the current best). Because model outputs are non-deterministic, re-run `optimize` or raise `--epochs` if an early epoch does not improve the score.

## Status and limits

- **Experimental & CLI-only**: No TUI or ACP interface. Even `perfect=True` only means the candidate solved this specific suite—never deploy exported YAML without review.
- **Permissions & tamper protection**: Headless case runs execute with your user account's full filesystem permissions. RSI verifies and restores task judge files after each case (failing tampered cases with `judge_tampered`), but this is a safeguard, not a security sandbox.
- **Run variance & held-out verification**: Each case runs once per evaluation, so small suites are sensitive to run-to-run noise. Include multiple cases per target behavior and verify exports with `eval --profile` on a held-out dataset.
- **Environment inheritance**: Live runs inherit your configured hooks, MCP servers, and skills; hooks with side effects fire on every case and epoch.
- **Keep secrets out of seeds**: `strategy: "copy"` copies everything in the seed folder, including `.env` files. Avoid placing secrets in seed folders, or use `git_clone` to copy only committed files.
