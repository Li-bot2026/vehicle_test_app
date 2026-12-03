"""
缺陷证据链 + 一键提交缺陷管理平台
==================================
把问题事件（Incident）打包为可提交缺陷的证据链：
- 设备截屏（adb exec-out screencap）
- 结构化问题描述（概述/环境/现象指标/对齐证据/根因/建议修复/附件）
- 日志摘录与渲染指标

支持一键提交到多种缺陷平台（可配置）：
- github：创建 Issue，截图经 Contents API 上传到仓库证据目录并在正文引用
- jira：创建 Issue + 附件上传
- zentao（禅道）：创建 Bug + 附件上传（尽力）
- webhook：通用 HTTP JSON（含截图 base64），对接 Tapd/PingCode/自建平台

所有 HTTP 走可注入的传输函数，便于单元测试；不依赖第三方 HTTP 库。
"""

import base64
import json
import time
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from loguru import logger

from core.analysis.incident import Incident


# ============================================================
# 传输层（可注入 / 可 monkeypatch）
# ============================================================

def _post_json(url: str, headers: Dict[str, str], payload: dict,
               timeout: float = 30.0):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={**headers, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
        try:
            return r.status, json.loads(raw or "{}")
        except ValueError:
            return r.status, {"raw": raw}


def _put_json(url: str, headers: Dict[str, str], payload: dict,
              timeout: float = 30.0):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="PUT",
        headers={**headers, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
        try:
            return r.status, json.loads(raw or "{}")
        except ValueError:
            return r.status, {"raw": raw}


def _post_multipart(url: str, headers: Dict[str, str], file_path: str,
                    field_name: str = "file", timeout: float = 60.0):
    boundary = uuid.uuid4().hex
    content = Path(file_path).read_bytes()
    name = Path(file_path).name
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{name}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={**headers,
                 "Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
        try:
            return r.status, json.loads(raw or "{}")
        except ValueError:
            return r.status, {"raw": raw}


# ============================================================
# 证据链
# ============================================================

@dataclass
class EvidenceBundle:
    incident_id: int = 0
    dir_name: str = ""
    wall_time: float = 0.0
    title: str = ""
    severity: str = "warning"
    package: str = ""
    screenshot_path: str = ""
    report_path: str = ""
    logs_path: str = ""
    logs_text: str = ""
    description: str = ""
    env: Dict[str, str] = field(default_factory=dict)
    metrics: Dict[str, object] = field(default_factory=dict)


def _severity_int(sev: str) -> int:
    return {"critical": 1, "warning": 2}.get(sev, 3)


def render_description(inc: Incident, env: Dict[str, str],
                       metrics: Dict[str, object], has_shot: bool) -> str:
    """生成结构化缺陷描述（Markdown）"""
    L: List[str] = []
    L.append("## 问题概述")
    L.append(f"- 标题：{inc.title}")
    L.append(f"- 严重度：{'严重' if inc.severity == 'critical' else '警告'}")
    L.append(f"- 发生时间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(inc.wall_time))}")
    L.append(f"- 类型：{inc.kind_label}")
    L.append(f"- 涉及包名：{inc.package or '未知'}")
    L.append("")
    L.append("## 环境信息")
    for k, label in [("device", "设备"), ("model", "型号"), ("android", "Android 版本"),
                     ("build", "构建号"), ("app_version", "应用版本")]:
        if env.get(k):
            L.append(f"- {label}：{env[k]}")
    L.append("")
    L.append("## 现象与指标")
    if metrics:
        L.append(f"- FPS：{metrics.get('fps', '-')}    掉帧率：{metrics.get('janky_percent', '-')}%    "
                 f"P95：{metrics.get('p95', '-')}ms")
        causes = metrics.get("causes") or {}
        if causes:
            L.append(f"- 成因计数：{causes}")
    for i in inc.issues:
        L.append(f"- [{i.kind_label}] {i.timestamp} {i.summary}")
    L.append("")
    L.append("## 对齐证据（时间线）")
    if inc.frame is not None:
        s = inc.frame
        L.append(f"- [掉帧] {time.strftime('%H:%M:%S', time.localtime(s.wall_time))} "
                 f"FPS {s.fps:.1f} 帧 {s.frames} 掉帧 {s.janky} ({s.janky_percent:.1f}%) {s.note}")
    for i in inc.issues:
        L.append(f"- [{i.kind_label}] {i.timestamp} {i.tag}")
        for ln in i.lines[:6]:
            L.append(f"    - {ln}")
    for e in inc.evidence:
        first = e.message.splitlines()[0] if e.message else ""
        L.append(f"- [日志] {e.timestamp} {e.level}/{e.tag} {first}")
    L.append("")
    L.append("## 根因分析")
    L.append(inc.diagnosis or "（无细分根因，见对齐证据）")
    L.append("")
    L.append("## 建议修复")
    for r in inc.remedies:
        L.append(f"- {r.label}［{r.risk}］：{r.description}")
    L.append("")
    L.append("## 附件")
    L.append("- screenshot.png（问题发生时设备截屏）" if has_shot else "- （截屏获取失败）")
    L.append("- logs.txt（对齐日志摘录）")
    return "\n".join(L)


def capture_evidence(device, inc: Incident, out_dir: str) -> EvidenceBundle:
    """采集证据链：截屏 + 环境 + 日志 + 指标 + 描述，落盘到 out_dir/<dir_name>/"""
    dir_name = f"incident_{inc.id}_{int(inc.wall_time)}"
    d = Path(out_dir) / dir_name
    d.mkdir(parents=True, exist_ok=True)
    b = EvidenceBundle(incident_id=inc.id, dir_name=dir_name,
                       wall_time=inc.wall_time, title=inc.title,
                       severity=inc.severity, package=inc.package)
    # 截屏
    try:
        shot = device.screencap_bytes() if device is not None else None
    except Exception as e:  # pragma: no cover
        logger.debug(f"截屏失败: {e}")
        shot = None
    if shot:
        p = d / "screenshot.png"
        p.write_bytes(shot)
        b.screenshot_path = str(p)
    # 环境
    if device is not None:
        b.env["device"] = getattr(device, "device_id", "")
        for key, cmd in [("model", "getprop ro.product.model"),
                         ("android", "getprop ro.build.version.release"),
                         ("build", "getprop ro.build.display.id")]:
            try:
                ok, out = device.shell(cmd, timeout=10.0)
                if ok:
                    b.env[key] = out.strip()
            except Exception:  # pragma: no cover
                pass
        if inc.package:
            try:
                ok, out = device.shell(
                    f"dumpsys package {inc.package} | grep versionName", timeout=10.0)
                if ok and out.strip():
                    b.env["app_version"] = out.strip().splitlines()[0].strip()
            except Exception:  # pragma: no cover
                pass
    # 指标
    if inc.frame is not None:
        s = inc.frame
        b.metrics = {"fps": round(s.fps, 1), "janky_percent": round(s.janky_percent, 1),
                     "p95": s.p95, "causes": dict(s.causes)}
    # 日志摘录
    logs: List[str] = []
    for i in inc.issues:
        logs.append(f"[{i.kind_label}] {i.timestamp} {i.tag} {i.summary}")
        logs.extend(i.lines[:12])
    for e in inc.evidence:
        logs.append(f"{e.timestamp} {e.level}/{e.tag} {e.message}")
    b.logs_text = "\n".join(logs)
    (d / "logs.txt").write_text(b.logs_text, encoding="utf-8")
    b.logs_path = str(d / "logs.txt")
    # 描述 + 报告
    b.description = render_description(inc, b.env, b.metrics, bool(b.screenshot_path))
    (d / "report.md").write_text(b.description, encoding="utf-8")
    b.report_path = str(d / "report.md")
    return b


# ============================================================
# 平台适配器
# ============================================================

def _gh_headers(cfg) -> Dict[str, str]:
    return {"Authorization": f"Bearer {cfg.token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "vehicle-test-app"}


def submit_github(b: EvidenceBundle, cfg) -> dict:
    base = (cfg.base_url or "https://api.github.com").rstrip("/")
    repo = f"{cfg.owner}/{cfg.project}"
    headers = _gh_headers(cfg)
    body = b.description
    note = ""
    if b.screenshot_path:
        path = f"incident-evidence/{b.dir_name}/screenshot.png"
        content = base64.b64encode(Path(b.screenshot_path).read_bytes()).decode()
        try:
            st, _ = _put_json(f"{base}/repos/{repo}/contents/{path}", headers,
                              {"message": f"incident evidence {b.dir_name}",
                               "content": content, "branch": cfg.branch})
            if st in (200, 201):
                raw = f"https://raw.githubusercontent.com/{repo}/{cfg.branch}/{path}"
                body += f"\n\n## 截图\n![screenshot]({raw})\n"
            else:
                note = f"截图上传失败(HTTP {st})，Issue 仍创建"
        except Exception as e:
            note = f"截图上传异常({e})，Issue 仍创建"
    st, resp = _post_json(f"{base}/repos/{repo}/issues", headers,
                          {"title": b.title, "body": body,
                           "labels": [b.severity]})
    ok = st == 201
    return {"ok": ok, "url": resp.get("html_url", ""), "key": str(resp.get("number", "")),
            "message": note or (f"HTTP {st}" if not ok else "已创建 GitHub Issue")}


def submit_jira(b: EvidenceBundle, cfg) -> dict:
    base = cfg.base_url.rstrip("/")
    auth = base64.b64encode(f"{cfg.username}:{cfg.token}".encode()).decode()
    headers = {"Authorization": f"Basic {auth}"}
    st, resp = _post_json(f"{base}/rest/api/2/issue", headers, {
        "fields": {"project": {"key": cfg.project}, "summary": b.title,
                   "description": b.description,
                   "issuetype": {"name": cfg.issue_type}}})
    key = resp.get("key", "")
    note = ""
    if key and b.screenshot_path:
        try:
            _post_multipart(f"{base}/rest/api/2/issue/{key}/attachments",
                            {**headers, "X-Atlassian-Token": "no-check"},
                            b.screenshot_path)
        except Exception as e:
            note = f"附件上传失败({e})"
    ok = st == 201 and bool(key)
    return {"ok": ok, "url": f"{base}/browse/{key}" if key else "", "key": key,
            "message": note or (f"HTTP {st}" if not ok else "已创建 Jira Issue")}


def submit_zentao(b: EvidenceBundle, cfg) -> dict:
    base = cfg.base_url.rstrip("/")
    headers = {"Token": cfg.token}
    st, resp = _post_json(f"{base}/api.php/v1/products/{cfg.project}/bugs", headers, {
        "title": b.title, "severity": _severity_int(b.severity),
        "pri": _severity_int(b.severity), "steps": b.description,
        "openedBuild": "trunk"})
    bid = resp.get("id", "")
    note = ""
    if bid and b.screenshot_path:
        try:
            _post_multipart(f"{base}/api.php/v1/files", headers, b.screenshot_path)
        except Exception as e:
            note = f"附件上传失败({e})，Bug 仍创建"
    ok = st in (200, 201) and bool(bid)
    return {"ok": ok, "url": f"{base}/bug-view-{bid}.html" if bid else "",
            "key": str(bid),
            "message": note or (f"HTTP {st}" if not ok else "已创建禅道 Bug")}


def submit_webhook(b: EvidenceBundle, cfg) -> dict:
    shot_b64 = ""
    if b.screenshot_path:
        shot_b64 = base64.b64encode(Path(b.screenshot_path).read_bytes()).decode()
    payload = {"title": b.title, "description": b.description,
               "severity": b.severity, "package": b.package,
               "env": b.env, "metrics": b.metrics,
               "screenshot_base64": shot_b64, "logs": b.logs_text}
    st, resp = _post_json(cfg.base_url, {}, payload)
    ok = 200 <= st < 300
    return {"ok": ok, "url": cfg.base_url, "key": "",
            "message": f"HTTP {st}" if not ok else "已推送至 webhook"}


_ADAPTERS = {"github": submit_github, "jira": submit_jira,
             "zentao": submit_zentao, "webhook": submit_webhook}


def submit_defect(b: EvidenceBundle, cfg) -> dict:
    """按配置平台一键提交；返回 {ok,url,key,message}"""
    fn = _ADAPTERS.get(cfg.platform)
    if fn is None:
        return {"ok": False, "url": "", "key": "",
                "message": f"未知平台: {cfg.platform}"}
    if not cfg.token and cfg.platform != "webhook":
        return {"ok": False, "url": "", "key": "", "message": "未配置平台令牌"}
    if cfg.platform == "github" and not (cfg.owner and cfg.project):
        return {"ok": False, "url": "", "key": "", "message": "未配置 owner/project"}
    if cfg.platform in ("jira", "zentao") and not (cfg.base_url and cfg.project):
        return {"ok": False, "url": "", "key": "", "message": "未配置 base_url/project"}
    if cfg.platform == "webhook" and not cfg.base_url:
        return {"ok": False, "url": "", "key": "", "message": "未配置 webhook 地址"}
    try:
        return fn(b, cfg)
    except Exception as e:
        logger.debug(f"缺陷提交异常: {e}")
        return {"ok": False, "url": "", "key": "", "message": f"提交异常: {e}"}