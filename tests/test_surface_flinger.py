"""
SurfaceFlinger 独立渲染路径 - 单元测试
"""

import time
import pytest

from core.device.surface_flinger import (
    LatencyFrame, parse_layer_list, is_app_layer, app_layers, parse_latency,
    count_vsync_miss, make_surface_sample, SurfaceMonitor,
)
from core.device.frame_monitor import FrameSample


REFRESH = 16666666  # 60Hz ns


def _latency_text(actuals, refresh=REFRESH, desired_offset=REFRESH):
    lines = [str(refresh)]
    for a in actuals:
        lines.append(f"{a - desired_offset}\t{a}\t{a - desired_offset}")
    return "\n".join(lines)


LIST_SAMPLE = """Display Root#0
mBelowAppWindowsContainers#0
e08a553 com.android.settings/com.android.settings.Settings#0
com.android.settings/com.android.settings.Settings#0
SurfaceView[com.demo.game/com.demo.game.MainActivity]#0
BLAST#0
com.android.systemui.ImageWallpaper#0
"""


class TestLayerList:
    def test_parse_dedup_hex_prefix(self):
        layers = parse_layer_list(LIST_SAMPLE)
        # 带 hex 前缀的与裸名去重为同一项
        assert layers.count("com.android.settings/com.android.settings.Settings#0") == 1
        assert "Display Root#0" in layers

    def test_is_app_layer(self):
        assert is_app_layer("com.android.settings/com.android.settings.Settings#0")
        assert is_app_layer("SurfaceView[com.demo.game/com.demo.game.MainActivity]#0")
        assert is_app_layer("BLAST#0")
        assert not is_app_layer("Display Root#0")
        assert not is_app_layer("animationLayer#0")

    def test_app_layers_filter(self):
        apps = app_layers(LIST_SAMPLE)
        assert "com.android.settings/com.android.settings.Settings#0" in apps
        assert "SurfaceView[com.demo.game/com.demo.game.MainActivity]#0" in apps
        assert "Display Root#0" not in apps

    def test_empty(self):
        assert parse_layer_list("") == []
        assert app_layers("") == []


class TestParseLatency:
    def test_real_format(self):
        actuals = [1000000000 + i * REFRESH for i in range(5)]
        refresh, frames = parse_latency(_latency_text(actuals))
        assert refresh == REFRESH
        assert len(frames) == 5
        assert frames[0].actual == actuals[0]
        assert frames[0].desired == actuals[0] - REFRESH
        assert frames[-1].actual == actuals[-1]

    def test_sorted_ascending(self):
        text = _latency_text([3000, 1000, 2000], desired_offset=0)
        _, frames = parse_latency(text)
        assert [f.actual for f in frames] == [1000, 2000, 3000]

    def test_skip_invalid_rows(self):
        text = (f"{REFRESH}\n"
                "0\t0\t0\n"                                   # pending
                f"1\t{_INT64_MAX}\t1\n"                        # 未送显
                "bad\trow\n"                                  # 非数字
                "1\t2\n"                                      # 列数不足
                "2000\t3000\t2000\n")                         # 有效帧
        _, frames = parse_latency(text)
        assert len(frames) == 1
        assert frames[0].actual == 3000

    def test_dedup_actual(self):
        text = _latency_text([1000, 1000, 2000], desired_offset=0)
        _, frames = parse_latency(text)
        assert len(frames) == 2

    def test_no_refresh_line(self):
        text = "1000\t1000\t1000\n2000\t2000\t2000"
        refresh, frames = parse_latency(text)
        assert refresh == 0
        assert len(frames) == 2

    def test_empty(self):
        assert parse_latency("") == (0, [])


_INT64_MAX = 9223372036854775807


class TestVsyncMiss:
    def test_normal_no_miss(self):
        assert count_vsync_miss([REFRESH, REFRESH, REFRESH], REFRESH) == 0

    def test_miss(self):
        # 一个间隔 = 2 个 vsync（> 1.5×）判掉帧
        assert count_vsync_miss([REFRESH, REFRESH * 2, REFRESH], REFRESH) == 1

    def test_zero_refresh_fallback(self):
        assert count_vsync_miss([REFRESH * 3], 0) == 1


class TestMakeSurfaceSample:
    def test_healthy(self):
        actuals = [1000 + i * REFRESH for i in range(1, 61)]  # 60 帧
        frames = [LatencyFrame(a - REFRESH, a, a - REFRESH) for a in actuals]
        s = make_surface_sample(frames, 1000, 1.0, REFRESH, 0, "layer#0", time.time())
        assert s.frames == 60
        assert s.janky == 0
        assert abs(s.fps - 60.0) < 0.01
        assert not s.dropped
        assert s.package == "layer#0"

    def test_jank_drop(self):
        # 60 帧中 12 帧间隔翻倍 -> 20% 掉帧
        actuals = [1000]
        for i in range(60):
            step = REFRESH * 2 if i < 12 else REFRESH
            actuals.append(actuals[-1] + step)
        new = actuals[1:]
        frames = [LatencyFrame(a - REFRESH, a, a - REFRESH) for a in new]
        s = make_surface_sample(frames, 1000, 1.0, REFRESH, 0, "layer#0", time.time())
        assert s.frames == 60
        assert s.janky == 12
        assert s.dropped
        assert s.causes["missed_vsync"] == 12
        assert "Vsync" in s.diagnosis

    def test_low_fps_drop(self):
        actuals = [1000 + i * REFRESH for i in range(1, 21)]  # 20 帧 = 20fps
        frames = [LatencyFrame(a - REFRESH, a, a - REFRESH) for a in actuals]
        s = make_surface_sample(frames, 1000, 1.0, REFRESH, 0, "layer#0", time.time())
        assert s.dropped
        assert "FPS" in s.note

    def test_idle(self):
        s = make_surface_sample([], 1000, 1.0, REFRESH, 0, "layer#0", time.time())
        assert s.frames == 0
        assert not s.dropped

    def test_p95(self):
        actuals = [1000]
        for i in range(20):
            actuals.append(actuals[-1] + (REFRESH * 3 if i >= 18 else REFRESH))
        frames = [LatencyFrame(a - REFRESH, a, a - REFRESH) for a in actuals[1:]]
        s = make_surface_sample(frames, 1000, 1.0, REFRESH, 0, "layer#0", time.time())
        assert s.p95 >= 40  # 95 分位间隔约 50ms


class TestSurfaceMonitor:
    def test_start_without_device(self):
        m = SurfaceMonitor()
        assert m.start() is False
        assert m.error

    def test_set_layer(self):
        m = SurfaceMonitor(layer="SurfaceView[com.demo/com.demo.Main]#0")
        assert m.layer == "SurfaceView[com.demo/com.demo.Main]#0"
        m.set_layer("other#0")
        assert m.layer == "other#0"

    def test_ingest_baseline_then_delta(self):
        m = SurfaceMonitor()
        m._interval = 1.0
        base = [LatencyFrame(1000 - REFRESH, 1000, 1000 - REFRESH)]
        m._ingest_latency(base, "layer#0")
        assert m.stats()["samples"] == 1
        assert m.stats()["total_frames"] == 0  # 基线不计帧
        # 第二次：新增 60 帧
        m._last_wall = time.time() - 1.0
        actuals = [1000 + i * REFRESH for i in range(1, 61)]
        new = [LatencyFrame(a - REFRESH, a, a - REFRESH) for a in actuals]
        m._ingest_latency(new, "layer#0")
        st = m.stats()
        assert st["total_frames"] == 60
        assert st["samples"] == 2

    def test_ingest_dedup(self):
        m = SurfaceMonitor()
        m._interval = 1.0
        first = [LatencyFrame(0, 1000, 0), LatencyFrame(0, 2000, 0)]
        m._ingest_latency(first, "layer#0")  # 基线，锚点=2000
        m._last_wall = time.time() - 1.0
        # 滚动窗口仍含 1000/2000，仅 3000 为新帧
        again = [LatencyFrame(0, 1000, 0), LatencyFrame(0, 2000, 0), LatencyFrame(0, 3000, 0)]
        m._ingest_latency(again, "layer#0")
        assert m.stats()["total_frames"] == 1

    def test_load_and_export(self, tmp_path):
        m = SurfaceMonitor()
        actuals = [1000 + i * REFRESH for i in range(1, 61)]
        frames = [LatencyFrame(a - REFRESH, a, a - REFRESH) for a in actuals]
        s = make_surface_sample(frames, 1000, 1.0, REFRESH, 0, "layer#0", time.time())
        m.load_samples([s])
        assert m.stats()["total_frames"] == 60
        out = tmp_path / "sf.csv"
        count = SurfaceMonitor.export(m.snapshot(), str(out))
        assert count == 1
        content = out.read_text(encoding="utf-8-sig")
        assert "layer#0" in content
        assert "FPS" in content

    def test_clear_resets_anchor(self):
        m = SurfaceMonitor()
        m._ingest_latency([LatencyFrame(0, 1000, 0)], "layer#0")
        assert m._last_actual == 1000
        m.clear_buffer()
        assert m._last_actual == 0
        assert m.stats()["samples"] == 0