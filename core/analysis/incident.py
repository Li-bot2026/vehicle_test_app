"""
问题时间线对齐 + 解决方案 + 一键修复
=====================================
把「掉帧监控」的掉帧区间与「Logcat」的错误/崩溃按时间戳对齐成统一的问题事件
（Incident），给出根因解释、可执行的解决方案（Remedy），并支持一键修复。

设计要点：
- 时间对齐：掉帧采样用 epoch 秒；logcat 时间戳为 "MM-DD HH:MM:SS.mmm" 字符串，
  统一换算为 epoch 后在 ±window 秒窗口内互相关联。
- 一个掉帧区间若窗口内存在 logcat 问题 → 合并为 combined 事件（渲染异常 + 日志佐证）；
  未被掉帧吸收的 logcat 问题单独成事件。
- 解决方案为可执行 ADB 动作（重启应用 / 清理后台 / 释放缓存 / 关闭动画 / 抓取报告等），
  按根因映射，标注风险等级；一键修复 = 顺序执行该事件的推荐动作链（排除高风险）。
- 对齐与映射均为纯函数，便于单元测试；执行通过注入的 ADBDevice 完成。
"""

import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional

from loguru import logger

from core.device.frame_monitor import FrameSample
from core.device.logcat import LogEntry, LogIssue, detect_issues


# ============================================================
# 时间戳换算
# ============================================================

_DATE_RE = re.compile(r"^(\d{1,2})-(\d{1,2})$")
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2}):(\d{2})(?:\.(\d{1,3}))?$")


def log_ts_to_epoch(ts: str, now: Optional[float] = None) -> Optional[float]:
    """把 logcat 时间戳（"MM-DD HH:MM:SS.mmm" 或仅时间）换算为 epoch 秒"""
    if not ts:
        return None
    now = now if now is not None else time.time()
    parts = ts.strip().split()
    if len(parts) == 2:
        date_s, time_s = parts
    elif len(parts) == 1:
        date_s, time_s = "", parts[0]
    else:
        return None
    tm = _TIME_RE.match(time_s)
    if not tm:
        return None
    hh, mi, ss = int(tm.group(1)), int(tm.group(2)), int(tm.group(3))
    ms = int((tm.group(4) or "0").ljust(3, "0"))
    dm = _DATE_RE.match(date_s) if date_s else None
    lt = time.localtime(now)
    year = lt.tm_year
    month = int(dm.group(1)) if dm else lt.tm_mon
    day = int(dm.group(2)) if dm else lt.tm_mday
    try:
        epoch = datetime(year, month, day, hh, mi, ss, ms * 1000).timestamp()
        if epoch > now + 86400:  # 跨年回绕
            epoch = datetime(year - 1, month, day, hh, mi, ss, ms * 1000).timestamp()
    except ValueError:
        return None
    return epoch


# ============================================================
# 解决方案（可执行 ADB 动作）
# ============================================================

@dataclass
class Remedy:
    key: str = ""
    label: str = ""
    description: str = ""
    commands: List[str] = field(default_factory=list)  # 含 {pkg} 占位符
    risk: str = "low"            # low / medium / high
    needs_package: bool = False
    timeout: float = 30.0


REMEDIES: Dict[str, Remedy] = {
    "restart_app": Remedy(
        key="restart_app", label="重启应用",
        description="强制停止并重新拉起目标应用，清除卡死的主线程/渲染状态。会丢失应用当前界面状态。",
        commands=["am force-stop {pkg}",
                  "monkey -p {pkg} -c android.intent.category.LAUNCHER 1"],
        risk="medium", needs_package=True),
    "kill_background": Remedy(
        key="kill_background", label="清理后台进程",
        description="结束所有后台缓存进程，释放 CPU/内存，降低渲染负载。不影响前台应用。",
        commands=["am kill-all"], risk="low"),
    "trim_caches": Remedy(
        key="trim_caches", label="释放系统缓存",
        description="请求系统回收各应用缓存空间，缓解内存/Bitmap 压力。",
        commands=["pm trim-caches 999999999999"], risk="low"),
    "disable_animations": Remedy(
        key="disable_animations", label="关闭系统动画",
        description="将窗口/过渡/动画时长缩放设为 0，减少合成与 vsync 压力（可再恢复）。",
        commands=["settings put global window_animation_scale 0",
                  "settings put global transition_animation_scale 0",
                  "settings put global animator_duration_scale 0"],
        risk="low"),
    "restore_animations": Remedy(
        key="restore_animations", label="恢复系统动画",
        description="将三项动画缩放恢复为 1，撤销「关闭系统动画」。",
        commands=["settings put global window_animation_scale 1",
                  "settings put global transition_animation_scale 1",
                  "settings put global animator_duration_scale 1"],
        risk="low"),
    "capture_bugreport": Remedy(
        key="capture_bugreport", label="抓取诊断报告",
        description="生成 bugreport 供深入定位（耗时较长，仅诊断不修改系统）。",
        commands=["bugreportz"], risk="low", timeout=180.0),
    "clear_logcat": Remedy(
        key="clear_logcat", label="清空日志缓冲",
        description="清空设备 logcat 缓冲，便于复现时观察新日志。",
        commands=["logcat -c"], risk="low"),
}


# ============================================================
# 问题事件
# ============================================================

@dataclass
class Incident:
    id: int = 0
    wall_time: float = 0.0
    kind: str = "frame_drop"     # frame_drop / log / combined
    severity: str = "warning"    # ok / warning / critical
    title: str = ""
    package: str = ""
    frame: Optional[FrameSample] = None
    issues: List[LogIssue] = field(default_factory=list)
    evidence: List[LogEntry] = field(default_factory=list)
    causes: Dict[str, int] = field(default_factory=dict)
    diagnosis: str = ""
    remedies: List[Remedy] = field(default_factory=list)

    @property
    def kind_label(self) -> str:
        return {"frame_drop": "掉帧", "log": "日志异常",
                "combined": "掉帧+日志"}.get(self.kind, self.kind)

    @property
    def time_label(self) -> str:
        return time.strftime("%H:%M:%S", time.localtime(self.wall_time))


def _entry_epoch(e: LogEntry, now: float) -> Optional[float]:
    return log_ts_to_epoch(e.timestamp, now)


def align_incidents(frames: List[FrameSample], entries: List[LogEntry],
                    window: float = 2.0, issues: Optional[List[LogIssue]] = None,
                    now: Optional[float] = None) -> List[Incident]:
    """
    对齐掉帧区间与 logcat 问题，返回按时间升序的问题事件列表。
    window：关联窗口（秒）。掉帧窗口内的 logcat 问题并入同一事件。
    """
    now = now if now is not None else time.time()
    if issues is None:
        issues = detect_issues(entries)
    issue_epochs = [(i, log_ts_to_epoch(i.timestamp, now)) for i in issues]
    # 仅对错误/警告级日志做时间换算，控制开销
    err_entries = [(e, _entry_epoch(e, now)) for e in entries
                   if e.level in ("E", "F", "W")]
    err_entries = [(e, t) for e, t in err_entries if t is not None]

    incidents: List[Incident] = []
    consumed = set()
    dropped = sorted((s for s in frames if s.dropped), key=lambda s: s.wall_time)
    for s in dropped:
        near_issues = [i for i, t in issue_epochs
                       if t is not None and abs(t - s.wall_time) <= window
                       and id(i) not in consumed]
        for i in near_issues:
            consumed.add(id(i))
        evidence = [e for e, t in err_entries
                    if abs(t - s.wall_time) <= window][:12]
        kind = "combined" if near_issues else "frame_drop"
        sev = s.severity
        if any(i.severity == "critical" for i in near_issues):
            sev = "critical"
        title = f"掉帧 {s.janky_percent:.1f}% / FPS {s.fps:.1f}"
        if near_issues:
            title += " · " + "、".join(i.kind_label for i in near_issues[:2])
        inc = Incident(
            wall_time=s.wall_time, kind=kind, severity=sev, title=title,
            package=s.package or (near_issues[0].package if near_issues else ""),
            frame=s, issues=near_issues, evidence=evidence,
            causes=dict(s.causes), diagnosis=s.diagnosis)
        incidents.append(inc)

    for i, t in issue_epochs:
        if id(i) in consumed or t is None:
            continue
        inc = Incident(
            wall_time=t, kind="log", severity=i.severity,
            title=f"{i.kind_label}：{i.summary or i.title}",
            package=i.package, issues=[i], evidence=[],
            diagnosis=i.suggestion)
        incidents.append(inc)

    incidents.sort(key=lambda x: x.wall_time)
    for n, inc in enumerate(incidents):
        inc.id = n
        inc.remedies = recommend_remedies(inc)
    return incidents


def recommend_remedies(inc: Incident) -> List[Remedy]:
    """按根因映射解决方案（去重、保持优先级顺序）"""
    keys: List[str] = []
    c = inc.causes
    kinds = {i.kind for i in inc.issues}
    if inc.frame is not None:
        if c.get("slow_ui") or c.get("high_input_latency"):
            keys += ["restart_app", "disable_animations", "kill_background"]
        elif c.get("slow_bitmap") or c.get("slow_draw"):
            keys += ["trim_caches", "restart_app", "disable_animations"]
        else:
            keys += ["disable_animations", "kill_background", "restart_app"]
    if kinds & {"crash", "anr", "native"}:
        keys += ["restart_app", "kill_background", "capture_bugreport"]
    if kinds & {"oom", "low_memory"}:
        keys += ["kill_background", "trim_caches", "restart_app"]
    if kinds & {"process_died", "force_finish"}:
        keys += ["restart_app", "capture_bugreport"]
    if not keys:
        keys = ["kill_background", "disable_animations"]
    seen = set()
    out: List[Remedy] = []
    for k in keys:
        if k not in seen and k in REMEDIES:
            seen.add(k)
            out.append(REMEDIES[k])
    return out


def one_click_plan(inc: Incident) -> List[Remedy]:
    """一键修复动作链：推荐方案中排除高风险项"""
    return [r for r in (inc.remedies or recommend_remedies(inc))
            if r.risk != "high"]


def execute_remedy(device, remedy: Remedy, package: str = "") -> List[dict]:
    """执行单个解决方案，返回每条命令的结果 [{cmd, ok, out}]"""
    results: List[dict] = []
    if device is None:
        return [{"cmd": c, "ok": False, "out": "未连接 ADB 设备"}
                for c in remedy.commands]
    for tpl in remedy.commands:
        if "{pkg}" in tpl:
            if not package:
                results.append({"cmd": tpl, "ok": False,
                                "out": "缺少目标包名，已跳过"})
                continue
            cmd = tpl.format(pkg=package)
        else:
            cmd = tpl
        try:
            ok, out = device.shell(cmd, timeout=remedy.timeout)
        except Exception as e:  # pragma: no cover
            ok, out = False, str(e)
        results.append({"cmd": cmd, "ok": ok, "out": (out or "").strip()[:500]})
    return results


def execute_plan(device, plan: List[Remedy], package: str = "") -> List[dict]:
    """顺序执行一键修复动作链，汇总结果"""
    out: List[dict] = []
    for r in plan:
        for res in execute_remedy(device, r, package):
            res["remedy"] = r.label
            out.append(res)
    return out