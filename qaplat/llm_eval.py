"""LLM / Agent 评测。

LLM 的输出不是「对不对」的二元事实，评测要拆成三层，每层都能被单独质疑：

====================  ======================================================
规则层（rule）        确定性的 ``contains`` / ``not_contains`` / ``regex`` /
                      ``equals``，给 golden 集一条不依赖模型的底线；模型
                      不可用、或只是换了 prompt 时，这一层仍然可复现
judge 层（校准）      LLM-as-judge 的判定必须先和人工标签对齐——报告 Cohen's
                      kappa、混淆矩阵、漏放率；kappa 不够或漏放率过高，这批
                      评判就不能拿来当门禁
轨迹层（trajectory）  Agent 评测不只看最终答案，还要看它走了哪条路：必需
                      工具是否按序调用、有没有碰禁用工具、步数是否超预算
====================  ======================================================

本模块**不调用任何模型**：输入是 JSONL（golden 集、答案、judge 判定、人工
标签、Agent 轨迹），输出是结构化的报告与退出码。调用模型的部分（生成答案、
当 judge）在模块之外——换模型、换 prompt 都不需要改这里的判定逻辑。

两条刻意的口径：

- **缺答案 / 缺标签按失败或输入错误处理，不跳过**。跳过会让通过率在样本变少时
  反而变好看，是评测门禁最常见的一种自欺。
- **judge 不能自己给自己打分**。judge 判定与人工标签是两份独立输入，校准通过
  之前 judge 的结论不进入任何门禁判定。

退出码与 ``qaplat gate`` 同口径：0 达标 / 1 未达标 / 2 用法或输入错误。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class Verdict(StrEnum):
    """二分类判定标签。"""

    PASS = "pass"
    FAIL = "fail"


#: 规则检查支持的类型。不在这个集合里的 type 在读入阶段就报错（fail-closed）。
CHECK_KINDS: tuple[str, ...] = ("contains", "not_contains", "regex", "equals")

#: CLI 退出码，与 ``qaplat gate`` 同口径：0 达标 / 1 未达标 / 2 用法或输入错误。
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2


class EvalInputError(ValueError):
    """输入文件不符合 schema，或门槛参数非法；CLI 把它映射为退出码 2。"""


# --------------------------------------------------------------------------- 数据模型


@dataclass(frozen=True)
class RuleCheck:
    """一条确定性的规则检查。

    ``equals`` 比较前去掉首尾空白（模型输出常带尾换行）；``ignore_case`` 只影响
    文本比较，不影响 ``regex`` 的写法。
    """

    kind: str
    value: str
    ignore_case: bool = False


@dataclass(frozen=True)
class GoldenCase:
    """golden 集里的一条用例。``checks`` 是判定依据，``prompt`` / ``reference`` 只做记录。"""

    case_id: str
    checks: tuple[RuleCheck, ...]
    prompt: str = ""
    reference: str = ""
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class TrajectoryStep:
    """Agent 轨迹里的一步：调了哪个工具、传了什么、看到了什么。"""

    tool: str
    args: Any = None
    observation: str = ""


@dataclass(frozen=True)
class TraceExpectation:
    """一条轨迹的期望。四个维度都可选（不写就不检查对应维度），但至少要写一个：
    全空的 ``expect`` 没有任何判定依据，``evaluate_trajectories`` 按输入错误处理。
    """

    expected_tools: tuple[str, ...] = ()
    forbidden_tools: tuple[str, ...] = ()
    max_steps: int | None = None
    final_checks: tuple[RuleCheck, ...] = ()


@dataclass(frozen=True)
class Trajectory:
    """一条 Agent 轨迹：步骤序列 + 最终答案 + 期望。"""

    trace_id: str
    steps: tuple[TrajectoryStep, ...]
    final_answer: str = ""
    expect: TraceExpectation = field(default_factory=TraceExpectation)


# --------------------------------------------------------------------------- 读入与校验


def _read_jsonl(path: str | Path) -> list[tuple[int, dict[str, Any]]]:
    """读 JSONL，返回 ``(行号, 对象)``；空行跳过，格式错误带行号抛 ``EvalInputError``。"""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise EvalInputError(f"读不到输入文件 {p}：{exc}") from exc
    records: list[tuple[int, dict[str, Any]]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise EvalInputError(f"{p}:{lineno}: 不是合法 JSON（{exc.msg}）") from exc
        if not isinstance(obj, dict):
            raise EvalInputError(f"{p}:{lineno}: 每行必须是 JSON 对象，实际是 {type(obj).__name__}")
        records.append((lineno, obj))
    if not records:
        raise EvalInputError(f"{p} 没有任何记录")
    return records


def _require_id(obj: Mapping[str, Any], *, where: str) -> str:
    value = obj.get("id")
    if not isinstance(value, str) or not value.strip():
        raise EvalInputError(f"{where}: 字段 'id' 必须是非空字符串")
    return value


def _str_list(raw: Any, *, where: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise EvalInputError(f"{where}: 必须是字符串数组")
    return tuple(raw)


def _parse_checks(raw: Any, *, where: str) -> tuple[RuleCheck, ...]:
    if not isinstance(raw, list):
        raise EvalInputError(f"{where}: checks 必须是数组")
    checks: list[RuleCheck] = []
    for idx, item in enumerate(raw):
        cw = f"{where}.checks[{idx}]"
        if not isinstance(item, dict):
            raise EvalInputError(f"{cw}: 必须是对象")
        kind = item.get("type")
        if not isinstance(kind, str) or kind not in CHECK_KINDS:
            raise EvalInputError(f"{cw}: type 必须是 {' / '.join(CHECK_KINDS)} 之一，实际 {kind!r}")
        value = item.get("value")
        if not isinstance(value, str):
            raise EvalInputError(f"{cw}: value 必须是字符串")
        ignore_case = item.get("ignore_case", False)
        if not isinstance(ignore_case, bool):
            raise EvalInputError(f"{cw}: ignore_case 必须是布尔值")
        if kind == "regex":
            try:
                re.compile(value, re.IGNORECASE if ignore_case else 0)
            except re.error as exc:
                raise EvalInputError(f"{cw}: 正则无法编译（{exc}）") from exc
        checks.append(RuleCheck(kind=kind, value=value, ignore_case=ignore_case))
    return tuple(checks)


def load_cases(path: str | Path) -> list[GoldenCase]:
    """读 golden 集。每个用例至少 1 条 check；id 重复视为输入错误。"""
    cases: list[GoldenCase] = []
    seen: set[str] = set()
    for lineno, obj in _read_jsonl(path):
        where = f"{Path(path).name}:{lineno}"
        case_id = _require_id(obj, where=where)
        if case_id in seen:
            raise EvalInputError(f"{where}: id 重复：{case_id!r}")
        seen.add(case_id)
        checks = _parse_checks(obj.get("checks"), where=where)
        if not checks:
            raise EvalInputError(f"{where}: 用例 {case_id!r} 至少要有一条 check（没有判定依据的用例不参与评测）")
        prompt = obj.get("prompt", "")
        reference = obj.get("reference", "")
        if not isinstance(prompt, str) or not isinstance(reference, str):
            raise EvalInputError(f"{where}: prompt / reference 必须是字符串")
        tags = _str_list(obj.get("tags", []), where=f"{where}.tags")
        cases.append(GoldenCase(case_id=case_id, checks=checks, prompt=prompt, reference=reference, tags=tags))
    return cases


def load_answers(path: str | Path) -> dict[str, str]:
    """读模型答案：``{"id": ..., "answer": ...}``。"""
    answers: dict[str, str] = {}
    for lineno, obj in _read_jsonl(path):
        where = f"{Path(path).name}:{lineno}"
        answer_id = _require_id(obj, where=where)
        if answer_id in answers:
            raise EvalInputError(f"{where}: id 重复：{answer_id!r}")
        answer = obj.get("answer")
        if not isinstance(answer, str):
            raise EvalInputError(f"{where}: 字段 'answer' 必须是字符串")
        answers[answer_id] = answer
    return answers


def load_verdicts(path: str | Path, *, field_name: str = "verdict") -> dict[str, Verdict]:
    """读判定标签：judge 文件用 ``verdict``，人工标签文件用 ``label``。"""
    verdicts: dict[str, Verdict] = {}
    for lineno, obj in _read_jsonl(path):
        where = f"{Path(path).name}:{lineno}"
        item_id = _require_id(obj, where=where)
        if item_id in verdicts:
            raise EvalInputError(f"{where}: id 重复：{item_id!r}")
        raw = obj.get(field_name)
        normalized = raw.strip().lower() if isinstance(raw, str) else ""
        if normalized not in ("pass", "fail"):
            raise EvalInputError(f"{where}: 字段 {field_name!r} 必须是 'pass' 或 'fail'，实际 {raw!r}")
        verdicts[item_id] = Verdict(normalized)
    return verdicts


def _parse_expect(raw: Any, *, where: str) -> TraceExpectation:
    if not isinstance(raw, dict):
        raise EvalInputError(f"{where}: expect 必须是对象")
    expected_tools = _str_list(raw.get("expected_tools", []), where=f"{where}.expect.expected_tools")
    forbidden_tools = _str_list(raw.get("forbidden_tools", []), where=f"{where}.expect.forbidden_tools")
    max_steps = raw.get("max_steps")
    if max_steps is not None and (not isinstance(max_steps, int) or isinstance(max_steps, bool) or max_steps <= 0):
        raise EvalInputError(f"{where}: expect.max_steps 必须是正整数")
    final_checks = _parse_checks(raw.get("final_checks", []), where=f"{where}.expect")
    return TraceExpectation(
        expected_tools=expected_tools,
        forbidden_tools=forbidden_tools,
        max_steps=max_steps,
        final_checks=final_checks,
    )


def load_traces(path: str | Path) -> list[Trajectory]:
    """读 Agent 轨迹 JSONL（每行一条 trace，含 steps / final_answer / expect）。"""
    traces: list[Trajectory] = []
    seen: set[str] = set()
    for lineno, obj in _read_jsonl(path):
        where = f"{Path(path).name}:{lineno}"
        trace_id = _require_id(obj, where=where)
        if trace_id in seen:
            raise EvalInputError(f"{where}: id 重复：{trace_id!r}")
        seen.add(trace_id)
        raw_steps = obj.get("steps", [])
        if not isinstance(raw_steps, list):
            raise EvalInputError(f"{where}: steps 必须是数组")
        steps: list[TrajectoryStep] = []
        for idx, item in enumerate(raw_steps):
            sw = f"{where}.steps[{idx}]"
            if not isinstance(item, dict):
                raise EvalInputError(f"{sw}: 必须是对象")
            tool = item.get("tool")
            if not isinstance(tool, str) or not tool.strip():
                raise EvalInputError(f"{sw}: 字段 'tool' 必须是非空字符串")
            observation = item.get("observation", "")
            if not isinstance(observation, str):
                raise EvalInputError(f"{sw}: observation 必须是字符串")
            steps.append(TrajectoryStep(tool=tool, args=item.get("args"), observation=observation))
        final_answer = obj.get("final_answer", "")
        if not isinstance(final_answer, str):
            raise EvalInputError(f"{where}: final_answer 必须是字符串")
        expect = _parse_expect(obj.get("expect", {}), where=where)
        traces.append(Trajectory(trace_id=trace_id, steps=tuple(steps), final_answer=final_answer, expect=expect))
    return traces


# --------------------------------------------------------------------------- 规则层


@dataclass(frozen=True)
class CheckResult:
    """一条规则检查的结果。``detail`` 为空表示通过，否则是可读的失败原因。"""

    check: RuleCheck
    passed: bool
    detail: str = ""


def _check_one(answer: str, check: RuleCheck) -> str:
    """返回空串表示通过，否则返回失败原因。"""
    value = check.value
    if check.kind == "contains":
        ok = value.lower() in answer.lower() if check.ignore_case else value in answer
        return "" if ok else f"contains 未命中: {value!r}"
    if check.kind == "not_contains":
        hit = value.lower() in answer.lower() if check.ignore_case else value in answer
        return "" if not hit else f"not_contains 命中禁用词: {value!r}"
    if check.kind == "regex":
        flags = re.IGNORECASE if check.ignore_case else 0
        return "" if re.search(value, answer, flags) else f"regex 未匹配: {value!r}"
    if check.kind == "equals":
        if check.ignore_case:
            ok = answer.strip().lower() == value.strip().lower()
        else:
            ok = answer.strip() == value.strip()
        return "" if ok else f"equals 不一致: 期望 {value!r}"
    # RuleCheck 只能由 _parse_checks 构造；走到这里说明调用方手搓了非法 kind，按失败处理。
    return f"未知的检查类型: {check.kind!r}"


def check_answer(answer: str, checks: Sequence[RuleCheck]) -> list[CheckResult]:
    """对一段文本跑规则检查，逐条返回结果（不在第一条失败处短路——报告要看到全部原因）。"""
    results: list[CheckResult] = []
    for check in checks:
        detail = _check_one(answer, check)
        results.append(CheckResult(check=check, passed=detail == "", detail=detail))
    return results


@dataclass(frozen=True)
class CaseResult:
    """一条 golden 用例的判定结果。"""

    case_id: str
    passed: bool
    missing: bool = False
    failures: tuple[str, ...] = ()


@dataclass(frozen=True)
class AnswerReport:
    """规则层报告。``violations`` 为空即达标（与 ``qaplat gate`` 的结论口径一致）。"""

    total: int
    passed: int
    pass_rate: float
    min_pass_rate: float
    results: tuple[CaseResult, ...]
    orphan_ids: tuple[str, ...] = ()
    violations: tuple[str, ...] = ()

    @property
    def passed_gate(self) -> bool:
        return not self.violations


def _check_rate(value: float, name: str) -> None:
    if not 0.0 <= value <= 1.0:
        raise EvalInputError(f"{name} 必须在 0 到 1 之间，实际 {value!r}")


def evaluate_answers(
    cases: Sequence[GoldenCase],
    answers: Mapping[str, str],
    *,
    min_pass_rate: float = 0.8,
) -> AnswerReport:
    """规则层：逐条跑 checks，算通过率并与门槛比对。

    缺答案的用例按失败计（不是跳过）——模型没回答就是没通过。
    多出来的答案（数据集里没有的 id）单独列在 ``orphan_ids``，不参与通过率。
    """
    if not cases:
        raise EvalInputError("golden 集为空，无法评测")
    _check_rate(min_pass_rate, "min_pass_rate")
    results: list[CaseResult] = []
    for case in cases:
        if case.case_id not in answers:
            results.append(CaseResult(case_id=case.case_id, passed=False, missing=True, failures=("缺少回答",)))
            continue
        checks = check_answer(answers[case.case_id], case.checks)
        failures = tuple(r.detail for r in checks if not r.passed)
        results.append(CaseResult(case_id=case.case_id, passed=not failures, failures=failures))
    passed = sum(1 for r in results if r.passed)
    rate = passed / len(results)
    violations: list[str] = []
    if rate < min_pass_rate:
        violations.append(f"通过率 {rate:.1%} 低于门槛 {min_pass_rate:.1%}")
    known = {case.case_id for case in cases}
    orphans = tuple(sorted(answer_id for answer_id in answers if answer_id not in known))
    return AnswerReport(
        total=len(results),
        passed=passed,
        pass_rate=rate,
        min_pass_rate=min_pass_rate,
        results=tuple(results),
        orphan_ids=orphans,
        violations=tuple(violations),
    )


# --------------------------------------------------------------------------- judge 校准


def cohen_kappa(tp: int, tn: int, fp: int, fn: int) -> float | None:
    """二分类 Cohen's kappa；两个评分者的边际分布完全退化时返回 ``None``（无定义）。

    以「pass」为正类：``tp`` 双方都判 pass，``fp`` judge 判 pass 而人工判 fail
    （漏放），``fn`` judge 判 fail 而人工判 pass（误杀），``tn`` 双方都判 fail。
    """
    n = tp + tn + fp + fn
    if n == 0:
        return None
    po = (tp + tn) / n
    judge_pass = (tp + fp) / n
    human_pass = (tp + fn) / n
    pe = judge_pass * human_pass + (1 - judge_pass) * (1 - human_pass)
    if pe >= 1.0:
        return None
    return (po - pe) / (1 - pe)


def kappa_level(kappa: float | None) -> str:
    """kappa 的可读等级（Landis & Koch 1977 的常用分段，只帮助阅读，不参与判定）。

    分段边界取闭区间：0.61–0.80 为「较强一致」，0.81–1.00 为「几乎完全一致」。
    """
    if kappa is None:
        return "无法计算"
    if kappa < 0:
        return "比随机还差"
    if kappa <= 0.2:
        return "轻微一致"
    if kappa <= 0.4:
        return "一般一致"
    if kappa <= 0.6:
        return "中等一致"
    if kappa <= 0.8:
        return "较强一致"
    return "几乎完全一致"


@dataclass(frozen=True)
class CalibrationReport:
    """judge 校准报告。

    ``kappa`` / ``false_pass_rate`` 为 ``None`` 表示样本退化、指标无定义——这时
    报告不会把它当成「没问题」，而是在 ``violations`` 里写明原因。
    """

    n: int
    tp: int
    fp: int
    tn: int
    fn: int
    agreement: float
    kappa: float | None
    kappa_level: str
    false_pass_rate: float | None
    false_fail_rate: float | None
    min_kappa: float
    max_false_pass_rate: float
    min_samples: int
    violations: tuple[str, ...] = ()

    @property
    def passed_gate(self) -> bool:
        return not self.violations


def calibrate(
    judge: Mapping[str, Verdict],
    human: Mapping[str, Verdict],
    *,
    min_kappa: float = 0.6,
    max_false_pass_rate: float = 0.05,
    min_samples: int = 10,
) -> CalibrationReport:
    """judge 校准：judge 判定与人工标签逐条对齐，算 kappa 与漏放率。

    id 集合必须一一对应（缺 judge 或人工标签都算输入错误，不静默丢样本）。
    人工标签里必须同时有 pass 与 fail，否则「漏放率」无从谈起——全部判 pass 的
    judge 在全是 pass 的样本上看起来完美，但那种完美没有信息量。
    """
    _check_rate(min_kappa, "min_kappa")
    _check_rate(max_false_pass_rate, "max_false_pass_rate")
    if min_samples < 1:
        raise EvalInputError(f"min_samples 必须 >= 1，实际 {min_samples}")
    missing_judge = sorted(item_id for item_id in human if item_id not in judge)
    extra_judge = sorted(item_id for item_id in judge if item_id not in human)
    if missing_judge or extra_judge:
        parts: list[str] = []
        if missing_judge:
            parts.append(f"缺 judge 判定 {missing_judge}")
        if extra_judge:
            parts.append(f"judge 多出人工标签里没有的 id {extra_judge}")
        raise EvalInputError("judge 与人工标签的 id 集合不一致：" + "；".join(parts))
    n = len(human)
    if n == 0:
        raise EvalInputError("没有可校准的样本")
    tp = tn = fp = fn = 0
    for item_id, human_label in human.items():
        judge_label = judge[item_id]
        if judge_label == Verdict.PASS and human_label == Verdict.PASS:
            tp += 1
        elif judge_label == Verdict.PASS and human_label == Verdict.FAIL:
            fp += 1
        elif judge_label == Verdict.FAIL and human_label == Verdict.FAIL:
            tn += 1
        else:
            fn += 1
    agreement = (tp + tn) / n
    kappa = cohen_kappa(tp, tn, fp, fn)
    false_pass_rate = fp / (fp + tn) if (fp + tn) else None
    false_fail_rate = fn / (fn + tp) if (fn + tp) else None
    violations: list[str] = []
    if n < min_samples:
        violations.append(f"标注样本数 {n} 少于门槛 {min_samples}")
    if kappa is None:
        violations.append("kappa 无法计算：judge 与人工的标签分布退化（需同时含 pass 与 fail 样本）")
    elif kappa < min_kappa:
        violations.append(f"kappa {kappa:.3f} 低于门槛 {min_kappa:.3f}")
    if false_pass_rate is None:
        violations.append("漏放率无法计算：人工标签没有 fail 样本，judge 抓不抓得住失败无从验证")
    elif false_pass_rate > max_false_pass_rate:
        violations.append(f"漏放率 {false_pass_rate:.1%} 超过门槛 {max_false_pass_rate:.1%}")
    return CalibrationReport(
        n=n,
        tp=tp,
        fp=fp,
        tn=tn,
        fn=fn,
        agreement=agreement,
        kappa=kappa,
        kappa_level=kappa_level(kappa),
        false_pass_rate=false_pass_rate,
        false_fail_rate=false_fail_rate,
        min_kappa=min_kappa,
        max_false_pass_rate=max_false_pass_rate,
        min_samples=min_samples,
        violations=tuple(violations),
    )


# --------------------------------------------------------------------------- 轨迹层


@dataclass(frozen=True)
class TraceResult:
    """一条轨迹的判定结果。"""

    trace_id: str
    success: bool
    step_count: int
    failures: tuple[str, ...] = ()


@dataclass(frozen=True)
class TrajectoryReport:
    """轨迹层报告。"""

    total: int
    success: int
    success_rate: float
    avg_steps: float
    max_steps_observed: int
    min_success_rate: float
    max_avg_steps: float | None
    results: tuple[TraceResult, ...]
    violations: tuple[str, ...] = ()

    @property
    def passed_gate(self) -> bool:
        return not self.violations


def _is_subsequence(expected: Sequence[str], actual: Sequence[str]) -> bool:
    """``expected`` 是否为 ``actual`` 的子序列（保持相对顺序，允许中间夹别的工具）。"""
    it = iter(actual)
    return all(tool in it for tool in expected)


def evaluate_trajectories(
    traces: Sequence[Trajectory],
    *,
    min_success_rate: float = 0.8,
    max_avg_steps: float | None = None,
) -> TrajectoryReport:
    """轨迹层：逐条判「必需工具按序出现 + 不碰禁用工具 + 步数不超预算 + 最终答案过规则」。

    成功的定义是四个维度全部通过；任何一维失败都会在 ``failures`` 里写明原因，
    便于定位是「走错路」还是「最后答错」。

    fail-closed 的两条输入约束（不满足按输入错误处理，不放过）：

    - 每条轨迹的 ``expect`` 至少要给出一个可判定维度（``expected_tools`` /
      ``forbidden_tools`` / ``max_steps`` / ``final_checks`` 之一）。四个维度
      全空的轨迹没有任何判定依据，算成「成功」就是 vacuously true。
    - ``max_avg_steps`` 必须是大于 0 的**有限**数：``nan`` 会让 ``avg > nan``
      恒为 False、``inf`` 等于不设门槛，两者都会静默放行，且 ``--json`` 会输出
      非标准 JSON 的 ``NaN`` / ``Infinity``。
    """
    if not traces:
        raise EvalInputError("轨迹文件为空，无法评测")
    _check_rate(min_success_rate, "min_success_rate")
    if max_avg_steps is not None and (not math.isfinite(max_avg_steps) or max_avg_steps <= 0):
        raise EvalInputError(f"max_avg_steps 必须是大于 0 的有限数，实际 {max_avg_steps!r}")
    results: list[TraceResult] = []
    for trace in traces:
        exp = trace.expect
        if not (exp.expected_tools or exp.forbidden_tools or exp.max_steps is not None or exp.final_checks):
            raise EvalInputError(
                f"轨迹 {trace.trace_id!r} 没有任何可判定维度："
                "expect 至少要给出 expected_tools / forbidden_tools / max_steps / final_checks 之一"
            )
        failures: list[str] = []
        actual = [step.tool for step in trace.steps]
        if exp.max_steps is not None and len(trace.steps) > exp.max_steps:
            failures.append(f"步数 {len(trace.steps)} 超过上限 {exp.max_steps}")
        if exp.expected_tools and not _is_subsequence(exp.expected_tools, actual):
            failures.append(f"必需工具未按序出现：期望子序列 {list(exp.expected_tools)}，实际 {actual}")
        forbidden_hits = [tool for tool in actual if tool in exp.forbidden_tools]
        if forbidden_hits:
            failures.append(f"调用了禁用工具：{', '.join(dict.fromkeys(forbidden_hits))}")
        final_failures = [r.detail for r in check_answer(trace.final_answer, exp.final_checks) if not r.passed]
        failures.extend(f"最终答案 {detail}" for detail in final_failures)
        results.append(
            TraceResult(
                trace_id=trace.trace_id,
                success=not failures,
                step_count=len(trace.steps),
                failures=tuple(failures),
            )
        )
    success = sum(1 for r in results if r.success)
    rate = success / len(results)
    avg_steps = sum(r.step_count for r in results) / len(results)
    violations: list[str] = []
    if rate < min_success_rate:
        violations.append(f"成功率 {rate:.1%} 低于门槛 {min_success_rate:.1%}")
    if max_avg_steps is not None and avg_steps > max_avg_steps:
        violations.append(f"平均步数 {avg_steps:.2f} 超过上限 {max_avg_steps}")
    return TrajectoryReport(
        total=len(results),
        success=success,
        success_rate=rate,
        avg_steps=avg_steps,
        max_steps_observed=max(r.step_count for r in results),
        min_success_rate=min_success_rate,
        max_avg_steps=max_avg_steps,
        results=tuple(results),
        violations=tuple(violations),
    )


# --------------------------------------------------------------------------- 报告输出


def to_dict(report: AnswerReport | CalibrationReport | TrajectoryReport) -> dict[str, Any]:
    """报告转 dict（JSON 输出用）；补上 ``asdict`` 不含的 ``passed_gate`` 属性。"""
    data: dict[str, Any] = asdict(report)
    data["passed_gate"] = report.passed_gate
    return data


def _gate_line(passed: bool) -> str:
    return "达标" if passed else "未达标"


def answer_markdown(report: AnswerReport) -> str:
    """规则层报告的 Markdown 版。"""
    lines = [
        "# LLM 评测报告 · 规则检查",
        "",
        f"- 用例数：{report.total}",
        f"- 通过：{report.passed}（{report.pass_rate:.1%}）",
        f"- 门槛：通过率 ≥ {report.min_pass_rate:.1%}",
        f"- 结论：**{_gate_line(report.passed_gate)}**",
    ]
    if report.violations:
        lines.append("- 违规：")
        lines.extend(f"  - {v}" for v in report.violations)
    if report.orphan_ids:
        lines.append(f"- 多出的答案（数据集里没有）：{', '.join(report.orphan_ids)}")
    failed = [r for r in report.results if not r.passed]
    if failed:
        lines.extend(["", "## 未通过用例", ""])
        lines.extend(f"- `{r.case_id}`：" + "；".join(r.failures) for r in failed)
    return "\n".join(lines) + "\n"


def calibration_markdown(report: CalibrationReport) -> str:
    """judge 校准报告的 Markdown 版。"""
    kappa_text = "无法计算" if report.kappa is None else f"{report.kappa:.3f}（{report.kappa_level}）"
    fp_text = "无法计算" if report.false_pass_rate is None else f"{report.false_pass_rate:.1%}"
    fn_text = "无法计算" if report.false_fail_rate is None else f"{report.false_fail_rate:.1%}"
    lines = [
        "# LLM 评测报告 · judge 校准",
        "",
        f"- 样本数：{report.n}",
        f"- 一致率：{report.agreement:.1%}（{report.tp + report.tn}/{report.n}）",
        f"- Cohen's kappa：{kappa_text}",
        f"- 混淆矩阵：TP={report.tp} FP={report.fp} TN={report.tn} FN={report.fn}",
        f"- 漏放率（judge pass / 人工 fail）：{fp_text}",
        f"- 误杀率（judge fail / 人工 pass）：{fn_text}",
        f"- 门槛：kappa ≥ {report.min_kappa:.2f}，漏放率 ≤ {report.max_false_pass_rate:.1%}，样本数 ≥ {report.min_samples}",
        f"- 结论：**{_gate_line(report.passed_gate)}**",
    ]
    if report.violations:
        lines.append("- 违规：")
        lines.extend(f"  - {v}" for v in report.violations)
    return "\n".join(lines) + "\n"


def trajectory_markdown(report: TrajectoryReport) -> str:
    """轨迹层报告的 Markdown 版。"""
    gate = f"成功率 ≥ {report.min_success_rate:.1%}"
    if report.max_avg_steps is not None:
        gate += f"，平均步数 ≤ {report.max_avg_steps}"
    lines = [
        "# LLM 评测报告 · Agent 轨迹",
        "",
        f"- 轨迹数：{report.total}",
        f"- 成功：{report.success}（{report.success_rate:.1%}）",
        f"- 平均步数：{report.avg_steps:.2f}（最大 {report.max_steps_observed}）",
        f"- 门槛：{gate}",
        f"- 结论：**{_gate_line(report.passed_gate)}**",
    ]
    if report.violations:
        lines.append("- 违规：")
        lines.extend(f"  - {v}" for v in report.violations)
    failed = [r for r in report.results if not r.success]
    if failed:
        lines.extend(["", "## 未通过轨迹", ""])
        lines.extend(f"- `{r.trace_id}`：" + "；".join(r.failures) for r in failed)
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- CLI 命令实现
#
# 三个 eval 子命令的实现在这里而不是 cli.py：cli.py 只负责 argparse 接线，便于
# 单测直接调命令函数，也让 `qaplat eval` 的实现集中在一个模块。平台层口径下
# `qaplat/` 整体由 `-m platform` 的用例覆盖并设 91% 门禁（接口层口径
# `.coveragerc.api` 排除 qaplat/*，见 docs/platform-llm-eval.md §6.1）。


def _print_error(exc: Exception) -> int:
    """输入/用法错误统一走这里：打印原因并返回退出码 2（fail-closed，不猜着往下跑）。"""
    print(f"错误：{exc}", file=sys.stderr)
    return EXIT_USAGE


def _emit_report(
    *,
    report_obj: AnswerReport | CalibrationReport | TrajectoryReport,
    as_json: bool,
    out: str | None,
    markdown: str,
    text_lines: Sequence[str],
) -> int:
    """统一的报告输出：文本或 JSON 打到 stdout，``--out`` 落 Markdown 文件。"""
    if as_json:
        print(json.dumps(to_dict(report_obj), ensure_ascii=False, indent=2))
    else:
        for line in text_lines:
            print(line)
    if out:
        try:
            target = Path(out)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(markdown, encoding="utf-8")
        except OSError as exc:
            return _print_error(exc)
        # --json 时 stdout 必须是纯 JSON，提示行改走 stderr，避免管道下游解析失败。
        print(f"[qaplat] Markdown 报告已写入 {out}", file=sys.stderr if as_json else sys.stdout)
    return EXIT_FAILED if not report_obj.passed_gate else EXIT_OK


def cmd_answers(args: argparse.Namespace) -> int:
    """规则层：对模型答案跑确定性 checks，算通过率并与门槛比对。"""
    try:
        cases = load_cases(args.dataset)
        answers = load_answers(args.answers)
        report_obj = evaluate_answers(cases, answers, min_pass_rate=args.min_pass_rate)
    except (EvalInputError, OSError) as exc:
        return _print_error(exc)
    lines = [
        f"[qaplat] eval answers: {report_obj.passed}/{report_obj.total} 通过（{report_obj.pass_rate:.1%}），"
        f"门槛 {report_obj.min_pass_rate:.1%}"
    ]
    lines.extend(f"  - {r.case_id}：{'；'.join(r.failures)}" for r in report_obj.results if not r.passed)
    if report_obj.orphan_ids:
        lines.append(f"  - 多出的答案（数据集里没有）：{', '.join(report_obj.orphan_ids)}")
    lines.extend(f"  - 违规：{v}" for v in report_obj.violations)
    lines.append(f"[qaplat] 结论：{'达标' if report_obj.passed_gate else '未达标'}")
    return _emit_report(
        report_obj=report_obj,
        as_json=args.json,
        out=args.out,
        markdown=answer_markdown(report_obj),
        text_lines=lines,
    )


def cmd_calibrate(args: argparse.Namespace) -> int:
    """judge 校准：judge 判定 vs 人工标签（kappa / 漏放率 / 样本数门槛）。"""
    try:
        judge = load_verdicts(args.judge, field_name="verdict")
        human = load_verdicts(args.human, field_name="label")
        report_obj = calibrate(
            judge,
            human,
            min_kappa=args.min_kappa,
            max_false_pass_rate=args.max_false_pass,
            min_samples=args.min_samples,
        )
    except (EvalInputError, OSError) as exc:
        return _print_error(exc)
    kappa_text = "无法计算" if report_obj.kappa is None else f"{report_obj.kappa:.3f}（{report_obj.kappa_level}）"
    fp_text = "无法计算" if report_obj.false_pass_rate is None else f"{report_obj.false_pass_rate:.1%}"
    lines = [
        f"[qaplat] eval calibrate: n={report_obj.n}，一致率 {report_obj.agreement:.1%}，kappa={kappa_text}，"
        f"漏放率 {fp_text}（TP={report_obj.tp} FP={report_obj.fp} TN={report_obj.tn} FN={report_obj.fn}）"
    ]
    lines.extend(f"  - 违规：{v}" for v in report_obj.violations)
    lines.append(f"[qaplat] 结论：{'达标' if report_obj.passed_gate else '未达标'}")
    return _emit_report(
        report_obj=report_obj,
        as_json=args.json,
        out=args.out,
        markdown=calibration_markdown(report_obj),
        text_lines=lines,
    )


def cmd_trajectories(args: argparse.Namespace) -> int:
    """轨迹层：必需工具 / 禁用工具 / 步数预算 / 最终答案。"""
    try:
        traces = load_traces(args.traces)
        report_obj = evaluate_trajectories(
            traces,
            min_success_rate=args.min_success_rate,
            max_avg_steps=args.max_avg_steps,
        )
    except (EvalInputError, OSError) as exc:
        return _print_error(exc)
    lines = [
        f"[qaplat] eval trajectories: {report_obj.success}/{report_obj.total} 成功（{report_obj.success_rate:.1%}），"
        f"平均步数 {report_obj.avg_steps:.2f}（最大 {report_obj.max_steps_observed}），"
        f"门槛 成功率 {report_obj.min_success_rate:.1%}"
    ]
    lines.extend(f"  - {r.trace_id}：{'；'.join(r.failures)}" for r in report_obj.results if not r.success)
    lines.extend(f"  - 违规：{v}" for v in report_obj.violations)
    lines.append(f"[qaplat] 结论：{'达标' if report_obj.passed_gate else '未达标'}")
    return _emit_report(
        report_obj=report_obj,
        as_json=args.json,
        out=args.out,
        markdown=trajectory_markdown(report_obj),
        text_lines=lines,
    )
