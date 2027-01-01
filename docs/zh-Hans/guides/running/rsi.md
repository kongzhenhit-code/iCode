# RSI 实验（实验性）

RSI（Recursive Self-Improvement）是一套**实验性离线优化闭环**：使用固定评测集为智能体配置打分，由优化模型提出小范围改动，仅在分数严格提升时采纳候选，最后导出 YAML 供人工审阅。

目前 RSI **仅支持命令行**（`icode rsi …`），没有 TUI 或 ACP 入口。任务数据保存在 `<config_dir>/rsi/tasks/`（macOS/Linux 默认为 `~/.chrys/rsi/tasks/`），与聊天会话和工作流会话相互独立。

> **警告**：评测与优化均以无交互模式运行，**不会弹出工具审批提示**（与 `icode run` 相同）。导出的智能体配置在投入使用前务必人工审阅。

## 工作流程

```text
  数据集 JSON           基线智能体配置
       │                       │
       ▼                       ▼
  dataset validate ──► create 任务 ──►（可选）eval 基线
                                          │
                                          ▼
                                      optimize
                          ┌───────────────┴───────────────┐
                          │  给基线打分                   │
                          │  提出白名单改动               │
                          │  门控验证（快速拒绝→全量确认）│
                          │  分数严格提升才采纳           │
                          └───────────────┬───────────────┘
                                          │
                                     get / tree
                                          │
                                          ▼
                                 审阅 → install（导出）
```

| 阶段 | 说明 | 常用命令 |
| --- | --- | --- |
| 准备用例 | 编写提示词与断言/判分脚本 | 编辑数据集 JSON → `dataset validate` |
| 创建任务 | 初始化独立任务目录并绑定数据集 | `create --dataset …` |
| 基线打分（可选） | 优化前查看当前智能体表现，或复测导出结果 | `eval --task …` / `eval --dataset …` |
| 迭代优化 | 多轮基线 → 改动 → 门控 → 采纳/拒绝 | `optimize` |
| 查看分析 | 查看分数、演进树与候选 YAML | `get` / `tree` |
| 导出配置 | 将最佳候选导出为 YAML（不会热加载） | `install` |

## 使用步骤

### 1. 编写数据集

按 `chrys-rsi.dataset.v1` 格式创建 JSON 文件（结构见[数据集格式](#数据集格式chrys-rsidatasetv1)）。每个用例包含 `prompt` 以及 `evaluation.expect` 断言或本地判分脚本 `script`。

涉及代码仓任务时，可通过 `workdir` 指定种子目录。源目录按只读处理，RSI 会为每个用例在系统临时目录中隔离出一份独立副本或私有 Git 克隆，不会修改原仓库。若系统默认临时目录空间不足，可通过环境变量 `TMPDIR`（Windows 为 `TEMP`）指定其他位置。

编写 `prompt` 时不要直接泄露待检查的期望字符串或答案，否则基线可能侥幸通过，导致优化失去方向。

### 2. 校验数据集

创建任务前先检查数据集格式：

```bash
icode rsi dataset validate ./suite.json
```

### 3. 创建任务

```bash
icode rsi create \
  --name live-probe \
  --max-iterations 2 \
  --dataset ./suite.json \
  --instruction "Append the missing requirements so the checks pass. Do not replace existing instructions."
```

命令会输出形如 `rsi-…` 的任务 ID，并将数据集与种子目录快照保存到任务目录中。`--instruction` 是给优化模型的指导说明（用于约束改动方向），而非评测用例的用户提示词；`--max-iterations` 为 `optimize` 的默认轮数上限。

### 4. 基线打分（可选）

正式优化前，可先对当前智能体配置跑一次评测（也可以直接跳到 `optimize`，优化会自动先跑基线）：

```bash
icode rsi eval --task rsi-<id> -a Code -m <model>
```

使用 `--profile` 替代 `-a` 可直接评测磁盘上的 YAML 文件，常用于在未参与优化的留出数据集上复测导出结果：

```bash
icode rsi eval --dataset ./held-out.json --profile ./candidate.yaml -m <model>
```

命令会输出 `passed=N/M` 和 `errored=K`。环境或模型调用失败以及超时用例会自动重试一次，以第二次结果为准：

- **`errored`**：模型/服务商错误或工作目录准备失败；计入未通过，解读分数前应先排查。
- **`case_timeout`**：两次均达到 `--timeout` 上限，归类为失败。
- **`agent_error`**：智能体自身中止（如超出上下文窗口、被内容策略拒绝或在无交互模式下向用户提问），不重试。
- **`judge_tampered`**：智能体修改了任务目录中的判分文件，RSI 会自动还原并判该用例失败。

> 如果用例提供了 `fixture`，也可以通过 `icode rsi eval --task rsi-<id> --stub` 进行不调用模型的干跑检查。若指定 `--out DIR`，输出目录须位于 Git 仓库和种子源目录之外。

#### 在判分前执行核验

给实时 `eval` 或带 `--agent` 的 `optimize` 加上 `--verified`。智能体会先生成原答，再由本地程序按题面独立计算。只有程序能识别规则并完成计算时才会替换有误的文本。判分器最后运行，不参与选择。核验不执行模型提供的代码。已有文件和工具的副作用不会因答案纠正而撤销。

| 选项 | 可以核验的任务 |
|---|---|
| 不加选项 | 直接使用原答 |
| `--verified operations` | 批次库存、抢占式工单队列、版本化流水汇总、有限资源组合选择 |
| `--verified routes` | 单车、单日、至多 8 站的时间窗与费用优化 |
| `--verified all` 或 `--verified` | 同时启用上述两组规则 |

这些核验器只支持能完整解析的规则和表格。路线题会把题面再发给当前答题模型一次，提取结构化约束。程序对照原文检查站点、矩阵、时间和费用，枚举合规顺序，按目标和并列规则排序。提取有误或任务超出支持范围时保留原答。提取服务异常会阻止优化器把该次比较视作改进。核验与答题共用该次尝试的时间预算。模型调用量可能增加。

本地计算也支持完整的 JSON 输入。以下批次库存示例依次收到 10 件、发给两个客户共 7 件，返回 `0|5|2|K:3`，分别表示报废数、两名客户的实发数和期末库存。

```json
{"schema":"stock_v1","customers":["P","Q"],"rows":["1 K:7:10 2 1","2 - 3 1"]}
```

任务目录会按策略保存独立的最优配置。用相同的 `--verified` 选项运行 `install` 才能取出该策略的候选。导出的 YAML 只含助手配置，以后仍需在 RSI 命令中显式启用核验。普通对话不受影响。

#### 用同一批原答比较策略

使用可信的纯文本开发集。在 Bash 中把每轮结果写入独立的仓库外目录。评测有未通过题时可能返回 1，仍会生成完整计分卡。不要选择性删除失败轮次。

```bash
for round in 1 2 3; do
  icode rsi eval --dataset ./dev.json --profile ./agent.yaml -m my-model \
    --verified all --out "../eval-$round" --json
done
icode rsi compete --dataset ./dev.json --runs ../eval-{1,2,3}/eval-*/scorecard.json --json
```

所有核验轮次和保留集必须使用同一版核验规则。若评分卡带有 `verifier_revision`，每条核验记录都必须带有相同版本，包括未修改原答的记录。旧记录可以单独成组回放，但同题实际分派或规则标记有冲突时会被拒绝。这些检查无法证明未标版本的核验器完全一致。独立直答不带核验版本。

某轮核验失败时，可按错误中的分组和轮号找到对应的评分卡。轮号从 1 开始，按命令行传入顺序计算。例如，`holdout round 2` 表示第二份保留集评分卡。若记录版本较新或求解器选择不一致，请保留原始记录，使用生成它的核验器版本回放。无版本标记的旧记录无法确定具体构建版本。

`compete` 和 `compare` 均拒绝带 `workdir` 的任务。数据集摘要只包含所声明的路径，无法确认模型运行时实际读取的文件内容。普通评测仍支持这些任务。

默认情况下，`compete` 需要至少两轮完整的 `--verified all` 运行，以及每份计分卡旁的 `cases.jsonl`。只接受声明式文本检查，拒绝脚本、文件检查、重复会话和重试。保留 `cases.jsonl` 时注意其中含题面、模型原答、核验结果和可能的路线参数。避免发布私有数据。

程序固定直接作答、只核验运营题、只核验路线和全部核验四套策略，用相同原答分别计分。程序按整套题选择一个策略，不按单题挑选答案。每轮总通过数都高于原答、且无单题累计通过次数下降才可胜出。优先比较最差一轮的增益，再比较总增益、额外模型调用量和策略复杂度。没有合格策略时返回 `direct`。输出中的 `diagnostics` 按实际核验结果汇总纠错、误改和剩余错误。旧计分卡没有文件摘要时 `evidence_bound` 为假，不能与带摘要的轮次混用。不同模型、配置和数据来源应分别评估。最后用独立保留题重新运行胜出的策略。此命令只给出建议，不自动安装。

如需避免路线提取的额外模型调用，请在开发集和保留集的**每一轮** `eval` 以及 `compete` 命令中都指定 `--verified operations`。模型仍会生成原答，核验在本地执行，路线题保留原答。回放只比较 `direct` 和 `operations`，沿用相同的胜出条件，不接受不同核验策略的记录混用。

```bash
for round in 1 2 3; do
  icode rsi eval --dataset ./dev.json --profile ./agent.yaml -m my-model \
    --verified operations --out "../local-$round" --json
done
icode rsi compete --verified operations --dataset ./dev.json --runs ../local-{1,2,3}/eval-*/scorecard.json --json
```

如需复核 `all` 记录的选择结果，用同一模型和配置对全新的 `./holdout.json` 重复第一段评估循环，输出目录改成 `--out "../held-$round"`。然后同时传入两个保留集参数。

```bash
icode rsi compete --dataset ./dev.json --runs ../eval-{1,2,3}/eval-*/scorecard.json \
  --holdout-dataset ./holdout.json --holdout-runs ../held-{1,2,3}/eval-*/scorecard.json --json
```

每组至少需要两轮带有两项摘要的完整评测记录，两组的核验策略必须相同。数据集、运行和会话 ID 均不可跨组复用。程序会对题面进行 Unicode 规范化、忽略大小写并合并多余空白，拒绝两组之间重复的题面。对含字符串 `schema` 字段、数字只用整数表示的 JSON 对象，程序还会比较解析后的内容。改变缩进、调整对象键顺序或使用字符转义都不能使开发题变为新题。包含重复键或不支持的数字时只做文本检查。

对于通过输入校验的表格，打乱 `stock_v1`、`queue_v1`、`parallel_v1` 或 `ledger_v1` 的 `rows` 行序、改变行内字段间的分隔空白，仍算重复。台账的列名与每行对应数据一起移动也算重复，单独调换列名可能改变题意。`selection_v1` 只忽略 `items` 的排列顺序。检查保留重复行次数和其他数组的顺序，包括客户列表、容量向量、同分优先级等。此步骤只检查输入结构和排序键，无法判断是否存在可行解或各组最终名单能否填满。语义相同的改写仍需人工排查。

在 `parallel_v1` JSON 中，优先级与到达时间均相同的工单按唯一数字编号决定先后，工作时段保留声明顺序。编号重复、数字补零或另加派单规则时不做行重排比较。`queue_v1` 的优先级和到达时间同时相同会导致顺序不明确，此时保留原行序。合法的优先级和工时数字加前导零仍是同一道排队题。

中文资源组合选择题在相同规则下调换项目行序仍算重复。若当前解析器支持 CSV 和 Markdown，空白分隔、CSV 和 Markdown 三种表格中的相同项目也算同一道题。检查保留逐行规则原文，包括资源名称和约束，按代号比对每个项目的全部数值。最多检查 18 个项目、16,384 个字符。改写规则或在中文与 JSON 之间转换的题目仍需人工复核。

如果任一计分卡或单题核验记录带有 `execution_sha256`，两组所有计分卡和每题核验记录都必须包含相同的 64 位小写十六进制摘要。报告只列出一次该摘要。全部省略该字段的旧记录仍可一起比较，此时请手动核对答题模型、配置、推理强度和超时设置。

保留集只比较开发集选出的 `development_winner` 和 `direct`。所选策略必须每轮通过数均高于原答，且没有单题累计通过次数下降。否则最终 `winner` 回退为 `direct`，不再补选。查看 `holdout.status` 可区分确认通过（`confirmed`）、未通过（`rejected`）和开发集没有合格候选（`no_candidate`），原因见 `holdout.blocked_by`。`policies` 与 `holdout.policies` 均列出每轮通过数、额外调用总数和每轮都通过的题数（`passed_all_rounds`）。

两种 `compete` 命令都可加上 `--max-extra-calls-per-round N`。上限为非负整数，例如 `0` 表示只允许无需额外模型调用的核验策略。上限逐轮计算。设为 `1` 时，`[1, 1]` 符合要求，`[2, 0]` 则超限。报告用 `extra_calls_per_round` 列出各策略每轮的额外调用次数，超限时在 `blocked_by` 中标记 `extra_call_budget_exceeded`。

开发集超限的策略不能胜出。锁定策略在保留集超限时，最终结果回退到 `direct`，不再补选。这个参数只用于离线回放时筛选策略，不限制实时 `eval` 请求，也不衡量词元消耗或费用。省略时沿用原有排序和报告格式。

#### 对照独立直答与核验结果

使用支持 `--baseline-for` 的评测器，独立生成至少两轮直答和相同轮数的核验结果。固定数据集、Agent、模型、超时和策略（`operations` 或 `all`），看分数前先确定轮次顺序。例如，A1、A2 使用 `eval --baseline-for operations`，B1、B2 使用 `eval --verified operations`。保留每张评分卡旁的原始答题记录，按轮次传入路径。

```bash
icode rsi compare --dataset ./dev.json --baseline-runs A1/scorecard.json A2/scorecard.json \
  --verified-runs B1/scorecard.json B2/scorecard.json --json
```

`independent` 比较 B 与独立直答 A，`paired` 比较 B 与核验前的同份原答。纠正原答错误时，独立对照仍可能持平。报告列出通过数、满分轮次 `perfect_rounds`（从 1 开始）、每轮核验额外调用数，以及通过次数净增或净减的题号。只有每轮都多通过至少一题，且没有任何题的通过次数净减时，`strict_gain` 才为真。满分持平也不满足此条件。

任一轮有会话用量时，`compare` 会按轮次列出 `session_usage.baseline` 和 `session_usage.verified`。原答与核验结果共用一次会话。比较令牌小计前，先核对观测次数 `observed_attempts` 和缺失次数 `missing_attempts`。整轮缺失时，令牌数为 `null`（文本显示 `unknown`）。服务商可能只报告 `total_tokens`，因此总量可与 `input_tokens`、`output_tokens` 之和不同。缓存小计仅覆盖 `cache_reported_attempts` 次有记录的尝试，已报告的零与未知值分开列示。无法据此计算完整费用。

`session_usage.input_pairs_per_round` 按同轮同题号配对。`comparable` 统计两侧输入计数均为正数的题数，`different` 统计其中计数不同的题数，即使整轮总量相同也能看出差异。其余记入 `unknown`，包括输入为零但可能缺少分项的情况。仅凭计数无法判断模型收到的内容是否相同。

任一轮记录了模型 HTTP 活动时，`model_http.baseline` 和 `model_http.verified` 会逐轮列出观测次数 `observed_attempts` 和缺失次数 `missing_attempts`。小计包括客户端准备请求的次数 `prepared` 和收到响应头的次数 `headers_received`，后者包含 HTTP 错误响应。整轮没有观测时，两项均为 `null`（文本显示 `unknown`）。已观测到请求准备但未收到响应头时，后者为零。

`model_http.pairs_per_round` 按同轮同题号配对。两侧都有观测的题数记入 `comparable`，其余记入 `unknown`。在可比题中，`different_prepared` 和 `different_headers_received` 分别统计两项计数不一致的题数，整轮合计相同也能看出差异。一次作答可能涉及多次模型调用、重定向或重试。无法据此判定重试次数、响应是否完整或实际费用。

`compare` 和 `compete` 会用已绑定摘要的单次作答记录核对用量，保留集也要核对。证据不一致时拒绝比较。用量不影响判分或排名。默认情况下，所有轮次均无用量时保留原报告格式。

`--baseline-runs`、`--verified-runs`、`--runs` 和 `--holdout-runs` 均可重复指定。每个参数按输入顺序合并其全部路径。例如，`--runs A --runs B C` 等同于 `--runs A B C`。所有轮次都参与核对，重复的运行记录会被拒绝。

需要完整的 HTTP 记录时，可给 `compare` 或 `compete` 加上 `--max-model-http-per-case N`，其中 N 为正整数。例如，`--max-model-http-per-case 3` 要求每轮每题准备请求的次数最多为三次，未收到响应头的请求也计入。该检查覆盖 `compare` 的独立直答与核验记录，以及 `compete` 的开发集与所提供的保留集。任一题缺少观测或超限都会拒绝整份报告，不剔除题目，也不改选其他策略。

通过检查后，报告会列出上限 `max_model_http_per_case` 与所有轮次中单题的最高观测值 `peak_model_http_per_case`。该检查仅复核已有记录，无法拦截实时请求或阻止扣费。

`pairing_sensitivity` 检查独立轮次的配对顺序是否影响结论。每种一一配对方式都有一个最小轮次分差。`worst_gain_lower_bound` 和 `worst_gain_upper_bound` 分别表示这些分差的最小值和最大值。例如，A 两轮通过 2、3 题，B 两轮通过 3、4 题，原顺序下两轮均多通过 1 题。下界为 0，上界为 1，说明换个顺序可能有一轮打平。

仅部分配对能让每轮分差都为正时，`round_gain_depends_on_order` 为真。若任一题的累计通过次数减少，所有配对都无法满足严格提升条件。`strict_gain_for_all_pairings` 和 `strict_gain_depends_on_order` 分别表示全部配对或仅部分配对满足完整判据。报告保留输入顺序和原始 `independent.strict_gain`，每份草稿始终与自身的核验结果配对。

用 `independent.reliability` 检查分数提高后哪些题能稳定答对。每道题只归入一组。`always`、`sometimes` 和 `never` 分别表示在本次提供的轮次中全部通过、部分通过和从未通过。例如，`always_to_never` 列出独立基线每轮通过、验证后每轮都失败的题。若要对照同一份草稿和它的验证结果，查看 `paired.reliability`。普通输出显示出现过的各组题数，加 `--json` 可查看排好序的题目 ID。这些分组仅供复查，原有增益判定和选择规则保持不变。

`leave_one_out` 每次从所有轮次中去掉同一题，保留原有配对顺序和完整报告的判定。题面文本完全相同的多个 ID 一起去掉。大小写和空白不同的题面分开统计。剩下的每个 ID 仍独立判定是否退步。对 `independent` 和 `paired` 分别统计去掉一题后仍满足条件的方案数。`all_rounds_positive_count` 表示每轮分差都为正的方案数，`no_regression_count` 表示剩余各题累计通过次数均未减少的方案数，`strict_gain_count` 表示同时满足两项的方案数。

`leave_one_out.independent.strict_gain_for_all_pairings_count` 统计去掉一题后，在独立轮次的所有一一配对下都严格领先的方案数。每次删除后，核验端最低单轮通过数须高于直答端最高单轮通过数，且剩余各题均无累计退步。例如，删题后直答两轮通过 1、2 题，核验通过 2、3 题。原顺序下每轮都多通过一题，交换轮次会打平一次，因此这次删题不计入新指标。该诊断不改变原始判定。

`strict_gain_for_all_omissions` 为真表示去掉任意一题仍严格领先。`strict_gain_lost` 为真表示原本严格领先，但去掉某题会使结论失效。例如，四题中有三种去除方案仍然通过，说明有一道题对这次胜出不可或缺，无论它被重复评测了多少轮。不同题面少于两个时，`omissions` 为 0，两组诊断均为 `null`。

多个不同题面表示同一张通过校验的表格时，`protocol_leave_one_out` 会把同一表格的所有版本作为一组，一次去掉整组后复算。`exact_prompts` 是不同题面原文数，`groups` 是合并后的组数。例如，同一排班的两种行序加一道无关题，共三个题面、两个组。若仅排班题受益，单独去掉任一版本仍可能领先，同时去掉两个版本就会失去优势。

这项补充诊断覆盖中文资源组合选择题，并沿用上文中 `stock_v1`、`queue_v1`、`parallel_v1`、`ledger_v1` 和 `selection_v1` 的表格规则。自由文本、未知协议和无效表格仍按原文精确匹配。保留的每个题号仍单独检查退步。若合并后仅有一组，证据不足，`omissions` 为 0，两组结果均为 `null`。只有合并使题面数减少时才会出现这项诊断。原始分数和 `leave_one_out` 保持不变。

对照要求执行配置和数据集摘要一致，运行及会话 ID 无重复，所有记录均完整、未经重试且只使用声明式文本检查。普通评测缺少所需元数据。摘要可以检查一致性，无法证明采样独立。离线报告不选择策略，不能据此断言统计显著性。只要比较有效，即使成绩下降也返回成功。注意保护可能敏感的题号与报告。

分析得分时同时查看 `verification.checked_per_round` 和 `changed_per_round`。核验器可能确认答案正确并原样保留。未识别的题目和未能完成路线提取的原因列在 `unchecked_by_reason` 中。`corrected` 统计同一份原答从失败变为通过的次数，`introduced` 统计反向变化。若没有改动任何答案，独立对照分数更高也不能归功于核验。

查看 `attribution` 可以判断每轮独立对照的分差来自哪些题。以下两种算法应得到相同的分差。

- 将 `draft_gain_per_round`（原答通过数减去独立基线通过数）加上 `corrected_per_round`，再减去 `introduced_per_round`。后两项之差就是同一份原答上的净收益。
- 将 `checked_gain_per_round` 与 `unchecked_gain_per_round` 相加。按**当轮**是否完成核验分组，每组都在同一批题上用最终通过数减去独立基线通过数。

`unchecked_decisive_rounds` 列出独立对照总分领先、已核验题目却仅打平或落后的轮次。例如，修正两题后已核验组刚好追平，全部领先分数来自未核验组多答对的一题。`gain_without_net_correction_rounds` 列出独立对照领先、纠错次数却不多于引入错误次数的轮次。两份列表均从第 1 轮开始编号。这些诊断不会改变 `strict_gain`，也不能证明因果关系或泛化能力。

### 5. 运行门控优化

```bash
icode rsi optimize rsi-<id> --agent Code -m <model> --epochs 2 --timeout 180
```

每次 `optimize` 运行按以下流程执行：

1. **基线打分**：真实用例评测必须传入 `--agent`（可再配合 `--profile` 用本地 YAML 覆盖基线配置）；省略 `--agent` 时用例评测走模拟（stub）模式，但只要传入 `--optimizer-model` 仍会调用真实模型提出改动（同时省略 `--agent` 和 `--optimizer-model` 才完全不调用模型）。若基线存在 `errored` 用例，优化会中止并报错。
2. **提出改动**：优化模型根据失败摘要和本轮已采纳/已拒绝的历史记录，仅从以下三类白名单改动中提出修改：
   - `append_instructions`：在原有指令末尾追加内容（不覆盖原指令）
   - `upsert_inline_skill`：新增或更新内联 Skill
   - `remove_inline_skill`：移除内联 Skill
3. **生成候选**：将修改后的候选配置写入 `<task>/run/candidates/<run>-epoch-N/`。
4. **门控验证**：先只重跑当前未通过的用例（快速拒绝）；若合并分数优于当前最佳，再跑完整评测集确认无回归后才采纳。候选用例若发生环境错误（`errored`），该轮记为 `inconclusive` 且不采纳。
5. **终止条件**：达到 `--epochs` 上限、拿到满分（`perfect=True`），或优化模型主动返回空改动列表时结束。

常用参数组合：

```bash
# 分别指定优化模型与被测智能体模型
icode rsi optimize rsi-<id> --agent Code --optimizer-model <proposer> -m <tester>

# 基于本地 YAML 文件作为基线
icode rsi optimize rsi-<id> --agent Code --profile ./base.yaml -m <model>
```

> 传入 `--agent` 时，若基线智能体配置绑定了有效的 `model.profile_id`，用例评测始终优先使用该绑定模型；仅在未绑定模型时才使用 `-m` 指定的模型（省略 `-m` 则使用当前默认模型）。同一任务多次运行 `optimize` 时，`run/best.json` 会在同类且同基线的运行打平或更高分时更新，在同类运行更换基线或从模拟切换到真实评测时也会被替换（已有真实评测结果时，后续模拟运行即使换了基线也不会覆盖原指针）；执行 `install` 前请核对 `icode rsi get` 中的 `last_optimize_install_candidate`（对应 `optimize` 输出中的 `install_candidate`，未必等于最近一次运行的 `best_candidate`）。

### 6. 查看结果

```bash
icode rsi get rsi-<id>
icode rsi tree rsi-<id>
```

也可以直接查看任务目录（默认位于 `~/.chrys/rsi/tasks/rsi-<id>/`）下的产物：

| 路径 | 含义 |
| --- | --- |
| `run/best.json` | 当前最佳已采纳候选的指针 |
| `run/candidates/<run>-…/` | 各轮候选智能体配置 YAML 与 `mutations.json` |
| `run/analysis/<run>/epoch-N.json` | 失败摘要与该轮提议的改动 |
| `run/evaluations/<label>/eval-<id>/` | `scorecard.json`、`cases.jsonl` 与各用例的工作目录 |
| `tree.json` | 候选演进树（`ADOPTED` / `REJECTED`） |

### 7. 导出配置供审阅

RSI 不会将优化结果热加载到运行中的会话，需通过 `install` 导出后人工审阅：

```bash
# 默认导出到 <task>/export/<name>.yaml
icode rsi install rsi-<id>

# 导出到指定路径（也可通过 --candidate <run>-epoch-N 指定非最佳候选）
icode rsi install rsi-<id> --out ./candidate.yaml

# 显式写入用户 agents 目录（与内置智能体同名时会自动重命名为副本）
icode rsi install rsi-<id> --user --user-dir ~/.chrys/agents

# 覆盖已存在的目标文件
icode rsi install rsi-<id> --out ./candidate.yaml --force
```

`--out` 与 `--user` 互斥。除默认的 `<task>/export/` 路径外，覆盖已有文件均需显式传入 `--force`。

### 8. 清理任务

任务目录会保留每次评测与优化的候选及用例工作区，占用空间会随运行次数增长。不再需要时可执行清理：

```bash
icode rsi list
icode rsi delete rsi-<id>
```

## 命令一览

| 命令 | 说明 |
| --- | --- |
| `dataset validate <file>` | 校验数据集 JSON 格式，不创建任务、不调用模型 |
| `create` | 创建任务目录，可选通过 `--dataset` 绑定并快照数据集 |
| `list` / `get <task>` | 列出全部任务，或查看单个任务摘要 |
| `eval` | 运行一次评测（支持 `--task` 或 `--dataset`，以及 `-a`、`--profile` 或 `--stub`） |
| `optimize <task>` | 运行多轮门控优化闭环 |
| `tree <task>` | 打印候选演进树 |
| `install <task>` | 导出最佳或指定候选 YAML（支持 `--out`、`--user --user-dir`、`--force`） |
| `delete <task>` | 删除任务目录（其他命令正在使用该任务时拒绝删除） |

> `icode rsi --help` 中列出的 `start` 命令仅使用模拟提供方，不执行真实模型优化；真实优化请使用 `optimize`。

## 数据集格式（`chrys-rsi.dataset.v1`）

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

- **`evaluation.method`**：目前仅支持 `script_based`（暂不支持 LLM-as-judge）。仅 `prompt` 和工作目录会提供给智能体，`evaluation.*` 只用于判分。
- **`workdir`**（可选）：为用例初始化隔离工作目录。
  - `from`：绝对路径，或相对于数据集 JSON 所在目录的路径。
  - `strategy`：`copy`（默认，复制整个目录树，包括 `.env` 等被 Git 忽略的文件）或 `git_clone`（创建私有 Git 克隆，仅包含已提交内容，不含未跟踪文件和 submodule）。指向源目录外的符号链接会被拒绝。
  - `ref`（可选）：`git_clone` 时指定的分支或提交。
- **`evaluation.expect`**：支持 `response_contains`、`response_not_contains`、`response_regex`、`files_exist`、`file_contains` 和 `file_equals`。所有声明的检查均通过时用例才算通过。
- **`evaluation.script`**（可选）：须位于数据集目录内，作为可信本地代码运行（`stdin` 关闭），通过环境变量接收 `CHRYS_RSI_WORKDIR`（用例工作目录）、`CHRYS_RSI_RESPONSE_PATH`（智能体最终回复文件）和 `CHRYS_RSI_DATASET_DIR`（数据集脚本目录）。
- **`support_files`**（可选，顶层字段）：声明判分脚本依赖的辅助文件或目录（相对数据集 JSON 所在目录）。判分前 RSI 会将脚本与这些文件复制到独立临时目录运行，未列出的文件在脚本中不可见。
- **`fixture`**（可选）：仅用于 `--stub` 干跑的预设输出；真实评测时省略。

评测结果写入输出目录下的 `eval-<id>/scorecard.json` 与 `cases.jsonl`。

## 用留出集比较候选配置

本分支的 `playground/rsi/general-zh/` 提供六道示例题和独立的对比脚本。固定模型、评测集与判分规则，分别评测原版和候选版。将两份评分表传给 `python3 playground/rsi/general-zh/compare.py BASE/scorecard.json NEW/scorecard.json`。候选版默认需新增至少一道通过的题，同时没有单题退步，也没有增加重试总数。如果计划做四轮优化，可加 `--snapshot 候选目录 --epochs 4`，逐轮收紧允许的编辑数量。工具只提出复核建议。适用范围见该目录的 README。

## 演示样例：Rust 复数计算器

iCode 源码仓库的 `playground/rsi/complex-calc/` 提供了一个完整的端到端样例（需克隆源码仓库，不在安装包内，运行环境需安装 `cargo`）：

- `dataset.json`：单个编程用例，要求从零实现名为 `complex_calc` 的 Cargo 二进制程序。
- `seed/`：空种子目录。
- `check.py`：可信判分脚本，负责执行 `cargo build` 并测试各类复数运算、优先级、右结合幂运算与非法输入报错。

在仓库根目录执行以下命令即可走完整个闭环：

```bash
# 1. 校验并创建任务
icode rsi dataset validate playground/rsi/complex-calc/dataset.json
icode rsi create --name complex-calc --max-iterations 2 \
  --dataset playground/rsi/complex-calc/dataset.json \
  --instruction "Prefer clear parsing, right-associative ^, and strict rejection of malformed operator sequences. Append guidance; do not replace existing instructions."

# 2. 运行门控优化（冷编译较慢时可调大 --timeout）
icode rsi optimize rsi-<id> --agent Code -m <model> --epochs 2 --timeout 600

# 3. 查看演进树并导出候选配置
icode rsi get rsi-<id>
icode rsi tree rsi-<id>
icode rsi install rsi-<id> --out ./complex-calc-Code.yaml
```

优化输出包含 `baseline_score`、`best_score`、`best_candidate` 与 `perfect` 等摘要字段。被拒绝的轮次不会叠加到下一轮候选中（新候选始终基于当前最佳节点演进）；由于模型输出具有非确定性，若首轮未提升分数，可适当增大 `--epochs` 或重新运行。

## 注意事项与局限

- **实验性功能**：仅通过 CLI 提供；即使套件达到 `perfect=True`，也只代表通过当前评测集，切勿未经人工审阅直接用于生产环境。
- **权限与防篡改边界**：智能体在无审批模式下运行，仍具备当前系统用户的完整文件访问权限。RSI 在每个用例结束后会校验并还原任务目录内的判分文件（若被改动则判为 `judge_tampered`），但这只是一道防护而非安全沙箱。
- **样本量与复测**：每次评测中每个用例只运行一次，用例过少容易受单次随机波动影响。建议为关键能力设计多个用例，并在导出后使用 `eval --profile` 在留出数据集上复测。
- **环境一致性**：评测会继承当前环境已配置的 Hooks、MCP 服务器和 Skills；含副作用的 Hook 在每个用例、每轮都会触发。
- **敏感信息隔离**：`strategy: "copy"` 会完整复制目录中的 `.env` 等文件。请勿在种子目录存放密钥，或改用仅包含已提交文件的 `git_clone`。
