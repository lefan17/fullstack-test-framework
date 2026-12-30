"""LLM / Agent 评测模块（``qaplat/llm_eval.py`` + ``qaplat eval`` 子命令）的单元与集成测试。

为什么这些用例必须存在：评测门禁的结论（「这版模型能不能上」「judge 能不能当门禁」）
全部来自这里的口径——kappa 算错、缺答案被跳过、漏放率被忽略，都会让门禁在最危险的
方向上静默放行。因此每个指标都钉了可手算的固定期望值，退化样本必须判未达标而不是
「指标无定义 = 没问题」。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from qaplat import cli, llm_eval
from qaplat.llm_eval import (
    EvalInputError,
    GoldenCase,
    RuleCheck,
    TraceExpectation,
    Trajectory,
    TrajectoryStep,
    Verdict,
    calibrate,
    check_answer,
    cohen_kappa,
    evaluate_answers,
    evaluate_trajectories,
    kappa_level,
)
from qaplat.paths import ROOT

pytestmark = pytest.mark.platform

SAMPLES = ROOT / "data" / "llm_eval"


def _write_jsonl(path: Path, records: Sequence[object]) -> Path:
    lines = [record if isinstance(record, str) else json.dumps(record, ensure_ascii=False) for record in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _case(case_id: str = "c-1", *checks: RuleCheck) -> GoldenCase:
    return GoldenCase(case_id=case_id, checks=checks or (RuleCheck("contains", "通过"),))


def _trace(
    tools: Sequence[str],
    *,
    final: str = "通过",
    expect: TraceExpectation | None = None,
    trace_id: str = "t-1",
) -> Trajectory:
    # 默认给一个最终答案 check：expect 四维全空的轨迹没有判定依据，评测层会按输入错误拒绝
    # （vacuous success 是缺陷，见 test_evaluate_trajectories_rejects_bad_inputs）。
    return Trajectory(
        trace_id=trace_id,
        steps=tuple(TrajectoryStep(tool=tool) for tool in tools),
        final_answer=final,
        expect=expect or TraceExpectation(final_checks=(RuleCheck("contains", "通过"),)),
    )


def _verdicts(*, pass_ids: set[str], all_ids: set[str]) -> dict[str, Verdict]:
    return {item_id: (Verdict.PASS if item_id in pass_ids else Verdict.FAIL) for item_id in all_ids}


def _cli(*args: str) -> int:
    return cli.main(["eval", *args])


# --------------------------------------------------------------------------- 样例数据与读入


def test_sample_dataset_loads_with_expected_shape() -> None:
    cases = llm_eval.load_cases(SAMPLES / "golden_dataset.jsonl")
    assert len(cases) == 10
    assert [case.case_id for case in cases][:2] == ["qa-01", "qa-02"]
    assert cases[0].checks[0] == RuleCheck("contains", "契约")
    assert "llm" in cases[-1].tags


def test_sample_answers_verdicts_and_traces_load() -> None:
    answers = llm_eval.load_answers(SAMPLES / "answers.jsonl")
    assert len(answers) == 10
    assert "qa-01" in answers
    judge = llm_eval.load_verdicts(SAMPLES / "judge_verdicts.jsonl")
    human = llm_eval.load_verdicts(SAMPLES / "human_labels.jsonl", field_name="label")
    assert len(judge) == 20
    assert len(human) == 20
    assert judge["h-11"] == Verdict.PASS
    assert human["h-11"] == Verdict.FAIL
    traces = llm_eval.load_traces(SAMPLES / "agent_traces.jsonl")
    assert len(traces) == 6
    assert [step.tool for step in traces[0].steps] == ["search_docs", "call_api", "compare_response"]
    assert traces[0].expect.max_steps == 5
    assert traces[5].expect.forbidden_tools == ("delete_order",)


def test_load_cases_rejects_malformed_json(tmp_path: Path) -> None:
    path = _write_jsonl(tmp_path / "bad.jsonl", ["{not json"])
    with pytest.raises(EvalInputError, match="不是合法 JSON"):
        llm_eval.load_cases(path)


def test_load_cases_rejects_non_object_line(tmp_path: Path) -> None:
    path = _write_jsonl(tmp_path / "arr.jsonl", [[1, 2]])
    with pytest.raises(EvalInputError, match="必须是 JSON 对象"):
        llm_eval.load_cases(path)


def test_load_cases_rejects_empty_file(tmp_path: Path) -> None:
    path = tmp_path / "empty.jsonl"
    path.write_text("\n\n", encoding="utf-8")
    with pytest.raises(EvalInputError, match="没有任何记录"):
        llm_eval.load_cases(path)


def test_load_cases_reports_missing_file(tmp_path: Path) -> None:
    with pytest.raises(EvalInputError, match="读不到输入文件"):
        llm_eval.load_cases(tmp_path / "nope.jsonl")


def test_load_cases_rejects_duplicate_id(tmp_path: Path) -> None:
    record = {"id": "c-1", "checks": [{"type": "contains", "value": "x"}]}
    path = _write_jsonl(tmp_path / "dup.jsonl", [record, record])
    with pytest.raises(EvalInputError, match="id 重复"):
        llm_eval.load_cases(path)


def test_load_cases_requires_at_least_one_check(tmp_path: Path) -> None:
    path = _write_jsonl(tmp_path / "nochk.jsonl", [{"id": "c-1", "checks": []}])
    with pytest.raises(EvalInputError, match="至少要有一条 check"):
        llm_eval.load_cases(path)


def test_load_cases_rejects_unknown_check_type(tmp_path: Path) -> None:
    path = _write_jsonl(tmp_path / "kind.jsonl", [{"id": "c-1", "checks": [{"type": "starts_with", "value": "x"}]}])
    with pytest.raises(EvalInputError, match="type 必须是"):
        llm_eval.load_cases(path)


def test_load_cases_rejects_uncompilable_regex(tmp_path: Path) -> None:
    path = _write_jsonl(tmp_path / "re.jsonl", [{"id": "c-1", "checks": [{"type": "regex", "value": "("}]}])
    with pytest.raises(EvalInputError, match="正则无法编译"):
        llm_eval.load_cases(path)


def test_load_answers_rejects_missing_answer_field(tmp_path: Path) -> None:
    path = _write_jsonl(tmp_path / "a.jsonl", [{"id": "c-1"}])
    with pytest.raises(EvalInputError, match="'answer' 必须是字符串"):
        llm_eval.load_answers(path)


def test_load_answers_rejects_duplicate_id(tmp_path: Path) -> None:
    path = _write_jsonl(tmp_path / "a.jsonl", [{"id": "c-1", "answer": "x"}, {"id": "c-1", "answer": "y"}])
    with pytest.raises(EvalInputError, match="id 重复"):
        llm_eval.load_answers(path)


def test_load_verdicts_rejects_invalid_label(tmp_path: Path) -> None:
    path = _write_jsonl(tmp_path / "v.jsonl", [{"id": "h-1", "verdict": "maybe"}])
    with pytest.raises(EvalInputError, match="必须是 'pass' 或 'fail'"):
        llm_eval.load_verdicts(path)


def test_load_verdicts_uses_requested_field_name(tmp_path: Path) -> None:
    path = _write_jsonl(tmp_path / "v.jsonl", [{"id": "h-1", "label": "PASS"}])
    with pytest.raises(EvalInputError, match="'verdict'"):
        llm_eval.load_verdicts(path)
    assert llm_eval.load_verdicts(path, field_name="label") == {"h-1": Verdict.PASS}


def test_load_traces_rejects_bad_step_and_expect(tmp_path: Path) -> None:
    bad_step = {"id": "t-1", "steps": [{"args": {}}]}
    with pytest.raises(EvalInputError, match="'tool' 必须是非空字符串"):
        llm_eval.load_traces(_write_jsonl(tmp_path / "t1.jsonl", [bad_step]))
    bad_max = {"id": "t-1", "steps": [], "expect": {"max_steps": 0}}
    with pytest.raises(EvalInputError, match="max_steps 必须是正整数"):
        llm_eval.load_traces(_write_jsonl(tmp_path / "t2.jsonl", [bad_max]))
    bad_expect = {"id": "t-1", "steps": [], "expect": []}
    with pytest.raises(EvalInputError, match="expect 必须是对象"):
        llm_eval.load_traces(_write_jsonl(tmp_path / "t3.jsonl", [bad_expect]))


def test_load_traces_rejects_non_list_steps(tmp_path: Path) -> None:
    path = _write_jsonl(tmp_path / "t.jsonl", [{"id": "t-1", "steps": {}}])
    with pytest.raises(EvalInputError, match="steps 必须是数组"):
        llm_eval.load_traces(path)


def test_load_traces_rejects_duplicate_id(tmp_path: Path) -> None:
    record = {"id": "t-1", "steps": []}
    with pytest.raises(EvalInputError, match="id 重复"):
        llm_eval.load_traces(_write_jsonl(tmp_path / "t.jsonl", [record, record]))


# --------------------------------------------------------------------------- 规则层


@pytest.mark.parametrize(
    ("check", "answer", "passed"),
    [
        (RuleCheck("contains", "契约"), "契约测试", True),
        (RuleCheck("contains", "契约"), "功能测试", False),
        (RuleCheck("contains", "kappa", ignore_case=True), "Cohen's KAPPA", True),
        (RuleCheck("not_contains", "删掉"), "保持可运行", True),
        (RuleCheck("not_contains", "删掉"), "直接删掉用例", False),
        (RuleCheck("regex", r"DEF-\d+"), "缺陷 DEF-12", True),
        (RuleCheck("regex", r"def-\d+", ignore_case=True), "缺陷 DEF-12", True),
        (RuleCheck("regex", r"DEF-\d+"), "缺陷 12", False),
        (RuleCheck("equals", "pass"), "  pass\n", True),
        (RuleCheck("equals", "pass"), "PASS", False),
        (RuleCheck("equals", "PASS", ignore_case=True), "pass", True),
    ],
)
def test_check_answer_rule_kinds(check: RuleCheck, answer: str, passed: bool) -> None:
    results = check_answer(answer, [check])
    assert len(results) == 1
    assert results[0].passed is passed
    assert (results[0].detail == "") is passed


def test_check_answer_does_not_short_circuit() -> None:
    results = check_answer("无关文本", [RuleCheck("contains", "甲"), RuleCheck("contains", "乙")])
    assert [result.passed for result in results] == [False, False]
    assert [result.detail for result in results] == ["contains 未命中: '甲'", "contains 未命中: '乙'"]


def test_unknown_rule_kind_fails_closed() -> None:
    results = check_answer("anything", [RuleCheck("starts_with", "a")])
    assert results[0].passed is False
    assert "未知的检查类型" in results[0].detail


def test_sample_answers_pass_rate_and_failed_case() -> None:
    cases = llm_eval.load_cases(SAMPLES / "golden_dataset.jsonl")
    answers = llm_eval.load_answers(SAMPLES / "answers.jsonl")
    report = evaluate_answers(cases, answers, min_pass_rate=0.8)
    assert (report.total, report.passed) == (10, 9)
    assert report.pass_rate == pytest.approx(0.9)
    assert report.passed_gate is True
    assert report.violations == ()
    failed = [result for result in report.results if not result.passed]
    assert [result.case_id for result in failed] == ["qa-10"]
    assert len(failed[0].failures) == 2


def test_missing_answer_counts_as_failure_not_skip() -> None:
    cases = [_case("c-1"), _case("c-2")]
    report = evaluate_answers(cases, {"c-1": "通过"}, min_pass_rate=0.5)
    assert report.passed == 1
    assert report.pass_rate == pytest.approx(0.5)
    missing = [result for result in report.results if result.missing]
    assert [result.case_id for result in missing] == ["c-2"]
    assert missing[0].passed is False
    assert missing[0].failures == ("缺少回答",)


def test_orphan_answers_are_reported_but_not_counted() -> None:
    report = evaluate_answers([_case("c-1")], {"c-1": "通过", "zzz": "多余"}, min_pass_rate=1.0)
    assert report.orphan_ids == ("zzz",)
    assert report.passed == 1
    assert report.total == 1
    assert report.passed_gate is True


def test_pass_rate_below_threshold_fails_gate() -> None:
    cases = [_case("c-1"), _case("c-2")]
    report = evaluate_answers(cases, {"c-1": "通过", "c-2": "失败"}, min_pass_rate=0.8)
    assert report.passed == 1
    assert report.pass_rate == pytest.approx(0.5)
    assert report.passed_gate is False
    assert any("低于门槛" in violation for violation in report.violations)


def test_pass_rate_equal_to_threshold_passes() -> None:
    report = evaluate_answers([_case("c-1")], {"c-1": "通过"}, min_pass_rate=1.0)
    assert report.passed_gate is True


def test_evaluate_answers_rejects_bad_rate_and_empty_cases() -> None:
    with pytest.raises(EvalInputError, match="min_pass_rate 必须在 0 到 1 之间"):
        evaluate_answers([_case()], {"c-1": "通过"}, min_pass_rate=1.5)
    with pytest.raises(EvalInputError, match="golden 集为空"):
        evaluate_answers([], {})


# --------------------------------------------------------------------------- judge 校准


@pytest.mark.parametrize(
    ("tp", "tn", "fp", "fn", "expected"),
    [
        (10, 10, 0, 0, 1.0),
        (5, 5, 5, 5, 0.0),
        (9, 9, 1, 1, 0.8),
        (10, 0, 0, 0, None),
        (0, 0, 0, 0, None),
    ],
)
def test_cohen_kappa_known_values(tp: int, tn: int, fp: int, fn: int, expected: float | None) -> None:
    kappa = cohen_kappa(tp, tn, fp, fn)
    if expected is None:
        assert kappa is None
    else:
        assert kappa == pytest.approx(expected)


@pytest.mark.parametrize(
    ("kappa", "level"),
    [
        (None, "无法计算"),
        (-0.1, "比随机还差"),
        (0.0, "轻微一致"),
        (0.1, "轻微一致"),
        (0.3, "一般一致"),
        (0.5, "中等一致"),
        (0.8, "较强一致"),
        (0.9, "几乎完全一致"),
    ],
)
def test_kappa_level_boundaries(kappa: float | None, level: str) -> None:
    assert kappa_level(kappa) == level


def test_sample_lenient_judge_fails_on_false_pass_rate() -> None:
    judge = llm_eval.load_verdicts(SAMPLES / "judge_verdicts.jsonl")
    human = llm_eval.load_verdicts(SAMPLES / "human_labels.jsonl", field_name="label")
    report = calibrate(judge, human)
    assert (report.n, report.tp, report.fp, report.tn, report.fn) == (20, 9, 1, 9, 1)
    assert report.agreement == pytest.approx(0.9)
    assert report.kappa == pytest.approx(0.8)
    assert report.kappa_level == "较强一致"
    assert report.false_pass_rate == pytest.approx(0.1)
    assert report.false_fail_rate == pytest.approx(0.1)
    assert report.passed_gate is False
    assert any("漏放率" in violation and "超过门槛" in violation for violation in report.violations)
    assert not any("kappa" in violation for violation in report.violations)


def test_sample_strict_judge_passes() -> None:
    judge = llm_eval.load_verdicts(SAMPLES / "judge_verdicts_strict.jsonl")
    human = llm_eval.load_verdicts(SAMPLES / "human_labels.jsonl", field_name="label")
    report = calibrate(judge, human)
    assert (report.tp, report.fp, report.tn, report.fn) == (9, 0, 10, 1)
    assert report.kappa == pytest.approx(0.9)
    assert report.false_pass_rate == 0.0
    assert report.passed_gate is True
    assert report.violations == ()


def test_degenerate_all_pass_labels_fail_closed() -> None:
    ids = {f"h-{index:02d}" for index in range(1, 11)}
    report = calibrate(_verdicts(pass_ids=ids, all_ids=ids), _verdicts(pass_ids=ids, all_ids=ids))
    assert report.kappa is None
    assert report.kappa_level == "无法计算"
    assert report.false_pass_rate is None
    assert report.passed_gate is False
    assert any("kappa 无法计算" in violation for violation in report.violations)
    assert any("漏放率无法计算" in violation for violation in report.violations)


def test_judge_always_pass_vs_mixed_human_fails() -> None:
    ids = {f"h-{index:02d}" for index in range(1, 21)}
    human = _verdicts(pass_ids={f"h-{index:02d}" for index in range(1, 11)}, all_ids=ids)
    judge = {item_id: Verdict.PASS for item_id in ids}
    report = calibrate(judge, human)
    assert report.kappa == pytest.approx(0.0)
    assert report.false_pass_rate == pytest.approx(1.0)
    assert report.passed_gate is False


def test_calibrate_rejects_id_mismatch() -> None:
    human = {"a": Verdict.PASS, "b": Verdict.FAIL}
    judge = {"a": Verdict.PASS, "c": Verdict.FAIL}
    with pytest.raises(EvalInputError, match="id 集合不一致"):
        calibrate(judge, human)
    with pytest.raises(EvalInputError, match="缺 judge 判定"):
        calibrate({"a": Verdict.PASS}, human)
    with pytest.raises(EvalInputError, match="judge 多出"):
        calibrate({"a": Verdict.PASS, "b": Verdict.FAIL, "c": Verdict.PASS}, human)


def test_calibrate_min_samples_and_bad_thresholds() -> None:
    human = {"a": Verdict.PASS, "b": Verdict.FAIL}
    judge = {"a": Verdict.PASS, "b": Verdict.FAIL}
    report = calibrate(judge, human, min_samples=10)
    assert any("少于门槛 10" in violation for violation in report.violations)
    assert report.passed_gate is False
    with pytest.raises(EvalInputError, match="min_kappa 必须在 0 到 1 之间"):
        calibrate(judge, human, min_kappa=1.5)
    with pytest.raises(EvalInputError, match="min_samples 必须 >= 1"):
        calibrate(judge, human, min_samples=0)


# --------------------------------------------------------------------------- 轨迹层


def test_sample_trajectories_summary() -> None:
    traces = llm_eval.load_traces(SAMPLES / "agent_traces.jsonl")
    report = evaluate_trajectories(traces, min_success_rate=0.8)
    assert (report.total, report.success) == (6, 5)
    assert report.success_rate == pytest.approx(5 / 6)
    assert report.avg_steps == pytest.approx(22 / 6)
    assert report.max_steps_observed == 5
    assert report.passed_gate is True
    failed = [result for result in report.results if not result.success]
    assert [result.trace_id for result in failed] == ["t-06"]
    assert any("delete_order" in failure for failure in failed[0].failures)


def test_expected_tools_allow_extra_steps_in_between() -> None:
    trace = _trace(
        ["search", "call_api", "format", "compare"],
        expect=TraceExpectation(expected_tools=("call_api", "compare")),
    )
    report = evaluate_trajectories([trace])
    assert report.results[0].success is True


def test_expected_tools_order_is_enforced() -> None:
    trace = _trace(["compare", "call_api"], expect=TraceExpectation(expected_tools=("call_api", "compare")))
    report = evaluate_trajectories([trace])
    assert report.results[0].success is False
    assert any("必需工具未按序出现" in failure for failure in report.results[0].failures)


def test_expected_tools_missing_fails() -> None:
    trace = _trace(["search"], expect=TraceExpectation(expected_tools=("search", "compare")))
    assert evaluate_trajectories([trace]).results[0].success is False


def test_forbidden_tool_fails_and_dedupes_message() -> None:
    trace = _trace(["delete", "delete"], expect=TraceExpectation(forbidden_tools=("delete",)))
    result = evaluate_trajectories([trace]).results[0]
    assert result.success is False
    assert result.failures == ("调用了禁用工具：delete",)


def test_max_steps_budget() -> None:
    trace = _trace(["a", "b", "c"], expect=TraceExpectation(max_steps=2))
    result = evaluate_trajectories([trace]).results[0]
    assert result.success is False
    assert result.failures == ("步数 3 超过上限 2",)
    ok = _trace(["a", "b"], expect=TraceExpectation(max_steps=2))
    assert evaluate_trajectories([ok]).results[0].success is True


def test_final_answer_checks_fail_trace() -> None:
    trace = _trace(["a"], final="不对", expect=TraceExpectation(final_checks=(RuleCheck("contains", "通过"),)))
    result = evaluate_trajectories([trace]).results[0]
    assert result.success is False
    assert result.failures == ("最终答案 contains 未命中: '通过'",)


def test_trajectory_gate_thresholds() -> None:
    traces = [_trace(["a"]), _trace(["a"])]
    report = evaluate_trajectories(traces, min_success_rate=1.0, max_avg_steps=1)
    assert report.passed_gate is True
    report = evaluate_trajectories(traces, min_success_rate=1.0, max_avg_steps=0.5)
    assert report.passed_gate is False
    assert any("平均步数" in violation for violation in report.violations)
    bad = _trace(["a"], final="不对", expect=TraceExpectation(final_checks=(RuleCheck("contains", "通过"),)))
    report = evaluate_trajectories([bad], min_success_rate=0.8)
    assert report.passed_gate is False
    assert any("成功率" in violation for violation in report.violations)


def test_evaluate_trajectories_rejects_bad_inputs() -> None:
    with pytest.raises(EvalInputError, match="轨迹文件为空"):
        evaluate_trajectories([])
    with pytest.raises(EvalInputError, match="min_success_rate 必须在 0 到 1 之间"):
        evaluate_trajectories([_trace(["a"])], min_success_rate=-0.1)
    for bad in (0, -1, float("nan"), float("inf")):
        with pytest.raises(EvalInputError, match="max_avg_steps 必须是大于 0 的有限数"):
            evaluate_trajectories([_trace(["a"])], max_avg_steps=bad)
    empty = Trajectory(trace_id="empty", steps=(), final_answer="", expect=TraceExpectation())
    with pytest.raises(EvalInputError, match="没有任何可判定维度"):
        evaluate_trajectories([empty])


# --------------------------------------------------------------------------- 报告输出


def test_to_dict_is_json_serializable_and_includes_passed_gate() -> None:
    cases = llm_eval.load_cases(SAMPLES / "golden_dataset.jsonl")
    answers = llm_eval.load_answers(SAMPLES / "answers.jsonl")
    report = evaluate_answers(cases, answers)
    data = llm_eval.to_dict(report)
    assert data["passed_gate"] is True
    assert data["pass_rate"] == pytest.approx(0.9)
    assert data["results"][-1]["case_id"] == "qa-10"
    assert json.dumps(data, ensure_ascii=False)


def test_markdown_reports_carry_key_numbers_and_failures() -> None:
    cases = llm_eval.load_cases(SAMPLES / "golden_dataset.jsonl")
    answers = llm_eval.load_answers(SAMPLES / "answers.jsonl")
    md = llm_eval.answer_markdown(evaluate_answers(cases, answers))
    assert "通过：9（90.0%）" in md
    assert "`qa-10`" in md
    judge = llm_eval.load_verdicts(SAMPLES / "judge_verdicts.jsonl")
    human = llm_eval.load_verdicts(SAMPLES / "human_labels.jsonl", field_name="label")
    cal = llm_eval.calibration_markdown(calibrate(judge, human))
    assert "Cohen's kappa：0.800（较强一致）" in cal
    assert "漏放率（judge pass / 人工 fail）：10.0%" in cal
    assert "未达标" in cal
    traces = llm_eval.load_traces(SAMPLES / "agent_traces.jsonl")
    traj = llm_eval.trajectory_markdown(evaluate_trajectories(traces))
    assert "平均步数：3.67（最大 5）" in traj
    assert "`t-06`" in traj


# --------------------------------------------------------------------------- CLI


def test_cli_eval_answers_passes_and_prints_summary(capsys: pytest.CaptureFixture[str]) -> None:
    code = _cli(
        "answers",
        "--dataset",
        str(SAMPLES / "golden_dataset.jsonl"),
        "--answers",
        str(SAMPLES / "answers.jsonl"),
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "9/10 通过（90.0%）" in out
    assert "qa-10" in out
    assert "达标" in out


def test_cli_eval_answers_fails_threshold(capsys: pytest.CaptureFixture[str]) -> None:
    code = _cli(
        "answers",
        "--dataset",
        str(SAMPLES / "golden_dataset.jsonl"),
        "--answers",
        str(SAMPLES / "answers.jsonl"),
        "--min-pass-rate",
        "0.95",
    )
    out = capsys.readouterr().out
    assert code == 1
    assert "未达标" in out


def test_cli_eval_answers_json_and_out(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    out_md = tmp_path / "reports" / "answers.md"
    code = _cli(
        "answers",
        "--dataset",
        str(SAMPLES / "golden_dataset.jsonl"),
        "--answers",
        str(SAMPLES / "answers.jsonl"),
        "--json",
        "--out",
        str(out_md),
    )
    captured = capsys.readouterr()
    assert code == 0
    payload = json.loads(captured.out)
    assert payload["passed"] == 9
    assert payload["passed_gate"] is True
    assert "报告已写入" in captured.err
    assert out_md.is_file()
    assert "通过：9（90.0%）" in out_md.read_text(encoding="utf-8")


def test_cli_eval_calibrate_lenient_and_strict(capsys: pytest.CaptureFixture[str]) -> None:
    common = ["calibrate", "--human", str(SAMPLES / "human_labels.jsonl")]
    code = _cli(*common, "--judge", str(SAMPLES / "judge_verdicts.jsonl"))
    out = capsys.readouterr().out
    assert code == 1
    assert "kappa=0.800（较强一致）" in out
    assert "漏放率 10.0%" in out
    assert "未达标" in out
    code = _cli(*common, "--judge", str(SAMPLES / "judge_verdicts_strict.jsonl"))
    out = capsys.readouterr().out
    assert code == 0
    assert "kappa=0.900（几乎完全一致）" in out
    assert "达标" in out


def test_cli_eval_calibrate_json(capsys: pytest.CaptureFixture[str]) -> None:
    code = _cli(
        "calibrate",
        "--judge",
        str(SAMPLES / "judge_verdicts.jsonl"),
        "--human",
        str(SAMPLES / "human_labels.jsonl"),
        "--json",
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["kappa"] == pytest.approx(0.8)
    assert payload["false_pass_rate"] == pytest.approx(0.1)
    assert payload["passed_gate"] is False
    assert payload["violations"]


def test_cli_eval_trajectories_pass_and_thresholds(capsys: pytest.CaptureFixture[str]) -> None:
    base = ["trajectories", "--traces", str(SAMPLES / "agent_traces.jsonl")]
    assert _cli(*base) == 0
    out = capsys.readouterr().out
    assert "5/6 成功（83.3%）" in out
    assert "t-06" in out
    assert _cli(*base, "--min-success-rate", "0.9") == 1
    capsys.readouterr()
    assert _cli(*base, "--max-avg-steps", "3") == 1
    capsys.readouterr()


def test_cli_eval_rejects_non_finite_max_avg_steps(capsys: pytest.CaptureFixture[str]) -> None:
    base = ["trajectories", "--traces", str(SAMPLES / "agent_traces.jsonl")]
    for bad in ("nan", "inf"):
        code = _cli(*base, "--max-avg-steps", bad)
        captured = capsys.readouterr()
        assert code == 2
        assert "max_avg_steps 必须是大于 0 的有限数" in captured.err


def test_cli_eval_rejects_trace_without_any_expectation(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    traces = tmp_path / "empty_expect.jsonl"
    traces.write_text(json.dumps({"id": "empty"}, ensure_ascii=False) + "\n", encoding="utf-8")
    code = _cli("trajectories", "--traces", str(traces))
    captured = capsys.readouterr()
    assert code == 2
    assert "没有任何可判定维度" in captured.err


def test_cli_eval_input_errors_exit_2(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code = _cli("answers", "--dataset", str(tmp_path / "nope.jsonl"), "--answers", str(SAMPLES / "answers.jsonl"))
    captured = capsys.readouterr()
    assert code == 2
    assert "错误：" in captured.err
    bad = tmp_path / "bad.jsonl"
    bad.write_text("{oops\n", encoding="utf-8")
    code = _cli("answers", "--dataset", str(bad), "--answers", str(SAMPLES / "answers.jsonl"))
    captured = capsys.readouterr()
    assert code == 2
    assert "不是合法 JSON" in captured.err


def test_cli_eval_rejects_out_of_range_rate(capsys: pytest.CaptureFixture[str]) -> None:
    code = _cli(
        "answers",
        "--dataset",
        str(SAMPLES / "golden_dataset.jsonl"),
        "--answers",
        str(SAMPLES / "answers.jsonl"),
        "--min-pass-rate",
        "1.5",
    )
    captured = capsys.readouterr()
    assert code == 2
    assert "min_pass_rate 必须在 0 到 1 之间" in captured.err


def test_cli_eval_out_write_failure_exit_2(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code = _cli(
        "answers",
        "--dataset",
        str(SAMPLES / "golden_dataset.jsonl"),
        "--answers",
        str(SAMPLES / "answers.jsonl"),
        "--out",
        str(tmp_path),
    )
    captured = capsys.readouterr()
    assert code == 2
    assert "错误：" in captured.err


def test_cli_eval_group_help_and_missing_args(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["eval"]) == 0
    out = capsys.readouterr().out
    assert "answers" in out
    assert "calibrate" in out
    assert "trajectories" in out
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["eval", "answers"])
    assert excinfo.value.code == 2


def test_cli_eval_help(capsys: pytest.CaptureFixture[str]) -> None:
    for sub in ("answers", "calibrate", "trajectories"):
        with pytest.raises(SystemExit) as excinfo:
            cli.main(["eval", sub, "--help"])
        assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "--min-pass-rate" in out
    assert "--min-kappa" in out
    assert "--max-avg-steps" in out
