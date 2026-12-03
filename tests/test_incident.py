"""
问题时间线对齐 / 解决方案 / 一键修复 - 单元测试
"""

import time
import pytest

from core.analysis.incident import (
    log_ts_to_epoch, align_incidents, recommend_remedies, one_click_plan,
    execute_remedy, execute_plan, Incident, REMEDIES,
)
from core.device.frame_monitor import FrameSample
from core.device.logcat import LogEntry, LogIssue


BASE = 1700000000.0


def _ts(epoch):
    return time.strftime("%m-%d %H:%M:%S", time.localtime(epoch)) + ".000"


def _entry(epoch, level="E", tag="Test", msg="boom"):
    lt = time.localtime(epoch)
    return LogEntry(date=time.strftime("%m-%d", lt),
                    time=time.strftime("%H:%M:%S", lt) + ".000",
                    level=level, tag=tag, message=msg)


def _issue(epoch, kind="crash", severity="critical", pkg="com.demo"):
    return LogIssue(kind=kind, severity=severity, title=kind,
                    timestamp=_ts(epoch), tag="AndroidRuntime", package=pkg,
                    summary="NullPointerException", suggestion="空指针，检查对象初始化")


def _drop(epoch, causes=None, sev="warning"):
    return FrameSample(seq=0, wall_time=epoch, interval=1.0, package="com.demo",
                       frames=60, janky=12, janky_percent=20.0, fps=60.0, p95=20,
                       dropped=True, severity=sev, note="掉帧率 20%",
                       causes=causes or {"slow_ui": 10}, diagnosis="UI 线程慢×10")


class TestTimestamp:
    def test_roundtrip(self):
        e = log_ts_to_epoch(_ts(BASE), now=BASE)
        assert e is not None
        assert abs(e - BASE) < 1.0

    def test_time_only(self):
        lt = time.localtime(BASE)
        ts = time.strftime("%H:%M:%S", lt)
        e = log_ts_to_epoch(ts, now=BASE)
        assert e is not None
        assert abs(e - BASE) < 1.0

    def test_invalid(self):
        assert log_ts_to_epoch("", now=BASE) is None
        assert log_ts_to_epoch("not a time", now=BASE) is None
        assert log_ts_to_epoch("13-45 99:99:99", now=BASE) is None

    def test_millis(self):
        e = log_ts_to_epoch(_ts(BASE)[:-4] + ".500", now=BASE)
        assert e is not None
        assert abs(e - (BASE + 0.5)) < 1.0


class TestAlign:
    def test_combined(self):
        frames = [_drop(BASE)]
        entries = [_entry(BASE + 0.5, "E", "AndroidRuntime", "FATAL")]
        issues = [_issue(BASE + 1.0)]
        incs = align_incidents(frames, entries, window=2.0, issues=issues, now=BASE)
        assert len(incs) == 1
        assert incs[0].kind == "combined"
        assert incs[0].severity == "critical"
        assert incs[0].issues and incs[0].evidence
        assert incs[0].remedies

    def test_frame_only(self):
        incs = align_incidents([_drop(BASE)], [], window=2.0, issues=[], now=BASE)
        assert len(incs) == 1
        assert incs[0].kind == "frame_drop"

    def test_log_only_separate(self):
        frames = [_drop(BASE)]
        issues = [_issue(BASE + 100)]  # 窗口外
        incs = align_incidents(frames, [], window=2.0, issues=issues, now=BASE)
        assert len(incs) == 2
        kinds = {i.kind for i in incs}
        assert kinds == {"frame_drop", "log"}

    def test_issue_absorbed_not_duplicated(self):
        frames = [_drop(BASE)]
        issues = [_issue(BASE + 1.0)]
        incs = align_incidents(frames, [], window=2.0, issues=issues, now=BASE)
        assert len(incs) == 1  # 被掉帧吸收，不再单独成事件

    def test_sorted_and_ids(self):
        frames = [_drop(BASE + 5), _drop(BASE)]
        incs = align_incidents(frames, [], window=2.0, issues=[], now=BASE)
        assert [i.wall_time for i in incs] == [BASE, BASE + 5]
        assert [i.id for i in incs] == [0, 1]

    def test_window_boundary(self):
        frames = [_drop(BASE)]
        issues = [_issue(BASE + 3.0)]
        incs = align_incidents(frames, [], window=2.0, issues=issues, now=BASE)
        assert len(incs) == 2  # 3s > 2s 窗口


class TestRemedies:
    def test_slow_ui_restart_first(self):
        inc = Incident(frame=_drop(BASE, {"slow_ui": 5}), causes={"slow_ui": 5})
        keys = [r.key for r in recommend_remedies(inc)]
        assert keys[0] == "restart_app"
        assert "disable_animations" in keys

    def test_bitmap_trim(self):
        inc = Incident(frame=_drop(BASE, {"slow_bitmap": 3}), causes={"slow_bitmap": 3})
        keys = [r.key for r in recommend_remedies(inc)]
        assert keys[0] == "trim_caches"

    def test_crash_remedies(self):
        inc = Incident(issues=[_issue(BASE, "crash")])
        keys = [r.key for r in recommend_remedies(inc)]
        assert "restart_app" in keys and "capture_bugreport" in keys

    def test_oom_remedies(self):
        inc = Incident(issues=[_issue(BASE, "oom")])
        keys = [r.key for r in recommend_remedies(inc)]
        assert "kill_background" in keys and "trim_caches" in keys

    def test_one_click_excludes_high(self):
        inc = Incident(frame=_drop(BASE), causes={"slow_ui": 1})
        inc.remedies = recommend_remedies(inc)
        plan = one_click_plan(inc)
        assert plan and all(r.risk != "high" for r in plan)


class _FakeDevice:
    def __init__(self):
        self.calls = []

    def shell(self, cmd, timeout=30.0):
        self.calls.append((cmd, timeout))
        return True, "ok"


class TestExecute:
    def test_pkg_substitution(self):
        dev = _FakeDevice()
        res = execute_remedy(dev, REMEDIES["restart_app"], "com.demo")
        assert dev.calls[0][0] == "am force-stop com.demo"
        assert "com.demo" in dev.calls[1][0]
        assert all(r["ok"] for r in res)

    def test_missing_pkg_skips(self):
        dev = _FakeDevice()
        res = execute_remedy(dev, REMEDIES["restart_app"], "")
        assert dev.calls == []
        assert all(not r["ok"] for r in res)

    def test_no_device(self):
        res = execute_remedy(None, REMEDIES["kill_background"], "")
        assert res and not res[0]["ok"]

    def test_no_pkg_command_runs(self):
        dev = _FakeDevice()
        execute_remedy(dev, REMEDIES["kill_background"], "")
        assert dev.calls[0][0] == "am kill-all"

    def test_execute_plan_aggregates(self):
        dev = _FakeDevice()
        plan = [REMEDIES["kill_background"], REMEDIES["disable_animations"]]
        res = execute_plan(dev, plan, "")
        assert len(res) == 1 + 3
        assert all(r["ok"] for r in res)
        assert {r["remedy"] for r in res} == {"清理后台进程", "关闭系统动画"}