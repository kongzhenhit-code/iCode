# 中文通用助手的 RSI 离线对比

一个配置从 4/6 提高到 5/6，也可能丢掉原本能答对的日期题。这个脚本逐题对照两份 iCode 评分表，把退步的题号列出来。它独立运行，不修改上游优化器或部署配置。

## 从仓库根目录运行

需要 iCode 0.42.0 和 Python 3.11 或更高版本。先运行不调用模型的检查。

```sh
suite=playground/rsi/general-zh
icode rsi dataset validate "$suite/holdout.json"
python3 "$suite/test_compare.py" -v
```

要实测时，将下方的模型名和候选文件改为本地配置。两次评测会调用所选模型且无交互审批，请先检查两个 YAML 的工具权限。使用同一模型和运行设置，避免把评测题交给优化器。每次命令会输出完整的 `scorecard` 路径。

```sh
model='your-model-profile'
icode rsi eval --dataset "$suite/holdout.json" --profile plugins/general-zh/GeneralZh.yaml -m "$model"
icode rsi eval --dataset "$suite/holdout.json" --profile ./candidate.yaml -m "$model"
```

将下列示例中的路径换成两次评测打印的评分表路径。第一个参数是基线。

```sh
python3 "$suite/compare.py" BASE/scorecard.json NEW/scorecard.json
```

| 退出码 | 含义 |
| --- | --- |
| 0 | `review`，可以人工复核，尚未应用 |
| 1 | `keep_baseline`，有单题退步、新增通过数不足，或超出预算 |
| 2 | 输入无效、题集标识不一致、评测存在执行错误，或统计数据不符 |

默认 `--min-gain 1 --max-extra-attempts 0`。允许增加的尝试次数按两份评分表中所有题的 attempts 总数之差计算。这个指标只衡量重试次数，不能推算 token 费用。

## 在多轮优化中限制改动数量

参考 [Google Research 的 RRSI](https://github.com/google-research/rrsi) 和[论文](https://arxiv.org/abs/2609.24972)中逐轮收紧编辑预算的思路，脚本可在复核时检查 iCode 写出的候选快照。下面假设计划进行四轮优化，正在检查第三轮候选。

```sh
python3 "$suite/compare.py" BASE/scorecard.json NEW/scorecard.json \
  --snapshot /path/to/run/candidates/RUN-epoch-3 --epochs 4
```

四轮上限分别为 4、3、2、1 项变更。脚本从 `meta.json` 读取轮次并核对 `mutations.json`，只数该轮编辑项。单轮时上限为 1。不传这两个选项时，仅比较得分、退步与尝试次数。这是独立的候选筛选实验，未复现论文的完整提议与裁剪流程。

六道公开示例仅用于检查日期、约束、负责人、去重、依赖顺序和引文提取。做实际决策时换成未参与优化的代表性案例，多次重复评测。评分表只包含数据集和题目标识，无法证明题目正文、判分规则或候选文件相同。需另行固定其版本并核对快照来源。

## 检查多次运行和条件变化下的稳定性

一次答对可能是偶然。用固定模型和相同运行设置对基线、候选各做至少两次独立完整评测。每次都保存新生成的 `scorecard.json`，不要拿单次评测中的重试代替多次运行。以下命令只读取评分表，不调用模型。

```sh
suite=playground/rsi/general-zh
python3 "$suite/stability.py" \
  --baseline original/base/*/scorecard.json \
  --candidate original/new/*/scorecard.json
```

要检查条件变化的影响，再对 `shifted.json` 完成相同轮数的评测。这六个变体与 `holdout.json` 的题号一一对应，分别改变月份、预算、负责人、条目、依赖或有效订单。将各组实际路径代入下例。

```sh
python3 "$suite/stability.py" \
  --baseline original/base/*/scorecard.json \
  --candidate original/new/*/scorecard.json \
  --shifted-baseline changed/base/*/scorecard.json \
  --shifted-candidate changed/new/*/scorecard.json
```

- 每组分别报告始终通过、时好时坏和从未通过的题号。查看 `lost_stability` 找到原本每次通过、现在偶尔失败的题。查看变体组的 `stable_only_on_original` 找到只在原条件下稳定的题。
- 两组独立检查。任意一题通过次数降低，或任一题集的额外尝试次数超过 `--max-extra-attempts`（默认 0），都会保留基线。每组评测次数必须相同，运行 ID 不能复用。重复的题号、混合题集或存在未解决的执行错误都会被拒绝。
- 进入复核还要求至少一个题集新增始终答对的题，且该题集每轮平均新增通过数严格大于基线各轮通过数的极差。若基线三轮各通过 4、5、4 题，候选平均每轮必须多通过 1 题以上。这是本项目的保守筛选规则，不能据此推断统计显著性。
- 返回码沿用单轮工具。测试命令为 `python3 -m unittest discover -s "$suite" -p 'test_*.py'`。

设计参考了 [τ-bench 的重复运行评测](https://arxiv.org/abs/2406.12045)、[RRSI 对评测波动的处理](https://arxiv.org/html/2609.24972v3) 和 [RSI-Drift 的对照设计](https://arxiv.org/html/2612.21771v1)。这里变化的是题目输入，仅报告观察到的结果，无法代替真实环境变更测试。评分表也无法证明两次运行彼此独立，请在生成时固定题集、模型与配置版本。
