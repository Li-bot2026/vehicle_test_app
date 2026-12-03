"""
测试工作闭环验证
================
补齐「检测 → 诊断 → 修复 → 复测确认 → 归档/提缺陷」的闭环：
- verify_remediation：对比修复前问题基线与修复后新采样/新日志，给出
  已缓解 / 部分缓解 / 未缓解 / 无法判定 的复测结论（纯函数）。
- ClosureRecord 持久化：把每次问题的修复动作、复测结论、缺陷链接归档到
  reports/incidents/closure.json，形成可审计闭环记录。
- render_closure_report：导出闭环汇总 Markdown。

用例级闭环（执行重试 + AI 修复重跑）已由执行引擎与主窗口承担，本模块聚焦
问题/修复级闭环。
"""

import json
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Dict, List, Optional

from loguru import logger

from core.analysis.incident import Incident, log_ts_to_epoch
from core.device.frame_monitor import FrameSample
from core.device.logcat import LogEntry, detect_issues

DEFAULT_CLOSURE_FILE = str(Path("reports") / "incidents" / "closure.json")


# ============================================================
# 复测验证（纯函数）
# ============================================================

def verify_remediation(inc: Incident, post_frames: List[FrameSample],
                       post_entries: List[LogEntry]) -> dict:
    """
    对比修复前基线与修复后数据，返回复测结论。
    post_frames/post_entries 应仅含修复时刻之后的新采样/新日志。
    """
    before_rate = inc.frame.janky_percent if inc.frame is not None else None
    before_fps = inc.frame.fps if inc.frame is not None else None
    before_crit = sum(1 for i in inc.issues if i.severity == "critical")

    active = [s for s in post_frames if s.frames > 0]
    tot_f = sum(s.frames for s in active)
    tot_j = sum(s.janky for s in active)
    after_rate = (tot_j / tot_f * 100.0) if tot_f else 0.0
    after_fps = (sum(s.fps for s in active) / len(active)) if active else 0.0
    post_issues = detect_issues(post_entries)
    new_crit = sum(1 for i in post_issues if i.severity == "critical")

    before = {"janky_percent": before_rate, "fps": before_fps, "critical": before_crit}
    after = {"janky_percent": round(after_rate, 2), "fps": round(after_fps, 1),
             "critical": new_crit, "new_issues": len(post_issues)}

    if not post_frames and not post_entries:
        return {"verdict": "无法判定", "before": before, "after": after,
                "note": "无修复后数据：请保持掉帧/Logcat 监控运行后重试闭环验证"}
    if new_crit > 0:
        verdict, note = "未缓解", f"修复后仍出现 {new_crit} 个严重日志问题"
    elif inc.frame is not None:
        if after_rate < (before_rate or 0) * 0.5 and after_fps >= (before_fps or 0) * 0.9:
            verdict, note = "已缓解", f"掉帧率 {before_rate:.1f}% → {after_rate:.1f}%，FPS 恢复"
        elif after_rate >= (before_rate or 0):
            verdict, note = "未缓解", f"掉帧率未下降（{before_rate:.1f}% → {after_rate:.1f}%）"
        else:
            verdict, note = "部分缓解", f"掉帧率 {before_rate:.1f}% → {after_rate:.1f}%，仍有残留"
    else:
        if not post_issues:
            verdict, note = "已缓解", "修复后未再出现同类日志问题"
        else:
            verdict, note = "部分缓解", f"修复后仍有 {len(post_issues)} 个日志问题（无严重级）"
    return {"verdict": verdict, "before": before, "after": after, "note": note}


# ============================================================
# 闭环记录持久化
# ============================================================

@dataclass
class ClosureRecord:
    key: str = ""                 # f"{wall_time:.3f}|{kind}"
    wall_time: float = 0.0
    kind: str = ""
    title: str = ""
    severity: str = "warning"
    package: str = ""
    status: str = "open"          # open / remediated / verified / closed
    remedies: List[str] = field(default_factory=list)
    fix_time: float = 0.0
    verification: Dict = field(default_factory=dict)
    defect_url: str = ""
    defect_key: str = ""
    updated: float = 0.0

    @staticmethod
    def make_key(wall_time: float, kind: str) -> str:
        return f"{wall_time:.3f}|{kind}"


def load_records(path: Optional[str] = None) -> List[dict]:
    p = Path(path or DEFAULT_CLOSURE_FILE)
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8")) or []
    except Exception as e:  # pragma: no cover
        logger.debug(f"读取闭环记录失败: {e}")
        return []


def save_record(rec: ClosureRecord, path: Optional[str] = None) -> None:
    p = Path(path or DEFAULT_CLOSURE_FILE)
    p.parent.mkdir(parents=True, exist_ok=True)
    records = load_records(str(p))
    data = asdict(rec)
    data["updated"] = time.time()
    for i, r in enumerate(records):
        if r.get("key") == rec.key:
            records[i] = data
            break
    else:
        records.append(data)
    p.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")


def get_record(key: str, path: Optional[str] = None) -> Optional[dict]:
    for r in load_records(path):
        if r.get("key") == key:
            return r
    return None


def render_closure_report(records: List) -> str:
    L = ["# 测试工作闭环验证汇总", ""]
    if not records:
        L.append("（暂无闭环记录）")
        return "\n".join(L)
    # 兼容 ClosureRecord 对象与已归档的 dict
    records = [asdict(r) if isinstance(r, ClosureRecord) else r for r in records]
    for r in sorted(records, key=lambda x: x.get("wall_time", 0)):
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r.get("wall_time", 0)))
        v = r.get("verification") or {}
        L.append(f"## {ts}  {r.get('title', '')}")
        L.append(f"- 状态：{r.get('status', '')}    严重度：{r.get('severity', '')}    包名：{r.get('package', '')}")
        if r.get("remedies"):
            L.append(f"- 修复动作：{'、'.join(r['remedies'])}")
        if v:
            L.append(f"- 复测结论：**{v.get('verdict', '')}**    {v.get('note', '')}")
            b, a = v.get("before") or {}, v.get("after") or {}
            L.append(f"- 修复前：掉帧率 {b.get('janky_percent')}% / FPS {b.get('fps')} / 严重 {b.get('critical')}")
            L.append(f"- 修复后：掉帧率 {a.get('janky_percent')}% / FPS {a.get('fps')} / 严重 {a.get('critical')}")
        if r.get("defect_url"):
            L.append(f"- 缺陷：{r.get('defect_key', '')} {r['defect_url']}")
        L.append("")
    return "\n".join(L)