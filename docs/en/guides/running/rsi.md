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

Use one verifier revision across every verified round, including the holdout. If present, `verifier_revision` must agree on the scorecards and every case, even if no answer was changed. Historical runs with no revision may be replayed together unless the observed solver dispatch or grammar markers conflict. These checks cannot prove the identity of an unversioned verifier. Independent direct answers carry no verifier revision.

If a round fails verification, use the group and 1-based round number in the error to locate its scorecard in argument order. For example, `holdout round 2` means the second holdout scorecard. For a newer revision or different solver dispatch, use the original verifier build with unmodified evidence. Unversioned records cannot identify their exact build.

Both `compete` and `compare` reject tasks with `workdir` seeds. A dataset digest covers the declared path, not the contents that the agent actually saw. Ordinary evaluation still supports these tasks.

By default, `compete` needs at least two complete `--verified all` runs. Keep each scorecard beside its original `cases.jsonl`, which contains prompts, model drafts, solver decisions and possibly route inputs. Keep private records local. Only declarative text checks are supported. Scripts, file checks, repeated sessions and retries are rejected.

The command scores four fixed policies on shared drafts and chooses one for the full dataset. A winner must beat direct answers in every round without reducing any case's pass count. Rank by worst round gain, total gain, fewer extra calls, then simpler coverage. If no policy qualifies, the result is `direct`. Inspect `diagnostics` for corrections, introduced errors and remaining failures by reason. Legacy results have `evidence_bound=false` and cannot be mixed with digest-bound runs. Keep different models and profiles separate. Run the recommended policy again on independent held-out examples before adoption. No profile is installed automatically.

To avoid extra model calls for route extraction, use `--verified operations` on **every** `eval` run, including any holdout, and pass it to `compete` too. The model still generates drafts. The verifier runs locally and leaves route drafts untouched. Replay compares only `direct` and `operations` under the same eligibility rules. Mixing policies is rejected.

```bash
for round in 1 2 3; do
  icode rsi eval --dataset ./dev.json --profile ./agent.yaml -m my-model \
    --verified operations --out "../local-$round" --json
done
icode rsi compete --verified operations --dataset ./dev.json --runs ../local-{1,2,3}/eval-*/scorecard.json --json
```

To confirm an `all` run, repeat the first evaluation loop on fresh questions in `./holdout.json` with `--out "../held-$round"`. Keep the model and profile fixed. Supply both holdout flags together.

```bash
icode rsi compete --dataset ./dev.json --runs ../eval-{1,2,3}/eval-*/scorecard.json \
  --holdout-dataset ./holdout.json --holdout-runs ../held-{1,2,3}/eval-*/scorecard.json --json
```

Each dataset needs at least two complete runs with both digests and the same verification policy. Use distinct dataset IDs, run IDs and session IDs. The command rejects shared prompts after Unicode normalization, case folding and whitespace cleanup. For JSON objects with a string `schema` and no fractional or exponential numbers, it also checks the parsed content. Changing indentation, reordering object keys or escaping characters cannot turn a development task into a fresh holdout. Duplicate keys and unsupported numbers leave only the text check.

For tables that pass input validation, reordering `rows` in `stock_v1`, `queue_v1`, `parallel_v1` or `ledger_v1`, or changing the whitespace between row fields, counts as reuse. Ledger columns can also move together with their corresponding cells. Swapping only the headings can change the task. In `selection_v1`, only the order of `items` is ignored. The check preserves duplicate rows and other array order, including customer lists, capacity vectors and tie-break priorities. It checks the input structure and ordering keys only. It does not determine whether a feasible solution exists or whether every group can fill its requested ranking. Check paraphrases yourself.

For `parallel_v1` JSON, jobs with identical priority and arrival time are ordered by unique numeric ID. Work intervals stay in their declared order. Duplicate IDs, padded numbers and custom dispatch rules disable this row comparison. In `queue_v1`, a tie on both priority and arrival is ambiguous, so those rows retain their order. Leading zeros on valid queue priorities and durations do not create new tasks.

For Chinese resource selection, reordering items under identical instructions counts as reuse. When the installed parser recognizes CSV and Markdown, the same items in whitespace, CSV or Markdown layouts also count as one task. The check preserves the original rule lines, including resource names and constraints, and matches each identifier to all its values. It accepts at most 18 items and 16,384 characters. Check rewritten rules and conversions between Chinese and JSON manually.

If any scorecard or case verification includes `execution_sha256`, every scorecard and verification in both groups must carry the same 64 lowercase hexadecimal digits. The report includes this digest once. Older runs that all omit it still work together. For those runs, check the model, profile, reasoning settings and timeout manually.

The holdout compares only `development_winner` with `direct`. The final `winner` keeps the choice only if it beats `direct` every round and no case passes fewer times. Otherwise the result is `direct`, with no second selection. See `holdout.status` (`confirmed`, `rejected` or `no_candidate`) and `holdout.blocked_by`. Both `policies` and `holdout.policies` report passes per round, total extra calls and the number of cases passing every round (`passed_all_rounds`).

Optionally add `--max-extra-calls-per-round N` to either `compete` command. Use a non-negative integer, for example `0` to allow only policies that need no extra model calls for verification. The limit applies to each replayed round separately. With a limit of `1`, counts of `[1, 1]` fit and `[2, 0]` exceed the limit. The report includes `extra_calls_per_round` for each policy and adds `extra_call_budget_exceeded` to `blocked_by` when applicable.

Over-budget policies cannot win on the development set. If the selected policy exceeds the limit on the holdout, the final choice falls back to `direct` without another selection. This option only filters policies during offline replay. It does not restrict live `eval` requests or measure tokens or fees. Omit it for the original ranking and report format.

#### Compare fresh direct runs with verified runs

With an evaluator supporting `--baseline-for`, collect at least two independent direct runs and as many verified runs. Use the same dataset, agent, model, timeout and policy (`operations` or `all`). Set the order before looking at scores. For example, collect A1 and A2 with `eval --baseline-for operations` and B1 and B2 with `eval --verified operations`. Pass each scorecard next to its original case records in round order.

```bash
icode rsi compare --dataset ./dev.json --baseline-runs A1/scorecard.json A2/scorecard.json \
  --verified-runs B1/scorecard.json B2/scorecard.json --json
```

`independent` measures B against A. `paired` measures B against its own unverified drafts. A repair on the same draft can coincide with no gain over fresh direct runs. The report shows passes, one-based `perfect_rounds`, per-round extra verification calls and case IDs with a net increase or decrease in passes. `strict_gain` requires more passes every round and no net case regressions. A tie at full marks still fails this test.

If any run records session usage, `compare` adds `session_usage.baseline` and `session_usage.verified` in round order. A draft and its verified answer share one session. Read `observed_attempts` and `missing_attempts` before comparing token sums. A completely unmetered round shows `null` for token counts (`unknown` in text). A provider may report only `total_tokens`, so it can differ from `input_tokens` plus `output_tokens`. The cache subtotal covers only `cache_reported_attempts`. A reported zero is distinct from an unknown count. These counters do not establish the full bill.

`session_usage.input_pairs_per_round` matches case IDs within each pair of rounds. `comparable` counts pairs with positive input counts on both sides. `different` counts unequal values among them, even when round totals agree. `unknown` counts the remaining pairs, including zero inputs that may indicate a missing breakdown. Token counts alone cannot establish whether model inputs were identical.

If any run records model HTTP activity, `model_http.baseline` and `model_http.verified` show each round’s `observed_attempts` and `missing_attempts`. The subtotals count requests prepared by the client (`prepared`) and responses with headers (`headers_received`), including HTTP errors. A round with no observations shows `null` (`unknown` in text) for both. Zero headers after a recorded request is a measured zero.

`model_http.pairs_per_round` counts case IDs observed on both sides (`comparable`) and all remaining IDs (`unknown`). Among comparable pairs, `different_prepared` and `different_headers_received` count cases with unequal values, even when the round totals match. A single case attempt can involve several model calls, redirects or retries. These counts cannot establish retry counts, completed responses or charges.

`compare` and `compete` validate any usage claims against the digest-bound single-attempt records, including holdout runs. Inconsistent evidence is rejected. Usage does not affect scores or rankings. By default, reports keep their original format if no run includes usage.

You can repeat `--baseline-runs`, `--verified-runs`, `--runs` and `--holdout-runs`. Each flag collects all its paths in the order supplied. For example, `--runs A --runs B C` means `--runs A B C`. Every round counts, and duplicate runs are rejected.

To require complete HTTP evidence, add `--max-model-http-per-case N` to `compare` or `compete`. Use a positive integer. For example, `--max-model-http-per-case 3` accepts up to three prepared requests per case in every round, including those without response headers. The check covers both direct and verified runs in `compare`, and development and any holdout runs in `compete`. A missing observation or a single case over the limit rejects the entire report. No case is dropped and no alternative policy is selected.

A successful report shows the limit (`max_model_http_per_case`) and the highest recorded count for one case in one round (`peak_model_http_per_case`). This offline check cannot stop live requests or prevent charges.

`pairing_sensitivity` checks whether the order of independent runs matters. For each possible one-to-one pairing, consider its smallest round gain. `worst_gain_lower_bound` and `worst_gain_upper_bound` give the lowest and highest such values. For example, with A passing 2 and 3 cases and B passing 3 and 4, the observed gains are +1 and +1. The bounds are 0 and 1, so another order can produce a tie.

`round_gain_depends_on_order` is true when only some pairings give a positive gain in every round. A net case regression blocks strict gain in every order. `strict_gain_for_all_pairings` and `strict_gain_depends_on_order` tell you whether all or only some pairings satisfy the full rule. The report keeps your original order and `independent.strict_gain`. Each draft stays paired with its own verified answer.

Use `independent.reliability` to tell whether a higher score also means more repeatable results. Each case appears once, grouped by its pass frequency before and after verification. `always`, `sometimes` and `never` describe only the supplied rounds. For example, `always_to_never` lists cases that passed every independent baseline run and failed every verified run. Check `paired.reliability` to compare the original drafts with their own verified answers. Text output shows counts for observed transitions. Use `--json` for sorted case IDs. These groups do not change the gain or selection criteria.

`leave_one_out` drops one case from every round at a time, keeping the original order and the full report unchanged. IDs with identical prompt text are omitted together. Case and whitespace matter. Every remaining ID retains its own regression check. For both `independent` and `paired`, `all_rounds_positive_count` counts omissions that leave a positive gain in every round. `no_regression_count` counts omissions with no net loss on any remaining case. `strict_gain_count` counts omissions satisfying both conditions.

`leave_one_out.independent.strict_gain_for_all_pairings_count` counts omissions that preserve a strict gain under every one-to-one pairing of the independent rounds. After each omission, the lowest verified pass count must exceed the highest direct pass count and no remaining case may regress in total. For example, direct scores of 1 and 2 against verified scores of 2 and 3 win in the original order. Swapping the rounds allows a tie, so this omission does not count. The diagnostic leaves the original verdict unchanged.

`strict_gain_for_all_omissions` means every omission passes. `strict_gain_lost` means the full comparison passed but dropping at least one case breaks the win. For example, three successful omissions out of four mean one case is essential to that win, however many times it was sampled. With fewer than two distinct prompts, `omissions` is zero and both results are `null`.

When several distinct prompts encode the same validated table, `protocol_leave_one_out` repeats the check with all versions of each table omitted together. `exact_prompts` counts distinct prompt strings and `groups` counts the resulting groups. For example, two row orders of one schedule plus an unrelated prompt give three exact prompts and two groups. If only the schedule benefits, dropping either copy alone can hide the loss of the gain when both copies are dropped.

This additional check covers Chinese resource selection and the table rules above for `stock_v1`, `queue_v1`, `parallel_v1`, `ledger_v1` and `selection_v1`. Free text, unknown schemas and invalid tables still require exact text matches. Each remaining case ID keeps its own regression check. With one group left before omissions, `omissions` is zero and both results are `null`. The section appears only if grouping reduces the number of distinct prompts. Scores and `leave_one_out` stay unchanged.

Comparison requires matching execution and dataset digests, distinct run and session IDs, and complete single-attempt records with declarative text checks. Plain evaluations lack the required metadata. Digests check consistency but cannot establish sampling independence. This offline report neither selects a policy nor establishes statistical significance. A valid comparison exits successfully even with regressions. Keep case IDs and reports private as appropriate.

Read `verification.checked_per_round` and `changed_per_round` alongside the scores. A solver can check a correct answer without changing it. Unrecognized prompts and unsuccessful route extractions are listed under `unchecked_by_reason`. `corrected` and `introduced` count transitions between failing and passing answers on the same drafts. When no answer changed, a higher independent score cannot be attributed to verification.

Read `attribution` to check what accounts for a positive independent score difference in each round. The same difference can be computed two ways.

- Add `draft_gain_per_round` (draft passes minus independent baseline passes) to `corrected_per_round` minus `introduced_per_round`. The last two terms give the same-draft gain.
- Add `checked_gain_per_round` and `unchecked_gain_per_round`. Both compare final passes with baseline passes for the same cases, grouped by whether verification completed **in that round**.

`unchecked_decisive_rounds` lists rounds where the independent gain was positive but the checked cases alone tied or lost. For example, two repairs can bring checked cases up to a tie while one better unchecked draft accounts for the entire independent gain. `gain_without_net_correction_rounds` lists independent wins where corrections did not outnumber new errors. Both lists use one-based round numbers. These diagnostics leave `strict_gain` unchanged and do not establish a causal effect or generalization.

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
