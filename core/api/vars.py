"""
变量替换、JSON 路径取值与变量提取
==================================
接口测试里的三件事：

1. `render(value, ctx)`：把 `{{host}}`、`{{token}}` 之类占位符替换成上下文变量。
   - 递归处理 dict / list / str
   - 整个字符串就是一个占位符时，直接注入原始对象（可以是 dict/list/数字），
     方便在 JSON body 里引用一整段变量
   - 未定义的占位符原样保留，由 `unresolved_placeholders()` 报告，避免静默发错请求
2. `json_path(data, path)`：取嵌套值，支持 `data.list[0].id`、`$.a.b`、`a["x.y"]`
3. `apply_extractors(specs, resp)`：从响应里提取变量，供后续请求使用
"""

import json
import re
from typing import Any, Dict, Optional, Tuple

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][\w.\-]*)\s*\}\}")
_PATH_TOKEN_RE = re.compile(r"[^.\[\]\"'$]+|\[\s*\"([^\"]*)\"\s*\]|\[\s*'([^']*)'\s*\]|\[\s*(-?\d+)\s*\]")


# ---------- 变量替换 ----------

def _substitute_text(text: str, ctx: Dict[str, Any]) -> Any:
    """整串是单个占位符时返回原始对象，否则做字符串内替换"""
    single = _PLACEHOLDER_RE.fullmatch(text.strip())
    if single:
        key = single.group(1)
        if key in ctx:
            return ctx[key]
        return text

    def repl(m: re.Match) -> str:
        key = m.group(1)
        if key in ctx:
            value = ctx[key]
            if isinstance(value, (dict, list)):
                return json.dumps(value, ensure_ascii=False)
            return "" if value is None else str(value)
        return m.group(0)        # 未定义：保留占位符，交给调用方检测

    return _PLACEHOLDER_RE.sub(repl, text)


def render(value: Any, ctx: Optional[Dict[str, Any]] = None) -> Any:
    """递归替换 `{{var}}`。ctx 为空时原样返回（深拷贝语义由调用方保证）"""
    if not ctx:
        return value
    if isinstance(value, str):
        return _substitute_text(value, ctx)
    if isinstance(value, dict):
        return {render(k, ctx): render(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [render(v, ctx) for v in value]
    if isinstance(value, tuple):
        return tuple(render(v, ctx) for v in value)
    return value


def unresolved_placeholders(value: Any) -> list:
    """收集仍未被替换的占位符名称（用于告警，避免带着 `{{x}}` 发请求）"""
    found: list = []

    def walk(v):
        if isinstance(v, str):
            found.extend(m.group(1) for m in _PLACEHOLDER_RE.finditer(v))
        elif isinstance(v, dict):
            for k, val in v.items():
                walk(k)
                walk(val)
        elif isinstance(v, (list, tuple)):
            for val in v:
                walk(val)

    walk(value)
    return sorted(set(found))


# ---------- JSON 路径 ----------

def _tokenize_path(path: str) -> list:
    tokens = []
    for m in _PATH_TOKEN_RE.finditer(path or ""):
        key_quoted, single_quoted, index = m.groups()
        if index is not None:
            tokens.append(int(index))
        elif key_quoted is not None:
            tokens.append(key_quoted)
        elif single_quoted is not None:
            tokens.append(single_quoted)
        else:
            tokens.append(m.group(0))
    return tokens


def json_path(data: Any, path: str) -> Tuple[bool, Any]:
    """
    按路径取值，返回 (是否存在, 值)。
    支持 `a.b[0].c`、`$.a.b`、`a["x.y"]`；路径为空表示整个响应体。
    """
    if path is None or str(path).strip() in ("", "$", "@"):
        return True, data
    current = data
    for token in _tokenize_path(str(path).strip()):
        if isinstance(token, int):
            if isinstance(current, (list, tuple)) and -len(current) <= token < len(current):
                current = current[token]
            else:
                return False, None
        elif isinstance(current, dict):
            if token in current:
                current = current[token]
            else:
                return False, None
        else:
            return False, None
    return True, current


# ---------- 变量提取 ----------

def apply_extractors(specs: Any, response, body_obj: Any = None) -> Dict[str, Any]:
    """
    按提取规则从响应里取值。

    specs 形如：
        {"token": {"from": "json", "path": "data.token"},
         "trace": {"from": "header", "name": "X-Trace-Id"},
         "ip":    {"from": "regex", "pattern": r"\\d+\\.\\d+\\.\\d+\\.\\d+"},
         "code":  {"from": "status"},
         "ms":    {"from": "time"}}
    也支持简写字符串：{"uid": "data.user.id"} 等价于 {"from": "json", "path": ...}
    """
    if not specs:
        return {}
    if body_obj is None:
        body_obj = response.json() if response is not None else None

    out: Dict[str, Any] = {}
    for name, spec in dict(specs).items():
        if isinstance(spec, str):
            spec = {"from": "json", "path": spec}
        if not isinstance(spec, dict):
            continue
        source = str(spec.get("from") or "json").lower()

        try:
            if source == "status":
                out[name] = getattr(response, "status", None)
            elif source == "time":
                out[name] = round(getattr(response, "ms", 0.0) or 0.0, 1)
            elif source == "size":
                out[name] = getattr(response, "size", 0)
            elif source == "body":
                out[name] = getattr(response, "text", "")
            elif source == "header":
                out[name] = response.header(str(spec.get("name") or spec.get("path") or "")) \
                    if hasattr(response, "header") else None
            elif source == "regex":
                text = str(spec.get("source") or getattr(response, "text", ""))
                m = re.search(str(spec.get("pattern") or ""), text)
                if m:
                    out[name] = m.group(int(spec.get("group", 0)))
            else:   # json（默认）
                found, value = json_path(body_obj, spec.get("path", ""))
                if found:
                    out[name] = value
        except Exception:
            # 正则写错、分组号越界等只丢这个变量，不让整条用例崩掉
            continue

    return {k: v for k, v in out.items() if v is not None}