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
