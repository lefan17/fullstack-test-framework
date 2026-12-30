# data/llm_eval/ · LLM / Agent 评测样例数据

**这里的每一行都是手工构造的合成演示数据，不是真实模型的输出、也不是真实人工标注。**
它们只用来演示 `qaplat eval` 三层判定（规则检查 / judge 校准 / Agent 轨迹）的输入格式与
门禁行为，任何数字都不能当成对某个模型的评测结论引用。

| 文件 | 行数 | 内容 | 用在哪一层 |
| --- | --- | --- | --- |
| `golden_dataset.jsonl` | 10 | golden 集：`id` / `prompt` / `reference` / `checks` / `tags` | `eval answers`（--dataset） |
| `answers.jsonl` | 10 | 模型答案：`id` / `answer`（qa-01..qa-09 通过，qa-10 失败） | `eval answers`（--answers） |
| `judge_verdicts.jsonl` | 20 | 一个**宽松** judge 的判定：把 h-11 这条人工判 fail 的样本判成了 pass | `eval calibrate`（--judge） |
| `judge_verdicts_strict.jsonl` | 20 | 一个**严格** judge 的判定：只漏掉 h-10 一条 pass | `eval calibrate`（--judge） |
| `human_labels.jsonl` | 20 | 人工标签：h-01..h-10 为 pass，h-11..h-20 为 fail | `eval calibrate`（--human） |
| `agent_traces.jsonl` | 6 | Agent 轨迹：t-01..t-05 成功，t-06 调用了禁用工具 `delete_order` | `eval trajectories`（--traces） |

## 样例能演示出什么

- `eval answers`：9/10 通过 = 90.0% ≥ 80% → 达标（退出码 0）；失败的 qa-10 同时命中两条
  check，证明「不在第一条失败处短路」。
- `eval calibrate`（宽松 judge）：TP=9 FP=1 TN=9 FN=1，一致率 90.0%、kappa=0.800（较强一致），
  但漏放率 10.0% > 5.0% → **未达标**（退出码 1）。这一条是整套设计想说的重点：
  **kappa 看着很高，不代表 judge 能当门禁。**
- `eval calibrate`（严格 judge）：TP=9 FP=0 TN=10 FN=1，一致率 95.0%、kappa=0.900，
  漏放率 0.0% → 达标（退出码 0）。
- `eval trajectories`：5/6 成功 = 83.3% ≥ 80% → 达标（退出码 0），失败轨迹 t-06 的原因写明
  「调用了禁用工具：delete_order」。

字段定义、指标公式与门槛理由见 [`docs/platform-llm-eval.md`](../../docs/platform-llm-eval.md)。
