"""
掉帧 / 帧率监控 - 单元测试
"""

import time
import pytest

from core.device.frame_monitor import (
    FrameStats, FrameSample, FrameMonitor, parse_gfxinfo,
    compute_delta, evaluate_sample, make_sample,
    cause_delta, diagnose_causes, cause_summary,
)


GFXINFO = """Applications Graphics Acceleration Info:
Uptime: 2714861 Realtime: 2714861

** Graphics info for pid 1939 [com.android.settings] **

Stats since: 4620459715ns
Total frames rendered: 331
Janky frames: 8 (2.42%)
50th percentile: 5ms
90th percentile: 6ms
95th percentile: 12ms
99th percentile: 27ms
Number Missed Vsync: 0
Number High input latency: 164
Number Slow UI thread: 5
Number Slow bitmap uploads: 0
Number Slow issue draw commands: 3
Number Frame deadline missed: 6
HISTOGRAM: 5ms=294 6ms=4
"""


def _stats(total, janky, pct=95, val=12, t=None):
    return FrameStats(package="com.demo.app", wall_time=t or time.time(),
                      total_frames=total, janky_frames=janky,
                      janky_percent=(janky / total * 100 if total else 0),
                      percentiles={pct: val})


class TestParsing:
    def test_parse_real_output(self):
        s = parse_gfxinfo(GFXINFO)
        assert s is not None
        assert s.total_frames == 331
        assert s.janky_frames == 8
        assert abs(s.janky_percent - 2.42) < 0.01
        assert s.percentiles == {50: 5, 90: 6, 95: 12, 99: 27}
        assert s.counters["slow_ui"] == 5
        assert s.counters["missed_vsync"] == 0
        assert s.counters["frame_deadline_missed"] == 6
        assert s.pid == "1939"
        assert s.package == "com.android.settings"

    def test_parse_explicit_package(self):
        s = parse_gfxinfo(GFXINFO, package="com.override")
        assert s.package == "com.override"

    def test_parse_no_stats(self):
        assert parse_gfxinfo("") is None
        assert parse_gfxinfo("No process found.") is None


class TestDelta:
    def test_normal_delta(self):
        prev = _stats(100, 5)
        curr = _stats(160, 9)
        assert compute_delta(prev, curr, 1.0) == (60, 4)

    def test_first_sample(self):
        curr = _stats(50, 2)
        assert compute_delta(None, curr, 1.0) == (50, 2)

    def test_counter_reset(self):
        prev = _stats(500, 30)
        curr = _stats(20, 1)  # 进程重启计数回退
        assert compute_delta(prev, curr, 1.0) == (20, 1)


class TestEvaluate:
    def test_idle_not_drop(self):
        dropped, sev, note = evaluate_sample(0, 0, 1.0)
        assert not dropped
        assert sev == "ok"

    def test_healthy(self):
        dropped, sev, _ = evaluate_sample(60, 1, 1.0)  # 60fps 1.7%
        assert not dropped
        assert sev == "ok"

    def test_high_jank_drop(self):
        dropped, sev, note = evaluate_sample(60, 12, 1.0)  # 20%
        assert dropped
        assert sev == "warning"
        assert "掉帧率" in note

    def test_low_fps_drop(self):
        dropped, sev, note = evaluate_sample(20, 0, 1.0)  # 20fps
        assert dropped
        assert "FPS" in note

    def test_severe(self):
        dropped, sev, _ = evaluate_sample(60, 30, 1.0)  # 50%
        assert dropped
        assert sev == "critical"

    def test_custom_threshold(self):
        dropped, _, _ = evaluate_sample(60, 3, 1.0, jank_threshold=2.0)  # 5% >= 2%
        assert dropped


class TestMakeSample:
    def test_sample_fields(self):
        prev = _stats(100, 5, t=1000.0)
        curr = _stats(160, 17, t=1001.0)  # 60 帧 12 掉帧 = 20%
        s = make_sample(prev, curr, 1.0, seq=3)
        assert s.seq == 3
        assert s.frames == 60
        assert s.janky == 12
        assert abs(s.fps - 60.0) < 0.01
        assert abs(s.janky_percent - 20.0) < 0.01
        assert s.dropped
        assert s.p95 == 12


class TestMonitor:
    def test_start_without_device(self):
        m = FrameMonitor()
        assert m.start() is False
        assert m.error

    def test_load_and_stats(self):
        m = FrameMonitor()
        samples = [
            make_sample(None, _stats(60, 1, t=1000.0), 1.0, 0),
            make_sample(_stats(60, 1, t=1000.0), _stats(120, 13, t=1001.0), 1.0, 1),
        ]
        m.load_samples(samples)
        st = m.stats()
        assert st["samples"] == 2
        assert st["total_frames"] == 120
        assert st["total_janky"] == 13
        assert st["drop_count"] == 1
        assert st["avg_fps"] == 60.0

    def test_samples_after(self):
        m = FrameMonitor()
        m.load_samples([make_sample(None, _stats(60, 0, t=1000.0), 1.0, 0)])
        new, latest = m.samples_after(-1)
        assert len(new) == 1
        assert latest == 0
        new2, _ = m.samples_after(latest)
        assert new2 == []

    def test_clear(self):
        m = FrameMonitor()
        m.load_samples([make_sample(None, _stats(60, 0), 1.0, 0)])
        m.clear_buffer()
        assert m.stats()["samples"] == 0
        assert m.stats()["total_frames"] == 0

    def test_export_csv(self, tmp_path):
        m = FrameMonitor()
        samples = [make_sample(None, _stats(60, 6, t=1000.0), 1.0, 0)]
        out = tmp_path / "frames.csv"
        count = FrameMonitor.export(samples, str(out))
        assert count == 1
        content = out.read_text(encoding="utf-8-sig")
        assert "FPS" in content
        assert "com.demo.app" in content
        assert "掉帧" in content


def _cstats(total, janky, counters, t=None):
    s = _stats(total, janky, t=t)
    s.counters = dict(counters)
    return s


class TestCauseDiagnosis:
    def test_cause_delta(self):
        prev = _cstats(100, 5, {"slow_ui": 2, "slow_draw": 1})
        curr = _cstats(160, 12, {"slow_ui": 6, "slow_draw": 1, "missed_vsync": 3})
        d = cause_delta(prev, curr)
        assert d["slow_ui"] == 4
        assert d["slow_draw"] == 0
        assert d["missed_vsync"] == 3

    def test_cause_delta_reset(self):
        prev = _cstats(500, 30, {"slow_ui": 20})
        curr = _cstats(20, 1, {"slow_ui": 2})
        assert cause_delta(prev, curr)["slow_ui"] == 2

    def test_diagnose_ranked(self):
        text = diagnose_causes({"slow_ui": 8, "slow_draw": 2, "missed_vsync": 0}, 10)
        assert "UI 线程慢×8" in text
        assert text.index("UI 线程慢") < text.index("绘制命令慢")

    def test_diagnose_no_breakdown(self):
        assert "未细分" in diagnose_causes({}, 5)
        assert diagnose_causes({}, 0) == ""

    def test_cause_summary(self):
        assert cause_summary({"slow_ui": 3, "slow_bitmap": 0}) == "UI 线程慢 3"
        assert cause_summary({}) == "无细分成因"

    def test_make_sample_diagnosis(self):
        prev = _cstats(100, 5, {"slow_ui": 2}, t=1000.0)
        curr = _cstats(160, 25, {"slow_ui": 12}, t=1001.0)  # 60帧20掉帧=33%
        s = make_sample(prev, curr, 1.0, 0)
        assert s.dropped
        assert s.causes["slow_ui"] == 10
        assert "UI 线程慢" in s.diagnosis

    def test_low_fps_drop_fallback_diagnosis(self):
        prev = _stats(100, 0, t=1000.0)
        curr = _stats(120, 0, t=1001.0)  # 20fps < 30，无掉帧帧
        s = make_sample(prev, curr, 1.0, 0)
        assert s.dropped
        assert s.janky == 0
        assert "帧率低于阈值" in s.diagnosis

    def test_monitor_cause_stats(self):
        m = FrameMonitor()
        prev = _cstats(100, 5, {"slow_ui": 2}, t=1000.0)
        curr = _cstats(160, 25, {"slow_ui": 12}, t=1001.0)
        m.load_samples([make_sample(prev, curr, 1.0, 0)])
        st = m.stats()
        assert st["causes"]["slow_ui"] == 10
        assert st["drop_count"] == 1

    def test_export_has_cause(self, tmp_path):
        prev = _cstats(100, 5, {"slow_ui": 2}, t=1000.0)
        curr = _cstats(160, 25, {"slow_ui": 12}, t=1001.0)
        out = tmp_path / "frames.csv"
        FrameMonitor.export([make_sample(prev, curr, 1.0, 0)], str(out))
        content = out.read_text(encoding="utf-8-sig")
        assert "掉帧原因" in content
        assert "UI 线程慢" in content