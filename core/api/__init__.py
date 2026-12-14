"""
接口测试（API 测试）模块
========================
在不引入第三方依赖的前提下，为车机测试工具补齐 HTTP / WebSocket 接口测试能力：

- client.py      HTTP 客户端（基于 urllib，支持重定向控制、自签证书、超时、鉴权）
- ws_client.py   极简 WebSocket 客户端（RFC6455，文本帧，ws/wss）
- vars.py        {{变量}} 替换 + JSON 路径取值 + 变量提取
- assertions.py  断言求值（状态码 / 耗时 / JSON 路径 / 响应头 / 正文 / 类型）
- store.py       集合 / 请求 / 环境 / 历史的 SQLite 持久化
- runner.py      单请求与集合级编排（上下文变量在步骤间传递）

与既有用例体系的打通：StepType.API_REQUEST / API_WS 已注册到执行引擎，
接口请求可以直接作为测试步骤进入用例库、执行、报告与缺陷闭环。
"""

from .client import HttpResponse, HttpRequestError, http_request
from .vars import render, json_path, apply_extractors, unresolved_placeholders
from .assertions import evaluate_assertions, AssertionResult
from .runner import ApiRunner, RunResult

__all__ = [
    "HttpResponse", "HttpRequestError", "http_request",
    "render", "json_path", "apply_extractors", "unresolved_placeholders",
    "evaluate_assertions", "AssertionResult",
    "ApiRunner", "RunResult",
]