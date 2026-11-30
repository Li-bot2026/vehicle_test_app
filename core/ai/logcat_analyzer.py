"""
Logcat 错误分析器
==================
对 detect_issues 检测到的问题做进一步分析：
- LLM 模式：把问题摘要 + 日志片段交给模型，给出根因与修复建议（结构化 JSON）。
- 规则模式：直接使用内置离线解释（无需 API Key）。

与 core.ai.analyzer 一致的「LLM 优先 + 离线回退」策略。
"""

import json
from typing import List, Optional

from loguru import logger

from .client import AIClient, AIError
from core.device.logcat import LogEntry, LogIssue

LOGCAT_SYSTEM = """你是 Android 系统日志（logcat）分析专家，服务于车载信息娱乐系统测试。
用户会给出从 logcat 中检测到的问题列表（崩溃/ANR/Native 崩溃/内存溢出等）及相关日志片段。
请逐个分析问题根因并给出可操作的排查/修复建议。

严格要求：
1. 只输出一个 JSON 对象，不要输出 markdown 或多余文字。
2. JSON 结构：
{
  "overall": "整体结论（中文，简短，指出最严重的问题与可能关联）",
  "items": [
    {"index": 0, "cause": "根因分析（中文）", "suggestion": "排查/修复建议（中文，可执行）", "severity": "critical|warning"}
  ]
}
3. items 的 index 必须与输入问题编号一致，每个问题都要有对应条目。
4. 分析要基于日志证据，不要臆测；堆栈中优先关注应用自身包名的帧。"""


def _build_user_prompt(issues: List[LogIssue], entries: List[LogEntry]) -> str:
    problem_lines = []
    for i, issue in enumerate(issues):
        block = "\n".join(issue.lines[:40])
        problem_lines.append(
            f"[问题 {i}] 类型={issue.kind_label} 严重度={issue.severity_label} "
            f"时间={issue.timestamp} 包名={issue.package or '未知'}\n"
            f"标题：{issue.title}\n摘要：{issue.summary}\n日志：\n{block}"
        )
    # 附带最近若干行上下文，帮助理解问题前后发生的事
    tail = "\n".join(e.raw for e in entries[-30:])
    return (
        "请分析以下 logcat 问题。\n\n"
        + "\n\n".join(problem_lines)
        + "\n\n最近日志上下文（节选）：\n" + tail
    )


def analyze_logcat(client: Optional[AIClient], issues: List[LogIssue],
                   entries: List[LogEntry], offline_fallback: bool = True) -> dict:
    """
    分析问题，返回 {source, overall, items:[{index,title,cause,suggestion,severity}]}。
    未配置模型或调用失败时回退内置规则解释。
    """
    if not issues:
        return {"source": "rule", "overall": "未检测到崩溃 / ANR / 内存溢出等严重问题。",
                "items": []}

    if client is not None and client.configured:
        try:
            return _analyze_with_llm(client, issues, entries)
        except Exception as e:
            logger.warning(f"AI logcat 分析失败，回退内置规则: {e}")
            if not offline_fallback:
                raise

    return _analyze_with_rules(issues)


def _analyze_with_llm(client: AIClient, issues: List[LogIssue],
                      entries: List[LogEntry]) -> dict:
    user = _build_user_prompt(issues[:20], entries)
    timeout = min(float(getattr(client.config, "timeout", 60.0) or 60.0), 45.0)
    data = client.chat_json(LOGCAT_SYSTEM, user, temperature=0.1, timeout=timeout)

    raw_items = data.get("items") or []
    by_index = {}
    if isinstance(raw_items, list):
        for it in raw_items:
            if isinstance(it, dict):
                try:
                    by_index[int(it.get("index"))] = it
                except (TypeError, ValueError):
                    continue

    items = []
    for i, issue in enumerate(issues):
        it = by_index.get(i, {})
        cause = str(it.get("cause") or "").strip() or issue.suggestion
        suggestion = str(it.get("suggestion") or "").strip() or issue.suggestion
        severity = str(it.get("severity") or issue.severity).strip()
        if severity not in ("critical", "warning"):
            severity = issue.severity
        items.append({
            "index": i, "title": issue.title, "cause": cause,
            "suggestion": suggestion, "severity": severity,
        })

    overall = str(data.get("overall") or "").strip() or _rule_overall(issues)
    return {"source": "llm", "overall": overall, "items": items}


def _analyze_with_rules(issues: List[LogIssue]) -> dict:
    items = [{
        "index": i, "title": issue.title,
        "cause": issue.summary or issue.title,
        "suggestion": issue.suggestion, "severity": issue.severity,
    } for i, issue in enumerate(issues)]
    return {"source": "rule", "overall": _rule_overall(issues), "items": items}


def _rule_overall(issues: List[LogIssue]) -> str:
    counts = {}
    for issue in issues:
        counts[issue.kind_label] = counts.get(issue.kind_label, 0) + 1
    critical = sum(1 for i in issues if i.severity == "critical")
    parts = "、".join(f"{k} {v} 个" for k, v in counts.items())
    return f"共检测到 {len(issues)} 个问题（{parts}），其中严重 {critical} 个。建议优先处理崩溃与 ANR。"


def format_report(result: dict, issues: List[LogIssue]) -> str:
    """把分析结果格式化为可导出的文本报告"""
    src = "AI 模型" if result.get("source") == "llm" else "内置规则引擎"
    lines = [f"Logcat 错误分析报告（分析来源：{src}）", "=" * 40,
             result.get("overall", ""), ""]
    items = {it["index"]: it for it in result.get("items", [])}
    for i, issue in enumerate(issues):
        it = items.get(i, {})
        lines.append(f"[{i}] {issue.title}  ({issue.severity_label})")
        lines.append(f"    时间：{issue.timestamp}    包名：{issue.package or '未知'}")
        lines.append(f"    摘要：{issue.summary}")
        if it.get("cause"):
            lines.append(f"    根因：{it['cause']}")
        if it.get("suggestion"):
            lines.append(f"    建议：{it['suggestion']}")
        lines.append("")
    return "\n".join(lines)