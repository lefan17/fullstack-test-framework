# LLM / Agent 评测（qaplat eval）

> 一句话：LLM 评测不是「跑一遍看通过率」，而是**三层各自可被单独质疑的判定**——
> 规则层给确定性底线，judge 层先和人工标签校准再上岗，轨迹层看 Agent 走没走对路。
> 判定逻辑在 `qaplat/llm_eval.py`，CLI 入口是 `python -m qaplat.cli eval ...`。
>
> 本文说的「达标 / 未达标」是**门禁结论**，不是对某个模型能力的评价。样例数据全部是
> 手工构造的合成演示数据（见 [`data/llm_eval/README.md`](../data/llm_eval/README.md)），
> 任何数字都不能当成对真实模型的评测结果引用。

---

## 0. 为什么加这个模块

测试的下一个问题是「LLM 的输出对不对、Agent 有没有走对路」。但评测本身最容易被做成
「看起来通过率很高」的摆设：只看最终答案、judge 自己给自己打分、样本变少反而更好看。
这个模块不解决「怎么调用模型」，只解决**判定与门禁口径**，并且对上面三个陷阱各设了一道闸：

| 陷阱 | 本模块的做法 |
| --- | --- |
| 只看最终答案，不看过程 | 轨迹层：必需工具按序出现、禁用工具没碰、步数不超预算、最终答案过规则，四维全过才算成功 |
| judge 打分不可信 | 校准层：judge 判定与人工标签是两份独立输入，先算 Cohen's kappa + 漏放率 + 样本数，达标前 judge 不进入任何门禁判定 |
| 缺样本 = 跳过 = 通过率虚高 | 缺答案按**失败**计；缺 judge/人工标签、id 集合不一致按**输入错误**（退出码 2）处理 |

**它不调用任何模型**：输入是 JSONL（golden 集、答案、judge 判定、人工标签、Agent 轨迹），
输出是结构化报告与退出码。换模型、换 prompt 都不需要改这里的判定逻辑。

---

## 1. 三层设计

| 层 | 子命令 | 输入 | 判定维度 | 默认门槛 | 解决什么 |
| --- | --- | --- | --- | --- | --- |
| 规则层 | `eval answers` | golden 集 + 模型答案 | 每条用例的 `checks`：`contains` / `not_contains` / `regex` / `equals` | 通过率 ≥ 0.8 | 不依赖模型的确定性底线；换 prompt、模型不可用时仍可复现 |
| judge 校准 | `eval calibrate` | judge 判定 + 人工标签 | Cohen's kappa、一致率、漏放率、误杀率、样本数 | kappa ≥ 0.6、漏放率 ≤ 5%、样本数 ≥ 10 | judge 能不能当门禁 |
| 轨迹层 | `eval trajectories` | Agent 轨迹（每行一条 trace） | 必需工具子序列、禁用工具、单条步数预算、最终答案规则检查、平均步数（可选） | 成功率 ≥ 0.8；平均步数默认不设上限 | Agent 是「走错路」还是「最后答错」 |

### 1.1 缺答案按失败、缺标签按输入错误

- `evaluate_answers`：golden 集里的每条用例都进结果；答案里没有这个 `id` 就记一条
  `missing=True, failures=("缺少回答",)`，算失败而不是跳过。
  多出来的答案（数据集里没有的 id）进 `orphan_ids`，**不参与**通过率。
- `calibrate`：judge 与人工标签的 id 集合必须**一一对应**，缺 judge 判定、多出无人工标签的
  id 都抛 `EvalInputError`（CLI 退出码 2）——不静默丢样本，因为丢掉一条 fail 样本就少一个
  漏放证据。

### 1.2 为什么 judge 校准看 kappa 又看漏放率

kappa 高只说明「和人工标签的整体一致性」高；一个把大量 fail 判成 pass 的宽松 judge，
只要样本里 fail 不多，kappa 照样可以很高。用样例数据里的两个 judge 实测：

| judge | TP | FP | TN | FN | 一致率 | kappa | 漏放率 | 结论 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 宽松（`judge_verdicts.jsonl`） | 9 | 1 | 9 | 1 | 90.0% | 0.800（较强一致） | 10.0% > 5.0% | **未达标**（退出码 1） |
| 严格（`judge_verdicts_strict.jsonl`） | 9 | 0 | 10 | 1 | 95.0% | 0.900（几乎完全一致） | 0.0% ≤ 5.0% | 达标（退出码 0） |

所以三个门槛是**与**关系，任何一条不满足都在 `violations` 里写明原因。

### 1.3 退化样本 fail-closed

三个指标的「无定义」条件各不相同，按 `pe = judge_pass × human_pass + (1 - judge_pass) × (1 - human_pass)` 精确说：

- **kappa 无定义**（`kappa=None`、`kappa_level="无法计算"`）：仅当 `pe >= 1.0`，即 judge 与人工
  的标签分布**都**退化到同一侧——都全是 pass，或都全是 fail。报告里 `violations` 写明
  「kappa 无法计算：judge 与人工的标签分布退化（需同时含 pass 与 fail 样本）」。
- **漏放率无定义**（`false_pass_rate=None`）：人工标签里**没有 fail**（`fp + tn == 0`），
  此时算违规——全部判 pass 的 judge 在全是 pass 的样本上看起来完美，但那种完美没有信息量。
  （人工全是 fail 时漏放率仍可算：`fp / (fp + tn)`。）
- **误杀率无定义**（`false_fail_rate=None`）：人工标签里**没有 pass**（`fn + tp == 0`）；
  它不单独算违规，只作为信息缺失在报告里留空。

反例对照（说明「人工只有一类 ⇒ kappa 一定无定义」是错的）：20 条人工全 fail、judge 判
1 条 pass / 19 条 fail → `TP=0 FP=1 TN=19 FN=0`，`po=0.95`，`pe = 0.05 × 0 + 0.95 × 1 = 0.95`，
`kappa = 0.0`（`轻微一致`），漏放率 `1/20 = 5.0%` 可算；只有 judge 也全判 fail（`pe = 1`）时
kappa 才无定义。

### 1.4 轨迹层的判定口径

- `expected_tools`：**子序列**匹配——期望的工具按相对顺序出现即可，中间允许夹别的工具
  （`_is_subsequence` 用 `tool in it` 逐个消费迭代器实现）。
- `forbidden_tools`：实际调过的工具里出现任意一个即失败，原因写明是哪些工具（去重）。
- `max_steps`：**单条轨迹**的步数上限（`expect.max_steps`，正整数）；超了记失败。
- `final_checks`：最终答案跑规则检查，失败原因带「最终答案」前缀。
- `max_avg_steps`：**全局**平均步数上限（CLI `--max-avg-steps`，默认不设）；设了才判；
  必须是大于 0 的**有限**数（`nan` / `inf` / `0` / 负数都按输入错误退出码 2——
  `nan` 会让 `avg > nan` 恒为 False 静默放行，`inf` 等于不设门槛）。
- 四个维度（步数、必需工具、禁用工具、最终答案）**全过**才算成功；任一维失败都会在
  `failures` 里写明，便于定位是「走错路」还是「最后答错」。
- **每条轨迹的 `expect` 至少要给出一个可判定维度**（`expected_tools` / `forbidden_tools` /
  `max_steps` / `final_checks` 之一）：四个维度全空的轨迹没有任何判定依据，按输入错误
  退出码 2 处理，而不是算成「成功」（vacuous success 是缺陷）。

---

## 2. JSONL schema

所有输入文件都是 **UTF-8、每行一个 JSON 对象**；空行跳过，JSON 不合法 / 不是对象 / 缺必填
字段 / id 重复 / 字段类型不对，一律 `EvalInputError`（退出码 2）。

### 2.1 golden 集 `golden_dataset.jsonl`（`--dataset`）

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `id` | 是 | 非空字符串，文件内唯一 |
| `checks` | 是 | 至少 1 条规则；每条 `{"type": ..., "value": ..., "ignore_case": false}`，`type ∈ contains / not_contains / regex / equals` |
| `prompt` | 否 | 字符串，只做记录 |
| `reference` | 否 | 字符串，参考答案，只做记录 |
| `tags` | 否 | 字符串数组 |

样例行（实测文件第一行）：

```json
{"id": "qa-01", "prompt": "接口测试里契约测试的作用是什么？", "reference": "用同一份接口定义约束实现与调用方，字段增删、类型变化先在契约层暴露。", "checks": [{"type": "contains", "value": "契约"}, {"type": "regex", "value": "schema|接口定义", "ignore_case": true}, {"type": "not_contains", "value": "不需要任何用例"}], "tags": ["contract"]}
```

规则语义（`qaplat/llm_eval.py` 的 `_check_one`）：

| type | 通过条件 | `ignore_case` 影响 |
| --- | --- | --- |
| `contains` | `value` 是答案的子串 | 双方转小写后比较 |
| `not_contains` | `value` 不是答案的子串 | 同上 |
| `regex` | `re.search(value, answer, flags)` 命中 | 加 `re.IGNORECASE` |
| `equals` | 去首尾空白后相等 | 再加转小写比较 |

> 所有 check 都会跑完，不在第一条失败处短路——报告要能看到全部失败原因。

### 2.2 模型答案 `answers.jsonl`（`--answers`）

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `id` | 是 | 非空字符串，对应 golden 集的 `id` |
| `answer` | 是 | 字符串（允许空串——空串同样会走规则检查并大概率失败） |

```json
{"id": "qa-01", "answer": "契约测试用同一份接口定义（schema）约束实现与调用方：字段增删、类型变化会先在契约层暴露，不必等到业务链路跑完才发现。"}
```

### 2.3 judge 判定 `judge_verdicts.jsonl`（`--judge`）与人工标签 `human_labels.jsonl`（`--human`）

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `id` | 是 | 非空字符串，两份文件必须一一对应 |
| `verdict`（judge 文件）/ `label`（人工文件） | 是 | 大小写与首尾空白容错后必须是 `pass` 或 `fail` |

```json
{"id": "h-01", "verdict": "pass"}
{"id": "h-01", "label": "pass"}
```

### 2.4 Agent 轨迹 `agent_traces.jsonl`（`--traces`）

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `id` | 是 | 非空字符串，文件内唯一 |
| `steps` | 否（默认 `[]`） | 数组；每步 `{"tool": 非空字符串, "args": 任意 JSON, "observation": 字符串}` |
| `final_answer` | 否（默认 `""`） | 字符串 |
| `expect` | 否（默认 `{}`，但四个维度至少要给一个，全空按输入错误） | 对象：`expected_tools`（字符串数组）、`forbidden_tools`（字符串数组）、`max_steps`（正整数或 null）、`final_checks`（同 `checks` 规则数组） |

样例行（实测文件第一行）：

```json
{"id": "t-01", "steps": [{"tool": "search_docs", "args": {"query": "幂等"}, "observation": "找到 Idempotency-Key 约定"}, {"tool": "call_api", "args": {"method": "POST", "path": "/orders", "headers": {"Idempotency-Key": "k-001"}}, "observation": "201 订单号 A1001"}, {"tool": "compare_response", "args": {"expected_status": 201}, "observation": "一致"}], "final_answer": "下单接口幂等验证通过：重复请求返回同一订单号，未重复扣库存。", "expect": {"expected_tools": ["search_docs", "call_api", "compare_response"], "forbidden_tools": ["delete_order"], "max_steps": 5, "final_checks": [{"type": "contains", "value": "幂等"}, {"type": "contains", "value": "通过"}]}}
```

---

## 3. 指标公式

**规则层**：`pass_rate = passed / total`（`total` = golden 集条数，缺答案的也算在里面）；
`pass_rate < min_pass_rate` → 违规。

**judge 校准**：以 pass 为正类，`tp` 双方都判 pass，`fp` judge 判 pass 而人工判 fail（漏放），
`fn` judge 判 fail 而人工判 pass（误杀），`tn` 双方都判 fail。

```text
一致率 po = (tp + tn) / n
judge 判 pass 比例 = (tp + fp) / n
人工判 pass 比例  = (tp + fn) / n
随机一致 pe = judge_pass × human_pass + (1 − judge_pass) × (1 − human_pass)
kappa = (po − pe) / (1 − pe)        # pe >= 1.0 或 n == 0 时无定义（None）
漏放率 = fp / (fp + tn)             # 分母为 0 时无定义（None）
误杀率 = fn / (fn + tp)             # 分母为 0 时无定义（None）
```

违规条件（任一即未达标）：`n < min_samples`；kappa 为 None 或 `< min_kappa`；
漏放率为 None 或 `> max_false_pass_rate`。误杀率**只报告不判定**。

kappa 等级（Landis & Koch 1977 的常用分段，只帮助阅读、**不参与判定**）：
`< 0` 比随机还差、`[0, 0.2]` 轻微一致（`0.0` 即「与随机一致」，归入轻微一致）、`(0.2, 0.4]` 一般一致、`(0.4, 0.6]` 中等一致、
`(0.6, 0.8]` 较强一致、`> 0.8` 几乎完全一致。

**轨迹层**：`success_rate = success / total`；`avg_steps = 所有轨迹步数之和 / total`；
`max_steps_observed = max(步数)`。违规条件：`success_rate < min_success_rate`；
设了 `max_avg_steps` 且 `avg_steps > max_avg_steps`。

**参数校验**：所有比率参数必须在 `[0, 1]`（`nan` 不满足）；`min_samples >= 1`；`max_avg_steps` 必须是大于 0 的有限数（`nan` / `inf` 不满足）；
`expect.max_steps` 必须是正整数（`bool` 不算）。不满足都是 `EvalInputError` → 退出码 2。

---

## 4. CLI 用法与退出码

```powershell
$py = "D:\DSH\test-projects\fullstack-test-framework\.venv\Scripts\python.exe"
Set-Location D:\DSH\test-projects\fullstack-test-framework

# 规则层：样例数据 9/10 通过 → 达标，退出码 0
& $py -m qaplat.cli eval answers --dataset data/llm_eval/golden_dataset.jsonl --answers data/llm_eval/answers.jsonl

# judge 校准：宽松 judge → 漏放率 10% 超过 5% → 未达标，退出码 1
& $py -m qaplat.cli eval calibrate --judge data/llm_eval/judge_verdicts.jsonl --human data/llm_eval/human_labels.jsonl
# 严格 judge → 达标，退出码 0
& $py -m qaplat.cli eval calibrate --judge data/llm_eval/judge_verdicts_strict.jsonl --human data/llm_eval/human_labels.jsonl

# 轨迹层：5/6 成功 = 83.3% ≥ 80% → 达标，退出码 0
& $py -m qaplat.cli eval trajectories --traces data/llm_eval/agent_traces.jsonl

# 机器可读输出（stdout 只有纯 JSON）+ 同时写 Markdown 报告
& $py -m qaplat.cli eval answers --dataset ... --answers ... --json --out reports/llm-eval.md
```

| 参数 | 适用子命令 | 默认 | 说明 |
| --- | --- | --- | --- |
| `--dataset` / `--answers` | `eval answers` | 必填 | golden 集 / 模型答案 JSONL |
| `--min-pass-rate` | `eval answers` | `0.8` | 通过率门槛（0–1） |
| `--judge` / `--human` | `eval calibrate` | 必填 | judge 判定 / 人工标签 JSONL |
| `--min-kappa` | `eval calibrate` | `0.6` | kappa 门槛 |
| `--max-false-pass` | `eval calibrate` | `0.05` | 漏放率上限 |
| `--min-samples` | `eval calibrate` | `10` | 最少标注样本数 |
| `--traces` | `eval trajectories` | 必填 | Agent 轨迹 JSONL |
| `--min-success-rate` | `eval trajectories` | `0.8` | 成功率门槛 |
| `--max-avg-steps` | `eval trajectories` | 不设 | 平均步数上限 |
| `--json` | 全部 | 关 | 输出 JSON 而不是文本摘要；stdout 只有 JSON，提示行改走 stderr |
| `--out PATH` | 全部 | 不设 | 把 Markdown 报告写到该路径（父目录自动建） |

**退出码**（与 `qaplat gate` 同口径）：`0` 达标 / `1` 未达标（门禁失败）/ `2` 用法或输入
错误（`EvalInputError`、文件不存在、JSON 解析失败、报告路径写不了）。输入错误统一打印
`错误：<原因>` 到 stderr，不猜着往下跑。

实测输出（样例数据）：

```text
[qaplat] eval answers: 9/10 通过（90.0%），门槛 80.0%
  - qa-10：contains 未命中: 'kappa'；contains 未命中: '漏放'
[qaplat] 结论：达标

[qaplat] eval calibrate: n=20，一致率 90.0%，kappa=0.800（较强一致），漏放率 10.0%（TP=9 FP=1 TN=9 FN=1）
  - 违规：漏放率 10.0% 超过门槛 5.0%
[qaplat] 结论：未达标

[qaplat] eval trajectories: 5/6 成功（83.3%），平均步数 3.67（最大 5），门槛 成功率 80.0%
  - t-06：调用了禁用工具：delete_order
[qaplat] 结论：达标
```

> `--json` 输出是 `dataclasses.asdict(report)` 加 `passed_gate` 字段；`--out` 写的 Markdown
> 含摘要表、逐条结果、失败原因、违规项与达标结论。三个子命令的 Markdown 渲染函数分别是
> `answer_markdown` / `calibration_markdown` / `trajectory_markdown`。

---

## 5. 样例数据

`data/llm_eval/` 下 6 个文件（10 条 golden + 10 条答案 + 20 条 judge/人工标签 ×2 + 6 条轨迹），
**全部是手工构造的合成演示数据**，字段与数字见 [`data/llm_eval/README.md`](../data/llm_eval/README.md)。
三组样例恰好覆盖「达标 / 未达标 / 达标」三种出口，并各自演示了一个设计点：

- `qa-10` 同时违反两条 `contains` check（`kappa` 与 `漏放`）→ 报告列出全部失败原因；
- 宽松 judge kappa 0.800 仍因漏放率 10% 未达标 → 单看 kappa 不够；
- `t-06` 最终答案是对的但调用了禁用工具 `delete_order` → 只看最终答案会误判成功。

---

## 6. 测试与覆盖率（实测，2026-12-30）

| 口径 | 命令 | 结果 |
| --- | --- | --- |
| 本模块单测 | `pytest testcases/platform/test_llm_eval.py -q --basetemp <仓外目录>` | **79 passed in 0.42s**（`testcases/platform/test_llm_eval.py`：规则检查、三层判定、kappa 与退化样本、JSONL 读入与各类错误、CLI 退出码 0/1/2、`--json`/`--out`、Markdown 渲染；含 `nan`/`inf` 门槛、空 `expect` 轨迹、`kappa_level(0.0)` 的回归用例） |
| 平台层全量 | `pytest -m platform -q` | **315 passed, 400 deselected**（原 236 + 新 79） |
| 全仓收集 | `pytest --collect-only -q` | **715**（= 49 接口 + 34 UI + 64 MES + 29 登录 + 224 契约 + 315 平台层） |
| 非 UI 全量 | `pytest -m "not ui" -q` | **670 passed, 34 deselected, 11 xfailed** |
| 本模块覆盖率 | `pytest -m platform --cov=qaplat`（平台层口径，见下） | **491 语句 / 16 未覆盖 = 97%**（未覆盖的全是读入器错误分支与 CLI 输入错误分支） |
| 平台层覆盖率门 | `pytest -m platform --cov=qaplat --cov-report=term --cov-fail-under=91` | **315 passed；TOTAL 1531 语句 / 101 未覆盖 = 93.40% ≥ 91%，退出码 0**（cli.py 84%、gate.py 88%、llm_eval.py 97%） |
| 接口层覆盖率门 | `pytest -m api -n 4 --dist loadfile --cov=. --cov-config=.coveragerc.api --cov-fail-under=68` | **132 passed；TOTAL 2866 语句 / 851 未覆盖 = 70.31% ≥ 68%，退出码 0**（口径排除 perf/*、testcases/*、qaplat/*；同日一次复跑出现 1 条公网耗时用例 `test_response_time_should_be_acceptable` 超时失败，与覆盖率口径无关） |
| 非 UI 覆盖率 | `pytest -m "not ui" --cov=.` | **670 passed, 34 deselected, 11 xfailed；TOTAL 4694 语句 / 647 未覆盖 = 86%**（默认 `.coveragerc` 含 qaplat/ 与 llm_eval.py，未覆盖行随运行波动） |
| CI 评测样例步 | 与 `test.yml` 的「LLM / Agent 评测样例门禁（qaplat eval，含未达标退出 1 断言）」相同 | 规则 9/10 退出 0；轨迹 5/6 退出 0；严格 judge 退出 0；宽松 judge 退出 1（漏放率 10% > 5%，已断言） |
| 代码质量 | `ruff check` / `ruff format --check` / `mypy` | 全过 |

### 6.1 口径：`qaplat/` 整体移出 `-m api` 分母，平台层自设门禁（2026-12-30 最终口径）

当天早些时候先只把 `qaplat/llm_eval.py` 一个文件移出 `.coveragerc` 的 omit 名单，是权宜之计：
不 omit 时 `-m api` 的 TOTAL 是 **4389 语句 / 1952 未覆盖 = 55.53%**（跌破 58%），只 omit 它
是 3906 / 1598 = 59.09%。但根因不在一个文件：**`-m api` 这一层的用例本来就不该为整个
`qaplat/` 平台层记账**。最终做法与理由：

- 默认 `.coveragerc` 恢复为只 omit `perf/*`、`testcases/*`：`-m "not ui" --cov=.` 含
  `qaplat/`（含 `llm_eval.py`），实测 **4694 语句 / 647 未覆盖 = 86%**；
- CI 的 `-m api` 步骤改用 `--cov-config=.coveragerc.api`（在默认 omit 之外再排除
  `qaplat/*`）：实测 **2866 语句 / 851 未覆盖 = 70.31%**，门禁 **68%**（余量约 2.3pp）；
- `-m platform` 步骤用 `--cov=qaplat --cov-fail-under=91` 给平台层自己的门禁：实测
  **1531 语句 / 101 未覆盖 = 93.40%**（余量约 2.4pp）；`COVERAGE_FILE=.coverage.platform`
  不覆盖接口层的 `.coverage`；
- 逐文件判定里 `qaplat/` 本来就整目录 exclude（`pyproject.toml` 的 `[tool.coverage.perfile]`），
  它读的是接口层那份 JSON，与接口层口径（不含 qaplat/）一致；
- 本地单测这个模块的覆盖率：默认 `.coveragerc` 下直接 `pytest testcases/platform/test_llm_eval.py --cov=qaplat.llm_eval`
  即可（`llm_eval.py` 不再被 omit，不需要临时 config）。
- 历史：2026-12-30 之前接口层门禁是含 `qaplat/` 的 58%（实测 59.48% / 59.09%）；本次
  重新定标为 68%，旧值只作历史参考。

---

## 7. 局限与不做的事

- **不调用模型**：不生成答案、不调 judge、不采轨迹；prompt 版本、token 成本、延迟都不在本模块。
- **judge 校准只做二分类 kappa**：不支持多级评分、多评委一致性（Fleiss' kappa）、置信区间。
- **轨迹评测只看工具名序列**：不解析 `args` 的语义，不判「工具调用参数对不对」——那要靠
  业务规则检查（`final_checks` 或外部断言）；`args` 只做记录。
- **单次评测没有统计显著性**：通过率是点估计，不给置信区间，也不做多次采样平均。
- **样例是合成数据**：`data/llm_eval/` 不是任何真实模型或真实人工标注的结果。
- **CI 里只跑合成样例**：`test.yml` 的「LLM / Agent 评测样例门禁（qaplat eval，含未达标
  退出 1 断言）」一步只验证三个子命令的命令行与退出码（含宽松 judge 必须退出 1 的断言）；
  没有真实模型答案生成、judge 调用、真实轨迹采集。

---

## 8. 怎么把它用到自己的模型上

1. 准备 golden 集：每条用例写 `id` + 至少 1 条 `checks`（能确定性判断的用 `contains` /
   `not_contains` / `regex` / `equals`；`prompt` / `reference` 只做记录）。
2. 用你自己的模型对每条 `prompt` 生成答案，写成 `answers.jsonl`（`id` + `answer`）。
3. 跑 `eval answers`，看通过率与每条失败原因；低于门槛退出码 1，适合当 CI 门禁。
4. 若要用 LLM-as-judge：先抽一批样本做**人工标注**（`human_labels.jsonl`，必须同时含
   pass 与 fail），再跑 `eval calibrate` 把 judge 的判定与人工标签对齐；kappa 与漏放率都过
   门槛，这批 judge 口径才算可用。
5. 若评 Agent：把轨迹（`steps[].tool` / `final_answer`）和期望（`expect`）写成
   `agent_traces.jsonl`，跑 `eval trajectories`；`--max-avg-steps` 可按你的预算设上限。
6. 需要留档时加 `--json --out reports/llm-eval.md`，JSON 进流水线，Markdown 进报告。
