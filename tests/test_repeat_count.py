"""执行次数（repeat_count）通用重复展开的单元测试"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.execution.engine import ExecutionEngine
from core.device.manager import DeviceManager
from core.testcase.model import TestCase, TestStep, TestStatus, StepType


def _engine():
    return ExecutionEngine(DeviceManager())


def _case(cid="TC1", name="示例用例", steps=1):
    c = TestCase(case_id=cid, name=name)
    c.steps = [
        TestStep(step_type=StepType.WAIT, description=f"等待{i}", params={"seconds": 0})
        for i in range(steps)
    ]
    return c


def test_repeat_one_returns_same_list():
    eng = _engine()
    eng.set_config(repeat_count=1)
    cases = [_case()]
    out = eng._expand_repeats(cases)
    assert out is cases or out == cases
    assert len(out) == 1
    assert out[0].case_id == "TC1"


def test_repeat_three_unique_ids_and_names():
    eng = _engine()
    eng.set_config(repeat_count=3)
    out = eng._expand_repeats([_case()])
    assert len(out) == 3
    ids = [c.case_id for c in out]
    assert ids == ["TC1_r1", "TC1_r2", "TC1_r3"]
    assert len(set(ids)) == 3
    assert out[0].name == "示例用例（第1/3次）"
    assert out[2].name == "示例用例（第3/3次）"
    assert all(c.parent_id == "TC1" for c in out)


def test_repeat_copies_are_independent():
    eng = _engine()
    eng.set_config(repeat_count=3)
    src = _case(steps=2)
    out = eng._expand_repeats([src])
    # 修改一轮的步骤/状态不应影响其它轮或原始用例
    out[0].steps[0].description = "改动了"
    out[0].status = TestStatus.PASSED
    assert out[1].steps[0].description == "等待0"
    assert out[2].steps[0].description == "等待0"
    assert src.steps[0].description == "等待0"
    assert src.status == TestStatus.PENDING
    assert all(c.status == TestStatus.PENDING for c in out[1:])
    # 名称不叠加
    assert out[1].name == "示例用例（第2/3次）"


def test_repeat_multiple_cases():
    eng = _engine()
    eng.set_config(repeat_count=2)
    out = eng._expand_repeats([_case("A", "甲"), _case("B", "乙")])
    assert len(out) == 4
    assert [c.case_id for c in out] == ["A_r1", "A_r2", "B_r1", "B_r2"]


def test_repeat_orthogonal_to_parameters():
    eng = _engine()
    eng.set_config(repeat_count=2)
    c = _case("P", "参数化")
    c.parameter_sets = [{"keyword": "x"}, {"keyword": "y"}]
    expanded = eng._expand_parameterized_case(c)
    assert len(expanded) == 2
    out = eng._expand_repeats(expanded)
    assert len(out) == 4  # 2 组参数 × 2 轮
    assert len({x.case_id for x in out}) == 4


def test_set_config_clamps_repeat():
    eng = _engine()
    eng.set_config(repeat_count=0)
    assert eng._repeat_count == 1
    eng.set_config(repeat_count=-5)
    assert eng._repeat_count == 1
    eng.set_config(repeat_count=7)
    assert eng._repeat_count == 7


def test_empty_list():
    eng = _engine()
    eng.set_config(repeat_count=5)
    assert eng._expand_repeats([]) == []