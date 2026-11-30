"""
掉帧 / 帧率监控引擎
====================
通过 `adb shell dumpsys gfxinfo <包名>` 采样应用渲染统计，计算每个采样区间的
新增帧数、Janky（掉帧）比例与近似 FPS，判定是否掉帧并分级。

设计要点：
- 不依赖 Qt，后台线程定时采样 + 环形缓冲，UI 轮询读取（与 LogcatMonitor 一致）。
- 累计计数器做差得到区间增量；进程重启导致计数回退时按重置处理。
- 解析与判定均为纯函数，便于单元测试与离线分析。
- 空闲（区间无新帧）不判为掉帧，避免误报。
"""

import re
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import List, Optional, Dict, Tuple

from loguru import logger

if sys.platform == "win32":
    _CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW
else:
    _CREATE_NO_WINDOW = 0


# ============================================================
# 解析
# ============================================================

_TOTAL_RE = re.compile(r"Total frames rendered:\s*(\d+)")
_JANKY_RE = re.compile(r"Janky frames:\s*(\d+)\s*\(([\d.]+)%\)")
_PCT_RE = re.compile(r"(\d+)th percentile:\s*(\d+)ms")
_PID_RE = re.compile(r"Graphics info for pid\s*(\d+)\s*\[([^\]]+)\]")
_NUM_RE = {
    "missed_vsync": re.compile(r"Number Missed Vsync:\s*(\d+)"),
    "high_input_latency": re.compile(r"Number High input latency:\s*(\d+)"),
    "slow_ui": re.compile(r"Number Slow UI thread:\s*(\d+)"),
    "slow_bitmap": re.compile(r"Number Slow bitmap uploads:\s*(\d+)"),
    "slow_draw": re.compile(r"Number Slow issue draw commands:\s*(\d+)"),
    "frame_deadline_missed": re.compile(r"Number Frame deadline missed:\s*(\d+)"),
}


@dataclass
class FrameStats:
    """一次 gfxinfo 累计快照"""
    package: str = ""
    pid: str = ""
    wall_time: float = 0.0
    total_frames: int = 0
    janky_frames: int = 0
    janky_percent: float = 0.0
    percentiles: Dict[int, int] = field(default_factory=dict)
    counters: Dict[str, int] = field(default_factory=dict)
    raw: str = ""


def parse_gfxinfo(text: str, package: str = "") -> Optional[FrameStats]:
    """解析 dumpsys gfxinfo 输出；无渲染统计时返回 None"""
    if not text:
        return None
    m = _TOTAL_RE.search(text)
    if not m:
        return None
    stats = FrameStats(package=package, wall_time=time.time(),
                       total_frames=int(m.group(1)), raw=text)
    jm = _JANKY_RE.search(text)
    if jm:
        stats.janky_frames = int(jm.group(1))
        stats.janky_percent = float(jm.group(2))
    for pm in _PCT_RE.finditer(text):
        stats.percentiles[int(pm.group(1))] = int(pm.group(2))
    pidm = _PID_RE.search(text)
    if pidm:
        stats.pid = pidm.group(1)
        if not stats.package:
            stats.package = pidm.group(2)
    for key, rx in _NUM_RE.items():
        nm = rx.search(text)
        if nm:
            stats.counters[key] = int(nm.group(1))
    return stats


# ============================================================
# 区间增量与掉帧判定（纯函数）
# ============================================================

@dataclass
class FrameSample:
    """一个采样区间的统计"""
    seq: int = 0
    wall_time: float = 0.0
    interval: float = 1.0
    package: str = ""
    frames: int = 0              # 区间新增帧
    janky: int = 0               # 区间新增掉帧
    janky_percent: float = 0.0   # 区间掉帧比例
    fps: float = 0.0             # 近似 FPS
    p95: int = 0                 # 最新 95 分位帧耗时(ms)
    dropped: bool = False
    severity: str = "ok"         # ok / warning / critical
    note: str = ""
    causes: Dict[str, int] = field(default_factory=dict)  # 区间各成因增量
    diagnosis: str = ""          # 掉帧原因中文解释


def compute_delta(prev: Optional[FrameStats], curr: FrameStats,
                  interval: float) -> Tuple[int, int]:
    """由累计快照求区间增量；计数回退（进程重启）按重置处理"""
    if prev is None or curr.total_frames < prev.total_frames:
        return curr.total_frames, curr.janky_frames
    return (curr.total_frames - prev.total_frames,
            max(0, curr.janky_frames - prev.janky_frames))


def evaluate_sample(frames: int, janky: int, interval: float,
                    jank_threshold: float = 10.0,
                    min_fps: float = 30.0) -> Tuple[bool, str, str]:
    """
    判定区间是否掉帧。返回 (dropped, severity, note)。
    空闲（frames==0）不判掉帧。
    """
    if frames <= 0 or interval <= 0:
        return False, "ok", "无新帧（空闲）"
    fps = frames / interval
    rate = janky / frames * 100.0
    reasons = []
    if rate >= jank_threshold:
        reasons.append(f"掉帧率 {rate:.1f}% ≥ {jank_threshold:g}%")
    if fps < min_fps:
        reasons.append(f"FPS {fps:.1f} < {min_fps:g}")
    if not reasons:
        return False, "ok", f"FPS {fps:.1f} / 掉帧率 {rate:.1f}%"
    severe = rate >= max(30.0, jank_threshold * 2) or fps < min_fps * 0.5
    return True, ("critical" if severe else "warning"), "；".join(reasons)


def make_sample(prev: Optional[FrameStats], curr: FrameStats, interval: float,
                seq: int, jank_threshold: float = 10.0,
                min_fps: float = 30.0) -> FrameSample:
    frames, janky = compute_delta(prev, curr, interval)
    dropped, severity, note = evaluate_sample(
        frames, janky, interval, jank_threshold, min_fps)
    rate = (janky / frames * 100.0) if frames > 0 else 0.0
    fps = (frames / interval) if interval > 0 else 0.0
    causes = cause_delta(prev, curr)
    diagnosis = diagnose_causes(causes, janky) if dropped else ""
    if dropped and not diagnosis:
        diagnosis = ("帧率低于阈值但 gfxinfo 未记录掉帧成因：界面静止时属正常；"
                     "若操作中仍偏低，多为渲染负载/垂直同步限制，建议用 systrace / Perfetto 定位。")
    return FrameSample(
        seq=seq, wall_time=curr.wall_time, interval=interval,
        package=curr.package, frames=frames, janky=janky,
        janky_percent=rate, fps=fps, p95=curr.percentiles.get(95, 0),
        dropped=dropped, severity=severity, note=note,
        causes=causes, diagnosis=diagnosis)


# ============================================================
# 掉帧成因诊断（gfxinfo 细分计数）
# ============================================================

# 键 -> (中文名, 排查建议)；顺序即展示优先级
CAUSE_INFO = {
    "slow_ui": ("UI 线程慢",
                "主线程承担了过多工作（业务逻辑/布局/measure）。将耗时操作移出主线程，简化布局层级。"),
    "slow_bitmap": ("Bitmap 上传慢",
                    "大尺寸纹理上传阻塞渲染。按显示尺寸采样压缩 Bitmap、复用图片、避免主线程解码。"),
    "slow_draw": ("绘制命令慢",
                  "GPU 绘制指令耗时（过度绘制/复杂着色）。减少过度绘制、合并图层、简化自定义绘制。"),
    "missed_vsync": ("错过 Vsync",
                     "帧提交错过垂直同步信号，多由上游耗时引起。结合 UI/绘制成因定位上游瓶颈。"),
    "frame_deadline_missed": ("错过帧截止时间",
                              "帧未在 deadline 前完成。检查主线程与 RenderThread 耗时，降低单帧工作量。"),
    "high_input_latency": ("输入延迟高",
                           "输入事件到渲染响应偏慢。检查主线程是否被阻塞、事件处理是否过重。"),
}


def cause_delta(prev: Optional[FrameStats], curr: FrameStats) -> Dict[str, int]:
    """各成因计数的区间增量；进程重启计数回退按重置处理"""
    reset = prev is None or curr.total_frames < prev.total_frames
    out: Dict[str, int] = {}
    for key in CAUSE_INFO:
        c = curr.counters.get(key, 0)
        p = 0 if reset else prev.counters.get(key, 0)
        out[key] = max(0, c - p)
    return out


def diagnose_causes(causes: Dict[str, int], janky: int) -> str:
    """根据成因增量给出中文根因解释（按数量降序，取主要成因）"""
    ranked = sorted(((k, v) for k, v in causes.items() if v > 0),
                    key=lambda kv: kv[1], reverse=True)
    if not ranked:
        if janky > 0:
            return ("gfxinfo 未细分出具体成因，瓶颈可能在 GPU/合成层。"
                    "建议用 systrace / Perfetto 抓取渲染管线进一步定位。")
        return ""
    parts = []
    for key, count in ranked[:3]:
        label, advice = CAUSE_INFO[key]
        parts.append(f"{label}×{count}：{advice}")
    return "；".join(parts)


def cause_summary(causes: Dict[str, int]) -> str:
    """成因累计的简短汇总（用于卡片/标签）"""
    ranked = sorted(((k, v) for k, v in causes.items() if v > 0),
                    key=lambda kv: kv[1], reverse=True)
    if not ranked:
        return "无细分成因"
    return " · ".join(f"{CAUSE_INFO[k][0]} {v}" for k, v in ranked)


# ============================================================
# 采样引擎
# ============================================================

class FrameMonitor:
    """gfxinfo 定时采样引擎（线程 + 环形缓冲，UI 轮询读取）"""

    def __init__(self, adb_device=None, package: str = "",
                 interval: float = 1.0, buffer_size: int = 3600,
                 jank_threshold: float = 10.0, min_fps: float = 30.0):
        self._device = adb_device
        self._package = package
        self._interval = max(0.2, float(interval))
        self._buffer_size = max(100, int(buffer_size))
        self.jank_threshold = float(jank_threshold)
        self.min_fps = float(min_fps)
        self._samples: deque = deque(maxlen=self._buffer_size)
        self._lock = threading.Lock()
        self._seq = 0
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._prev: Optional[FrameStats] = None
        self._last: Optional[FrameStats] = None
        self._total_frames = 0
        self._total_janky = 0
        self._drop_count = 0
        self._total_causes: Dict[str, int] = {k: 0 for k in CAUSE_INFO}
        self._fail_count = 0
        self.error = ""

    def set_device(self, device):
        self._device = device

    def set_package(self, package: str):
        self._package = package or ""

    @property
    def running(self) -> bool:
        return self._running

    @property
    def package(self) -> str:
        return self._package

    def start(self) -> bool:
        if self._running:
            return True
        if self._device is None:
            self.error = "未连接 ADB 设备"
            return False
        self.error = ""
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="FrameMonitor")
        self._thread.start()
        return True

    def _resolve_package(self) -> str:
        if self._package:
            return self._package
        try:
            pkg, _ = self._device.get_foreground_app()
            return pkg or ""
        except Exception:
            return ""

    def _loop(self):
        while self._running:
            t0 = time.time()
            pkg = self._resolve_package()
            if not pkg:
                self.error = "无法确定目标应用包名"
                self._fail_count += 1
            else:
                ok, out = self._device.shell(f"dumpsys gfxinfo {pkg}", timeout=10.0)
                stats = parse_gfxinfo(out, pkg) if ok else None
                if stats is None:
                    self._fail_count += 1
                    self.error = f"未获取到 {pkg} 的渲染统计（应用可能未运行）"
                else:
                    self._fail_count = 0
                    self.error = ""
                    self._ingest(stats)
            # 按固定节拍睡眠（扣除采样耗时）
            elapsed = time.time() - t0
            time.sleep(max(0.05, self._interval - elapsed))
        self._running = False

    def _push_sample(self, sample: FrameSample):
        """将一条采样写入环形缓冲并累计统计（加锁，供各测量路径复用）"""
        with self._lock:
            sample.seq = self._seq
            self._seq += 1
            self._samples.append(sample)
            self._total_frames += sample.frames
            self._total_janky += sample.janky
            for k, v in sample.causes.items():
                self._total_causes[k] = self._total_causes.get(k, 0) + v
            if sample.dropped:
                self._drop_count += 1

    def _ingest(self, stats: FrameStats):
        with self._lock:
            if self._prev is None:
                # 首个快照仅作基线：历史累计帧不计入区间，避免 FPS 虚高
                sample = FrameSample(
                    seq=self._seq, wall_time=stats.wall_time,
                    interval=self._interval, package=stats.package,
                    frames=0, janky=0, janky_percent=0.0, fps=0.0,
                    p95=stats.percentiles.get(95, 0),
                    dropped=False, severity="ok", note="基线采样")
                self._seq += 1
                self._samples.append(sample)
                self._prev = stats
                self._last = stats
                return
            interval = stats.wall_time - self._prev.wall_time
            if interval <= 0:
                interval = self._interval
            sample = make_sample(self._prev, stats, interval, self._seq,
                                 self.jank_threshold, self.min_fps)
            self._prev = stats
            self._last = stats
        self._push_sample(sample)

    def stop(self):
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def reset_device_stats(self) -> bool:
        """清零设备端 gfxinfo 计数（dumpsys gfxinfo <pkg> reset）"""
        pkg = self._resolve_package()
        if self._device is None or not pkg:
            return False
        try:
            ok, _ = self._device.shell(f"dumpsys gfxinfo {pkg} reset", timeout=10.0)
            if ok:
                with self._lock:
                    self._prev = None
            return ok
        except Exception as e:
            logger.debug(f"重置 gfxinfo 失败: {e}")
            return False

    def clear_buffer(self):
        with self._lock:
            self._samples.clear()
            self._prev = None
            self._last = None
            self._total_frames = 0
            self._total_janky = 0
            self._drop_count = 0
            self._total_causes = {k: 0 for k in CAUSE_INFO}

    def load_samples(self, samples: List[FrameSample]):
        with self._lock:
            self._samples.clear()
            self._total_frames = 0
            self._total_janky = 0
            self._drop_count = 0
            self._total_causes = {k: 0 for k in CAUSE_INFO}
            for s in samples:
                s.seq = self._seq
                self._seq += 1
                self._samples.append(s)
                self._total_frames += s.frames
                self._total_janky += s.janky
                for k, v in s.causes.items():
                    self._total_causes[k] = self._total_causes.get(k, 0) + v
                if s.dropped:
                    self._drop_count += 1

    def samples_after(self, seq: int) -> Tuple[List[FrameSample], int]:
        with self._lock:
            new = [s for s in self._samples if s.seq > seq]
            return new, self._seq - 1

    def snapshot(self) -> List[FrameSample]:
        with self._lock:
            return list(self._samples)

    def stats(self) -> dict:
        with self._lock:
            n = len(self._samples)
            fps_vals = [s.fps for s in self._samples if s.frames > 0]
            avg_fps = sum(fps_vals) / len(fps_vals) if fps_vals else 0.0
            last_fps = self._samples[-1].fps if n else 0.0
            rate = (self._total_janky / self._total_frames * 100.0) if self._total_frames else 0.0
            return {
                "running": self._running,
                "package": self._last.package if self._last else self._package,
                "samples": n,
                "total_frames": self._total_frames,
                "total_janky": self._total_janky,
                "janky_percent": rate,
                "avg_fps": avg_fps,
                "last_fps": last_fps,
                "drop_count": self._drop_count,
                "p95": self._last.percentiles.get(95, 0) if self._last else 0,
                "causes": dict(self._total_causes),
                "fail_count": self._fail_count,
            }

    @staticmethod
    def export(samples: List[FrameSample], path: str) -> int:
        """导出采样为 CSV，返回行数"""
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            f.write("时间,包名,区间秒,新增帧,掉帧,掉帧率%,FPS,P95ms,是否掉帧,级别,说明,掉帧原因\n")
            for s in samples:
                ts = time.strftime("%H:%M:%S", time.localtime(s.wall_time))
                diag = (s.diagnosis or "").replace('"', "'")
                f.write(f"{ts},{s.package},{s.interval:.2f},{s.frames},{s.janky},"
                        f"{s.janky_percent:.2f},{s.fps:.2f},{s.p95},"
                        f"{'是' if s.dropped else '否'},{s.severity},{s.note},\"{diag}\"\n")
        return len(samples)