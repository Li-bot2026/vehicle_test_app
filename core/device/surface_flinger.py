"""
SurfaceFlinger 独立渲染路径
============================
gfxinfo 只统计应用 UI 线程（View 体系）的渲染。视频播放、游戏、相机预览等
通过 SurfaceView / TextureView 独立送显的内容，gfxinfo 看不到。本模块改用
`adb shell dumpsys SurfaceFlinger --latency <图层名>` 直接读取合成器记录的
逐帧送显时间戳，计算该图层的真实 FPS 与掉帧。

输出格式（实测）：
    16666666                                  <- 首行：显示刷新周期(ns)，60Hz≈16.67ms
    3399600638621  3399616619231  3399600638621   <- desired / actual / ready (ns)
    ...（最多 128 行滚动窗口）

设计要点：
- 复用 frame_monitor 的 FrameSample / evaluate_sample / 成因诊断 / 环形缓冲 / 导出，
  使 UI 面板无需区分测量路径即可展示。
- --latency 是最近 128 帧的滚动窗口：以 actualPresentTime 单调递增去重，
  仅统计上次采样之后新送显的帧。采样间隔内新帧须 < 128，否则会漏计（高刷屏建议 ≤1s）。
- 掉帧判定：相邻帧送显间隔 > 刷新周期 × 1.5 视为错过 Vsync（该帧占用了 2+ 个 vsync）。
- 解析与判定均为纯函数，便于单元测试与离线分析。
"""

import re
import time
from dataclasses import dataclass
from typing import List, Optional, Tuple

from loguru import logger

from core.device.frame_monitor import (
    FrameMonitor, FrameSample, evaluate_sample, diagnose_causes, CAUSE_INFO,
)

_INT64_MAX = 9223372036854775807
_DEFAULT_REFRESH_NS = 16666666  # 60Hz
# 送显间隔超过刷新周期的该倍数即判为错过 Vsync（掉帧）
_VSYNC_MISS_FACTOR = 1.5
_HEX_PREFIX_RE = re.compile(r"^[0-9a-fA-F]{6,8}\s+(.+)$")


# ============================================================
# 解析（纯函数）
# ============================================================

@dataclass
class LatencyFrame:
    """一帧的送显时间戳（纳秒）"""
    desired: int = 0   # 应用期望送显时间
    actual: int = 0    # 合成器实际送显时间
    ready: int = 0     # 帧就绪时间


def parse_layer_list(text: str) -> List[str]:
    """解析 `dumpsys SurfaceFlinger --list`，返回去重后的图层名（保持出现顺序）"""
    seen = set()
    out: List[str] = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        m = _HEX_PREFIX_RE.match(s)
        if m:
            s = m.group(1).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def is_app_layer(name: str) -> bool:
    """是否为应用相关图层（含 包名/Activity，或 SurfaceView/BLAST/Media 等独立渲染层）"""
    if not name:
        return False
    if "/" in name:
        return True
    low = name.lower()
    return any(k in low for k in ("surfaceview", "blast", "media", "video", "game"))


def app_layers(text: str) -> List[str]:
    """从 --list 中筛出应用相关图层，供 UI 选择"""
    return [n for n in parse_layer_list(text) if is_app_layer(n)]


def parse_latency(text: str) -> Tuple[int, List[LatencyFrame]]:
    """
    解析 `--latency` 输出。返回 (刷新周期ns, 有效帧列表[按 actual 升序])。
    跳过空行、非三列行、以及 pending/无效帧（actual<=0 或 ==INT64_MAX）。
    """
    lines = [l for l in (text or "").splitlines() if l.strip()]
    if not lines:
        return 0, []
    refresh = 0
    idx = 0
    first = lines[0].split()
    if len(first) == 1 and first[0].isdigit():
        refresh = int(first[0])
        idx = 1
    frames: List[LatencyFrame] = []
    seen_actual = set()
    for line in lines[idx:]:
        parts = line.split()
        if len(parts) < 3:
            continue
        try:
            d, a, r = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        if a <= 0 or a >= _INT64_MAX or d < 0 or r < 0:
            continue
        if a in seen_actual:
            continue
        seen_actual.add(a)
        frames.append(LatencyFrame(desired=d, actual=a, ready=r))
    frames.sort(key=lambda f: f.actual)
    return refresh, frames


# ============================================================
# 区间统计（纯函数）
# ============================================================

def _percentile(values: List[float], pct: int) -> int:
    if not values:
        return 0
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(round(pct / 100.0 * (len(s) - 1)))))
    return int(s[k])


def count_vsync_miss(intervals_ns: List[int], refresh_ns: int) -> int:
    """送显间隔超过刷新周期 ×1.5 的帧数（错过 Vsync）"""
    if refresh_ns <= 0:
        refresh_ns = _DEFAULT_REFRESH_NS
    threshold = refresh_ns * _VSYNC_MISS_FACTOR
    return sum(1 for iv in intervals_ns if iv > threshold)


def make_surface_sample(new_frames: List[LatencyFrame], anchor_actual: int,
                        interval: float, refresh_ns: int, seq: int,
                        layer: str, wall_time: float,
                        jank_threshold: float = 10.0,
                        min_fps: float = 30.0) -> FrameSample:
    """由本区间新送显帧构造 FrameSample（与 gfxinfo 路径同构，UI 可直接复用）"""
    n = len(new_frames)
    # 相邻送显间隔（首帧以上次采样末帧为锚点）
    intervals: List[int] = []
    prev = anchor_actual
    for f in new_frames:
        if prev > 0:
            intervals.append(f.actual - prev)
        prev = f.actual
    missed = count_vsync_miss(intervals, refresh_ns)
    frames, janky = n, missed
    dropped, severity, note = evaluate_sample(
        frames, janky, interval, jank_threshold, min_fps)
    rate = (janky / frames * 100.0) if frames > 0 else 0.0
    fps = (frames / interval) if interval > 0 else 0.0
    p95_ms = _percentile([iv / 1e6 for iv in intervals], 95)
    causes = {"missed_vsync": missed} if missed else {}
    diagnosis = diagnose_causes(causes, janky) if dropped else ""
    if dropped and not diagnosis:
        diagnosis = ("帧率低于阈值但送显间隔正常：界面静止时属正常；"
                     "若操作中仍偏低，多为渲染负载/垂直同步限制，建议用 systrace / Perfetto 定位。")
    return FrameSample(
        seq=seq, wall_time=wall_time, interval=interval, package=layer,
        frames=frames, janky=janky, janky_percent=rate, fps=fps, p95=p95_ms,
        dropped=dropped, severity=severity, note=note,
        causes=causes, diagnosis=diagnosis)


# ============================================================
# 采样引擎（复用 FrameMonitor 的缓冲/统计/导出）
# ============================================================

class SurfaceMonitor(FrameMonitor):
    """SurfaceFlinger --latency 定时采样引擎（独立渲染层 FPS / 掉帧）"""

    def __init__(self, adb_device=None, layer: str = "",
                 interval: float = 1.0, buffer_size: int = 3600,
                 jank_threshold: float = 10.0, min_fps: float = 30.0):
        super().__init__(adb_device, package=layer, interval=interval,
                         buffer_size=buffer_size, jank_threshold=jank_threshold,
                         min_fps=min_fps)
        self._layer = layer or ""
        self._last_actual = 0          # 上次采样末帧 actual（去重锚点）
        self._last_wall = 0.0          # 上次采样墙钟
        self._refresh_ns = _DEFAULT_REFRESH_NS

    # ---------- 目标图层 ----------

    def set_layer(self, layer: str):
        self._layer = layer or ""
        self._package = self._layer

    @property
    def layer(self) -> str:
        return self._layer

    def list_layers(self) -> List[str]:
        """列出应用相关图层（供 UI 选择）"""
        if self._device is None:
            return []
        try:
            ok, out = self._device.shell("dumpsys SurfaceFlinger --list", timeout=10.0)
            return app_layers(out) if ok else []
        except Exception as e:
            logger.debug(f"列出 SurfaceFlinger 图层失败: {e}")
            return []

    def _resolve_layer(self) -> str:
        if self._layer:
            return self._layer
        # 未指定图层：取前台应用包名，匹配其主窗口图层
        try:
            pkg, _ = self._device.get_foreground_app()
        except Exception:
            pkg = ""
        if not pkg:
            return ""
        for name in self.list_layers():
            if name.startswith(pkg + "/") or f"SurfaceView[{pkg}" in name:
                return name
        return ""

    # ---------- 采样循环 ----------

    def _loop(self):
        while self._running:
            t0 = time.time()
            layer = self._resolve_layer()
            if not layer:
                self.error = "无法确定目标图层（请指定图层名或确保应用在前台）"
                self._fail_count += 1
            else:
                ok, out = self._device.shell(
                    f'dumpsys SurfaceFlinger --latency "{layer}"', timeout=10.0)
                refresh, frames = parse_latency(out) if ok else (0, [])
                if not frames:
                    self._fail_count += 1
                    self.error = f"未获取到图层 {layer} 的送显记录（可能未渲染或图层名有误）"
                else:
                    self._fail_count = 0
                    self.error = ""
                    if refresh > 0:
                        self._refresh_ns = refresh
                    self._ingest_latency(frames, layer)
            elapsed = time.time() - t0
            time.sleep(max(0.05, self._interval - elapsed))
        self._running = False

    def _ingest_latency(self, frames: List[LatencyFrame], layer: str):
        now = time.time()
        if self._last_actual == 0:
            # 首个快照仅作基线：滚动窗口里的历史帧不计入区间，避免 FPS 虚高
            self._last_actual = frames[-1].actual
            self._last_wall = now
            sample = FrameSample(
                seq=self._seq, wall_time=now, interval=self._interval,
                package=layer, frames=0, janky=0, janky_percent=0.0, fps=0.0,
                p95=0, dropped=False, severity="ok", note="基线采样")
            self._push_sample(sample)
            return
        new = [f for f in frames if f.actual > self._last_actual]
        interval = now - self._last_wall
        if interval <= 0:
            interval = self._interval
        sample = make_surface_sample(
            new, self._last_actual, interval, self._refresh_ns, self._seq,
            layer, now, self.jank_threshold, self.min_fps)
        self._last_actual = frames[-1].actual
        self._last_wall = now
        self._push_sample(sample)

    # ---------- 重置 ----------

    def reset_device_stats(self) -> bool:
        """清空设备端该图层的 latency 滚动窗口（--latency-clear）"""
        layer = self._resolve_layer()
        if self._device is None or not layer:
            return False
        try:
            ok, _ = self._device.shell(
                f'dumpsys SurfaceFlinger --latency-clear "{layer}"', timeout=10.0)
            if ok:
                with self._lock:
                    self._last_actual = 0
                    self._last_wall = 0.0
            return ok
        except Exception as e:
            logger.debug(f"重置 SurfaceFlinger latency 失败: {e}")
            return False

    def clear_buffer(self):
        super().clear_buffer()
        with self._lock:
            self._last_actual = 0
            self._last_wall = 0.0