"""
测试工作闭环验证 - 单元测试
"""

import time
import pytest

from core.analysis.closure import (
    ClosureRecord, verify_remediation, load_records, save_record, get_record,
    render_closure_report,
)
from core.analysis.incident import Incident
from core.device.frame_monitor import FrameSample
from core.device.logcat import LogEntry, LogIssue, parse_logcat


BASE = 1700000000.0


def _frame_inc(rate=25.0, fps=60.0):
    f = FrameSample(seq=0, wall_time=BASE, interval=1.0, package="com.demo",
                    frames=60, janky=int(60 * rate / 100), janky_percent=rate,
                    fps=fps, p95=30, dropped=True, severity="critical",
                    note="drop", causes={"slow_ui": 5}, diagnosis="UI 慢")
    return Incident(id=0, wall_time=BASE, kind="frame_drop", severity="critical",
                    title="掉帧", package="com.demo", frame=f,
                    causes={"slow_ui": 5}, diagnosis="UI 慢")


def _post_frame(rate, fps=60.0, t=BASE + 10):
    return FrameSample(seq=1, wall_time=t, interval=1.0, package="com.demo",
                       frames=60, janky=int(60 * rate / 100), janky_percent=rate,
                       fps=fps, p95=16, dropped=rate >= 10, severity="ok", note="")


def _crash_entries(t=BASE + 10):
    ts = time.strftime("%m-%d %H:%M:%S", time.localtime(t)) + ".000"
    return parse_logcat(
        f"{ts}  1  1 E AndroidRuntime: FATAL EXCEPTION: main\n"
        f"{ts}  1  1 E AndroidRuntime: Process: com.demo, PID: 1\n"
        f"{ts}  1  1 E AndroidRuntime: java.lang.NullPointerException: x\n")


def _err_entries(t=BASE + 10):
    ts = time.strftime("%m-%d %H:%M:%S", time.localtime(t)) + ".000"
    return parse_logcat(
        f"{ts}  1  1 W ActivityTaskManager: Force finishing activity com.demo/.MainActivity\n")


class TestVerify:
    def test_no_post_data(self):
        v = verify_remediation(_frame_inc(), [], [])
        assert v["verdict"] == "无法判定"

    def test_relieved(self):
        v = verify_remediation(_frame_inc(), [_post_frame(0)], [])
        assert v["verdict"] == "已缓解"
        assert v["after"]["janky_percent"] == 0.0

    def test_not_relieved(self):
        v = verify_remediation(_frame_inc(), [_post_frame(25)], [])
        assert v["verdict"] == "未缓解"

    def test_partial(self):
        v = verify_remediation(_frame_inc(), [_post_frame(15)], [])
        assert v["verdict"] == "部分缓解"

    def test_new_critical_overrides(self):
        v = verify_remediation(_frame_inc(), [_post_frame(0)], _crash_entries())
        assert v["verdict"] == "未缓解"
        assert v["after"]["critical"] == 1

    def test_log_only_relieved(self):
        inc = Incident(wall_time=BASE, kind="log", severity="critical",
                       issues=[LogIssue(kind="crash", severity="critical")])
        v = verify_remediation(inc, [_post_frame(0)], [])
        assert v["verdict"] == "已缓解"

    def test_log_only_partial(self):
        inc = Incident(wall_time=BASE, kind="log", severity="critical",
                       issues=[LogIssue(kind="crash", severity="critical")])
        v = verify_remediation(inc, [_post_frame(0)], _err_entries())
        assert v["verdict"] == "部分缓解"


class TestStore:
    def test_save_and_get(self, tmp_path):
        p = str(tmp_path / "closure.json")
        rec = ClosureRecord(key="k1", wall_time=BASE, kind="frame_drop",
                            title="t", status="remediated")
        save_record(rec, p)
        got = get_record("k1", p)
        assert got and got["status"] == "remediated"
        assert got["updated"] > 0

    def test_upsert_no_duplicate(self, tmp_path):
        p = str(tmp_path / "closure.json")
        save_record(ClosureRecord(key="k1", title="a"), p)
        save_record(ClosureRecord(key="k1", title="b", status="verified"), p)
        recs = load_records(p)
        assert len(recs) == 1
        assert recs[0]["title"] == "b" and recs[0]["status"] == "verified"

    def test_load_missing(self, tmp_path):
        assert load_records(str(tmp_path / "nope.json")) == []

    def test_key_format(self):
        assert ClosureRecord.make_key(BASE, "log") == f"{BASE:.3f}|log"


class TestReport:
    def test_empty(self):
        assert "暂无闭环记录" in render_closure_report([])

    def test_contains_verdict_and_defect(self):
        rec = ClosureRecord(key="k", wall_time=BASE, title="掉帧", status="closed",
                            remedies=["重启应用"],
                            verification={"verdict": "已缓解", "note": "ok",
                                          "before": {"janky_percent": 25, "fps": 60, "critical": 1},
                                          "after": {"janky_percent": 0, "fps": 60, "critical": 0}},
                            defect_url="https://x/1", defect_key="1")
        md = render_closure_report([rec])
        assert "已缓解" in md and "重启应用" in md and "https://x/1" in md
        assert "闭环验证汇总" in md