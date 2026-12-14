"""
Monkey 测试日志与报告
====================
Monkey 跑完原本只剩面板上一屏实时日志和几个数字，切走或关掉就什么都没了，
也没法进既有的报告/缺陷闭环。这里补齐两块纯逻辑（不依赖 Qt）：

- `log_header` / `log_footer`：一次运行的完整日志文件（配置头 + 事件流水 +
  Crash/ANR 明细 + 统计尾巴），事件流水由面板在工作线程里边跑边写
- `build_monkey_suite`：把一次 Monkey 运行翻译成标准 TestSuite，
  直接复用 TestDatabase.save_execution 与 ReportGenerator 的 HTML/PDF/Excel/XML 导出
"""

import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .monkey import MonkeyConfig, MonkeyStats

STOP_REASON_TEXT = {
    "completed": "跑满设定时长",
    "events": "达到事件数上限",
    "crash": "检测到 Crash 提前停止",
    "anr": "检测到 ANR 提前停止",
    "manual": "手动停止",
    "": "未知",
}

SEP = "=" * 64


def default_log_path(device_id: str = "", base_dir: str = "",
                     when: Optional[float] = None) -> str:
    """日志默认落在 ~/.vehicle_test_app/logs/monkey/ 下，按时间命名"""
    root = Path(base_dir) if base_dir else (Path.home() / ".vehicle_test_app" / "logs")
    out_dir = root / "monkey"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(when if when else time.time()).strftime("%Y%m%d_%H%M%S")
    safe = "".join(c for c in (device_id or "local") if c.isalnum()) or "local"
    return str(out_dir / f"monkey_{stamp}_{safe}.log")


def _fmt_time(ts: Optional[float]) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def weight_text(config: MonkeyConfig) -> str:
    """把归一化后的概率还原成百分比，方便人核对"""
    pairs = [("点击", config.tap_prob), ("滑动", config.swipe_prob),
             ("长按", config.long_press_prob), ("输入", config.input_prob),
             ("系统键", config.key_prob), ("应用切换", config.app_switch_prob)]
    return " / ".join(f"{name} {prob * 100:.0f}%" for name, prob in pairs)


def log_header(config: MonkeyConfig, device_id: str = "",
               started_at: Optional[float] = None) -> List[str]:
    started_at = started_at or time.time()
    events = f"{config.max_events} 个" if config.max_events > 0 else "不限"
    seed = str(config.seed) if config.seed else "随机"
    return [
        SEP,
        "Monkey 随机压力测试日志",
        SEP,
        f"设备          : {device_id or '未连接（本地模拟）'}",
        f"目标应用      : {config.package or '不限制（当前前台应用）'}",
        f"开始时间      : {_fmt_time(started_at)}",
        "",
        "--- 运行配置 ---",
        f"测试时长      : {config.duration:g} 秒",
        f"总事件数上限  : {events}",
        f"事件间隔      : {config.throttle_ms} ms",
        f"随机种子      : {seed}",
        f"屏幕尺寸      : {config.screen_width}x{config.screen_height}",
        f"Crash 立即停止: {'是' if config.stop_on_crash else '否'}",
        f"ANR 立即停止  : {'是' if config.stop_on_anr else '否'}",
        f"事件权重      : {weight_text(config)}",
        "",
        "--- 事件流水 ---",
    ]


def log_footer(stats: MonkeyStats, finished_at: Optional[float] = None) -> List[str]:
    finished_at = finished_at or time.time()
    reason = STOP_REASON_TEXT.get(stats.stop_reason, stats.stop_reason or "未知")
    out = [
        "",
        "--- Crash / ANR 明细 ---",
    ]
    if not stats.crash_details and not stats.anr_details:
        out.append("无")
    else:
        out.extend(f"[CRASH] {line}" for line in stats.crash_details)
        out.extend(f"[ANR] {line}" for line in stats.anr_details)
    out += [
        "",
        "--- 事件分布 ---",
    ]
    if stats.event_counts:
        for name, cnt in sorted(stats.event_counts.items(),
                                key=lambda kv: kv[1], reverse=True):
            share = cnt / stats.total_actions * 100 if stats.total_actions else 0.0
            out.append(f"{name:　<6}: {cnt} 次 ({share:.1f}%)")
    else:
        out.append("无事件")
    out += [
        "",
        "--- 统计 ---",
        SEP,
        f"总事件数      : {stats.total_actions}",
        f"成功 / 失败   : {stats.successful_actions} / {stats.failed_actions}",
        f"成功率        : {stats.success_rate:.1f}%",
        f"Crash / ANR   : {stats.crashes} / {stats.anrs}",
        f"实际时长      : {stats.duration:.1f}s",
        f"事件/秒       : {stats.actions_per_second:.2f}",
        f"结束时间      : {_fmt_time(finished_at)}",
        f"结束原因      : {reason}",
        SEP,
    ]
    return out


def write_log(path: str, lines: List[str]) -> str:
    """把日志行写入文件（供停止/未产生流水时补写头尾）"""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(out)


def stats_from_dict(data: Dict[str, Any]) -> MonkeyStats:
    """工作线程回传的是精简字典，还原成 MonkeyStats 以便复用日志/套件构造"""
    return MonkeyStats(
        total_actions=int(data.get("total") or 0),
        successful_actions=int(data.get("success") or 0),
        failed_actions=int(data.get("failed") or 0),
        crashes=int(data.get("crashes") or 0),
        anrs=int(data.get("anrs") or 0),
        duration=float(data.get("duration") or 0.0),
        event_counts=dict(data.get("event_counts") or {}),
        crash_details=list(data.get("crash_details") or []),
        anr_details=list(data.get("anr_details") or []),
        stop_reason=str(data.get("stop_reason") or ""),
    )


def _case(name: str, description: str, *, expected: str, actual: str,
          passed: bool, error: str = "", duration: float = 0.0,
          attachments: Optional[List[str]] = None):
    """造一条「检查项」用例：Monkey 的一次运行拆成几个可判定的点"""
    from core.testcase.model import TestCase, TestStatus, StepType, TestStep

    case = TestCase(
        name=name, description=description, category="稳定性",
        group="Monkey 测试", tags=["monkey", "稳定性"],
        status=TestStatus.PASSED if passed else TestStatus.FAILED,
        duration=duration, error_message=error,
        attachments=list(attachments or []),
    )
    case.steps = [TestStep(
        step_type=StepType.LOG_MESSAGE,
        # HTML 模板只在失败时显示「实际」，把实测值写进描述里，通过时也能看到数字
        description=f"{name}：{actual}",
        expected=expected, actual=actual,
        status=TestStatus.PASSED if passed else TestStatus.FAILED,
        error_message=error, duration=duration,
    )]
    return case


def build_monkey_suite(stats: MonkeyStats, config: MonkeyConfig, *,
                       log_path: str = "", device_id: str = "",
                       started_at: float = 0.0,
                       min_success_rate: float = 90.0) -> Any:
    """
    一次 Monkey 运行 → 一个 TestSuite。

    检查项：
    1. 事件执行成功率（低于 min_success_rate 判失败）
    2. 全程无 Crash
    3. 全程无 ANR

    返回 core.testcase.model.TestSuite，可直接交给 save_execution / ReportGenerator。
    """
    from core.testcase.model import TestSuite

    pkg = config.package or "全部应用"
    title_pkg = pkg if len(pkg) <= 40 else pkg[:40] + "…"
    started = _fmt_time(started_at) if started_at else "-"
    suite = TestSuite(
        name=f"Monkey 稳定性测试 · {title_pkg}",
        description=(
            f"设备 {device_id or '本地模拟'}｜开始 {started}｜时长 {stats.duration:.1f}s\n"
            f"事件 {stats.total_actions} 次（成功率 {stats.success_rate:.1f}%）"
            f"｜Crash {stats.crashes}｜ANR {stats.anrs}\n"
            f"结束原因：{STOP_REASON_TEXT.get(stats.stop_reason, stats.stop_reason or '未知')}\n"
            f"事件权重：{weight_text(config)}｜事件间隔 {config.throttle_ms}ms"
            f"｜种子 {config.seed or '随机'}"
        ),
        author="Monkey 测试",
        version="1.0",
    )
    atts = [log_path] if log_path and Path(log_path).exists() else []

    rate_ok = stats.total_actions > 0 and stats.success_rate >= min_success_rate
    rate_err = ""
    if stats.total_actions == 0:
        rate_err = "未产生任何事件，测试可能启动即失败"
    elif not rate_ok:
        rate_err = (f"事件成功率 {stats.success_rate:.1f}% 低于门限 "
                    f"{min_success_rate:.0f}%（失败 {stats.failed_actions} 次）")
    suite.add_case(_case(
        "Monkey 事件执行成功率",
        f"随机事件下发到 {device_id or '本地模拟'} 的成功率门限 {min_success_rate:.0f}%",
        expected=f"≥ {min_success_rate:.0f}%",
        actual=f"{stats.success_rate:.1f}%（{stats.successful_actions}/{stats.total_actions}）",
        passed=rate_ok, error=rate_err, duration=stats.duration, attachments=atts,
    ))

    crash_err = ""
    if stats.crashes:
        crash_err = f"检测到 {stats.crashes} 次 Crash：\n" + "\n".join(
            stats.crash_details[:10] or ["（无明细，见日志文件）"])
    suite.add_case(_case(
        "全程无 Crash",
        "Monkey 期间轮询 logcat 错误流，命中 FATAL EXCEPTION / Fatal signal 即判失败",
        expected="0 次", actual=f"{stats.crashes} 次",
        passed=stats.crashes == 0, error=crash_err,
        duration=stats.duration, attachments=atts,
    ))

    anr_err = ""
    if stats.anrs:
        anr_err = f"检测到 {stats.anrs} 次 ANR：\n" + "\n".join(
            stats.anr_details[:10] or ["（无明细，见日志文件）"])
    suite.add_case(_case(
        "全程无 ANR",
        "Monkey 期间轮询 logcat 错误流，命中 ANR in / Application Not Responding 即判失败",
        expected="0 次", actual=f"{stats.anrs} 次",
        passed=stats.anrs == 0, error=anr_err,
        duration=stats.duration, attachments=atts,
    ))

    suite.calculate_stats()
    # calculate_stats 把每个检查项的耗时相加，而三项共用同一段 Monkey 时长，
    # 报告里的总耗时应当是这次运行真实跑了多久
    suite.total_duration = stats.duration
    return suite
