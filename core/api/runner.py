"""
接口测试编排
============
把「环境变量 → 占位符替换 → 发请求 → 断言 → 提取变量 → 记历史」串成一条链路，
集合级运行时上下文在请求之间传递（登录接口提取 token，后续接口直接引用）。

同一套定义既能在接口测试面板里单发，也能作为用例步骤（StepType.API_REQUEST /
API_WS）进入执行引擎，因此这里只提供纯逻辑，不涉及任何 Qt 依赖。
"""

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from loguru import logger

from .assertions import AssertionResult, evaluate_assertions
from .client import HttpResponse, http_request
from .vars import apply_extractors, render, unresolved_placeholders
from .ws_client import run_ws_script


@dataclass
class RunResult:
    """一次接口调用的完整结果"""

    name: str = ""
    kind: str = "http"                  # http / ws
    request: Dict[str, Any] = field(default_factory=dict)
    response: Optional[HttpResponse] = None
    ws: Dict[str, Any] = field(default_factory=dict)
    assertions: List[AssertionResult] = field(default_factory=list)
    extracted: Dict[str, Any] = field(default_factory=dict)
    unresolved: List[str] = field(default_factory=list)
    error: str = ""
    ok: bool = False
    ms: float = 0.0
    status: int = 0
    size: int = 0

    @property
    def passed_count(self) -> int:
        return sum(1 for a in self.assertions if a.passed)

    def to_dict(self) -> dict:
        return {
            "name": self.name, "kind": self.kind, "ok": self.ok,
            "status": self.status, "ms": round(self.ms, 1), "size": self.size,
            "error": self.error, "unresolved": self.unresolved,
            "extracted": self.extracted,
            "assertions": [a.to_dict() for a in self.assertions],
            "method": self.request.get("method", ""),
            "url": self.request.get("url", ""),
        }

    def message(self) -> str:
        """给日志/缺陷用的一句话结论"""
        if self.error:
            return self.error
        failed = [a for a in self.assertions if not a.passed]
        if failed:
            first = failed[0]
            return f"{len(failed)}/{len(self.assertions)} 条断言未通过：{first.expr} {first.op} → {first.message}"
        if self.kind == "ws":
            return f"WebSocket 收到 {len(self.ws.get('messages') or [])} 条消息"
        return f"HTTP {self.status}，{self.ms:.0f}ms，{self.size}B"


class ApiRunner:
    """接口执行器：持有环境变量与跨请求上下文"""

    def __init__(self, env: Optional[Dict[str, Any]] = None,
                 context: Optional[Dict[str, Any]] = None,
                 store=None, env_name: str = ""):
        self.env = dict(env or {})
        # 直接复用传入的上下文字典（不拷贝、不用 `or` 兜底，空 dict 也要保留同一对象），
        # 使提取的变量能回写给调用方
        self.context = context if context is not None else {}
        self.store = store
        self.env_name = env_name

    # ---------- 上下文 ----------

    def variables(self) -> Dict[str, Any]:
        """环境变量 + 运行时提取变量（后者覆盖前者）"""
        merged = dict(self.env)
        merged.update(self.context)
        return merged

    def reset_context(self) -> None:
        """原地清空，保持与调用方共享同一个 dict"""
        self.context.clear()

    # ---------- 单请求 ----------

    def run(self, defn: Dict[str, Any], record: bool = True) -> RunResult:
        defn = defn or {}
        kind = str(defn.get("kind") or "http").lower()
        rendered = render(defn, self.variables())
        unresolved = sorted(set(
            unresolved_placeholders(rendered.get("url")) +
            unresolved_placeholders(rendered.get("headers")) +
            unresolved_placeholders(rendered.get("query")) +
            unresolved_placeholders(rendered.get("body"))
        ))
        result = RunResult(
            name=str(rendered.get("name") or defn.get("name") or "请求"),
            kind=kind, request=rendered, unresolved=unresolved)
        if unresolved:
            logger.warning(f"接口请求存在未定义变量: {', '.join(unresolved)}")
        # URL 里还留着 {{x}} 说明环境或上游变量没填，发出去只会打到错误地址，
        # 对写接口（POST/PUT）尤其危险，直接判定失败且不发起请求
        url_unresolved = bool(unresolved_placeholders(rendered.get("url")))

        try:
            if url_unresolved:
                result.error = f"URL 含未定义变量，已跳过请求: {rendered.get('url')}"
            elif kind == "ws":
                self._run_ws(rendered, result)
            else:
                self._run_http(rendered, result)
        except Exception as e:
            result.error = f"请求异常: {e}"
            result.ok = False

        if result.unresolved:
            note = "未定义变量: " + ", ".join(result.unresolved)
            result.error = f"{result.error}; {note}".strip("; ") if result.error else note

        if not url_unresolved:
            # 断言
            if kind == "ws":
                result.assertions = self._ws_assertions(rendered, result)
            else:
                body_obj = result.response.json() if result.response else None
                result.assertions = evaluate_assertions(
                    rendered.get("assertions") or [], result.response, body_obj)

            # 提取变量（供后续请求引用）
            if kind == "http" and result.response is not None:
                result.extracted = apply_extractors(
                    rendered.get("extract") or {}, result.response,
                    result.response.json())
            elif kind == "ws":
                result.extracted = self._ws_extract(rendered, result)
        self.context.update(result.extracted)

        if result.error:
            result.ok = False
        elif result.assertions:
            result.ok = all(a.passed for a in result.assertions)
        elif kind == "ws":
            result.ok = bool(result.ws.get("messages"))
        else:
            result.ok = result.response is not None

        if record and self.store is not None:
            try:
                self.store.add_history({
                    "request_id": defn.get("id", ""),
                    "name": result.name,
                    "ts": time.time(),
                    "status": result.status,
                    "ms": result.ms,
                    "size": result.size,
                    "ok": result.ok,
                    "env": self.env_name,
                    "error": result.error,
                    "summary": result.message(),
                    "assertions": [a.to_dict() for a in result.assertions],
                })
            except Exception as e:
                logger.debug(f"接口历史写入失败: {e}")
        return result

    def _run_http(self, rendered: Dict[str, Any], result: RunResult) -> None:
        body = rendered.get("body")
        body_type = str(rendered.get("body_type") or "none").lower()
        if isinstance(body, str) and body_type == "json":
            try:
                body = json.loads(body) if body.strip() else ""
            except Exception:
                pass        # 保留原始字符串，按 raw 发送语义处理
        resp = http_request(
            method=str(rendered.get("method") or "GET"),
            url=str(rendered.get("url") or ""),
            headers=rendered.get("headers") or {},
            query=rendered.get("query") or {},
            body=body,
            body_type=body_type,
            timeout=float(rendered.get("timeout") or 10.0),
            verify=bool(rendered.get("verify", True)),
            follow_redirects=bool(rendered.get("follow_redirects", True)),
            auth=rendered.get("auth") or {},
        )
        result.response = resp
        result.status = resp.status
        result.size = resp.size
        result.ms = resp.ms

    def _run_ws(self, rendered: Dict[str, Any], result: RunResult) -> None:
        out = run_ws_script(
            url=str(rendered.get("url") or ""),
            messages=rendered.get("messages") or rendered.get("body") or [],
            expect=rendered.get("expect") or {},
            timeout=float(rendered.get("timeout") or 10.0),
            verify=bool(rendered.get("verify", True)),
            headers=rendered.get("headers") or {},
        )
        result.ws = out
        result.ms = float(out.get("ms") or 0.0)
        result.size = sum(len(m) for m in out.get("messages") or [])
        if out.get("error"):
            result.error = out["error"]
        elif not out.get("ok"):
            result.error = "WebSocket 未收到符合预期的回包"

    def _ws_assertions(self, rendered: Dict[str, Any], result: RunResult) -> List[AssertionResult]:
        """WebSocket 的断言基于收到的消息列表"""
        messages = result.ws.get("messages") or []
        assertions = list(rendered.get("assertions") or [])
        expect = rendered.get("expect") or {}
        if expect and not any(
                isinstance(a, dict) and a.get("type") == "ws" for a in assertions):
            assertions.append({"type": "ws", "op": "matched"})
        results: List[AssertionResult] = []
        for item in assertions:
            if isinstance(item, dict) and str(item.get("type") or "").lower() == "ws":
                passed = bool(result.ws.get("matched", True)) and bool(messages)
                results.append(AssertionResult(
                    expr="ws.received", op=str(item.get("op") or "matched"),
                    expected=item.get("value", expect), actual=len(messages),
                    passed=passed, kind="ws",
                    message="" if passed else "未收到符合预期的 WebSocket 消息"))
                continue
            # 其余断言逐条套用到「最后一条消息」上
            fake = _WsAsResponse(messages[-1] if messages else "", result.ms)
            results.extend(evaluate_assertions([item], fake, _try_json(
                messages[-1] if messages else "")))
        return results

    def _ws_extract(self, rendered: Dict[str, Any], result: RunResult) -> Dict[str, Any]:
        messages = result.ws.get("messages") or []
        if not messages:
            return {}
        specs = rendered.get("extract") or {}
        return apply_extractors(specs, _WsAsResponse(messages[-1], result.ms),
                                _try_json(messages[-1]))

    # ---------- 集合 ----------

    def run_collection(self, requests: List[Dict[str, Any]],
                       on_progress: Optional[Callable[[int, int, RunResult], None]] = None,
                       stop_on_failure: bool = False) -> List[RunResult]:
        self.reset_context()
        results: List[RunResult] = []
        total = len(requests or [])
        for idx, defn in enumerate(requests or [], start=1):
            res = self.run(defn)
            results.append(res)
            if on_progress:
                try:
                    on_progress(idx, total, res)
                except Exception as e:
                    logger.debug(f"接口集合进度回调异常: {e}")
            if stop_on_failure and not res.ok:
                logger.info(f"接口集合在「{res.name}」失败后停止")
                break
        return results


# ---------- WebSocket 断言适配 ----------

def _try_json(text: str):
    try:
        return json.loads(text)
    except Exception:
        return None


class _WsAsResponse:
    """让 WebSocket 的单条消息复用 HTTP 断言求值器"""

    def __init__(self, text: str, ms: float = 0.0):
        self.text = text or ""
        self.ms = ms
        self.size = len(self.text)
        self.status = 0
        self.ok = bool(text)
        self.error = ""

    def json(self):
        return _try_json(self.text)

    def header(self, name: str):
        return None