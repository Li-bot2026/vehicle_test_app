"""
接口断言求值
============
断言以列表描述，逐条求值并给出「期望 / 实际 / 是否通过」，方便直接展示与提缺陷。

支持的断言项：
    {"type": "status", "op": "eq", "value": 200}          # 状态码
    {"type": "time",   "op": "lt", "value": 1000}         # 耗时（毫秒）
    {"type": "size",   "op": "lt", "value": 1048576}      # 响应体大小（字节）
    {"type": "ok"}                                        # 2xx/3xx
    {"type": "json",   "path": "data.list[0].id", "op": "eq", "value": 7}
    {"type": "header", "name": "Content-Type", "op": "contains", "value": "json"}
    {"type": "body",   "op": "regex", "value": "\"code\"\\s*:\\s*0"}

比较操作：eq / ne / contains / not_contains / regex / gt / gte / lt / lte /
          exists / not_exists / in / not_in / type / startswith / endswith /
          len_eq / len_gte / len_lte

也接受简写字符串："status==200"、"time<1000"、"data.token"（等价于该路径存在）。
"""

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .vars import json_path

_TYPE_NAMES = {
    "int": int, "integer": int, "float": float, "number": (int, float),
    "str": str, "string": str, "bool": bool, "boolean": bool,
    "list": list, "array": list, "dict": dict, "object": dict,
    "none": type(None), "null": type(None),
}

_NUMERIC_OPS = {"gt", "gte", "lt", "lte"}


@dataclass
class AssertionResult:
    """单条断言的判定结果"""

    expr: str = ""
    op: str = "eq"
    expected: Any = None
    actual: Any = None
    passed: bool = False
    message: str = ""
    kind: str = "json"

    def to_dict(self) -> dict:
        return {
            "expr": self.expr, "op": self.op, "expected": self.expected,
            "actual": _short(self.actual), "passed": self.passed,
            "message": self.message, "kind": self.kind,
        }


def _short(value: Any, limit: int = 120) -> Any:
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False)
        return text[:limit] + "…" if len(text) > limit else text
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "…"
    return value


def _coerce(value: Any) -> Optional[float]:
    """能转成数字就转，用于大小比较"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _compare(op: str, actual: Any, expected: Any, exists: bool) -> (bool, str):
    if op in ("exists", "not_exists"):
        ok = exists if op == "exists" else not exists
        return ok, "" if ok else ("路径不存在" if op == "exists" else "路径存在，预期不存在")

    if not exists:
        return False, "取值失败：路径不存在"

    if op == "eq":
        if isinstance(actual, (dict, list)) and isinstance(expected, str):
            ok = json.dumps(actual, ensure_ascii=False) == expected
        else:
            a, e = _coerce(actual), _coerce(expected)
            ok = (a == e) if (a is not None and e is not None) else (actual == expected)
        return ok, "" if ok else f"实际 {actual!r} ≠ 预期 {expected!r}"

    if op == "ne":
        passed, _ = _compare("eq", actual, expected, True)
        return (not passed), "" if not passed else f"实际等于预期 {expected!r}"

    if op in ("contains", "not_contains"):
        if isinstance(actual, (list, tuple)):
            hit = expected in actual or str(expected) in [str(x) for x in actual]
        elif isinstance(actual, dict):
            hit = str(expected) in {str(k) for k in actual}
        else:
            hit = str(expected) in str(actual)
        want = op == "contains"
        ok = hit == want
        return ok, "" if ok else (
            f"不包含 {expected!r}" if want else f"意外包含 {expected!r}")

    if op in ("startswith", "endswith"):
        text = str(actual)
        ok = text.startswith(str(expected)) if op == "startswith" else text.endswith(str(expected))
        return ok, "" if ok else f"{text[:60]!r} 不满足 {op} {expected!r}"

    if op == "regex":
        try:
            m = re.search(str(expected), str(actual), re.S)
        except re.error as e:
            return False, f"正则表达式非法：{expected!r}（{e}）"
        return bool(m), "" if m else f"正则未匹配：{expected!r}"

    if op in ("in", "not_in"):
        # 期望值写成 "a,b,c" 时按逗号拆集合，否则会变成子串/单字符匹配
        if isinstance(expected, (list, tuple, set)):
            pool = list(expected)
        else:
            pool = [p.strip() for p in str(expected or "").split(",") if p.strip()]
        hit = actual in pool or str(actual) in [str(x) for x in pool]
        want = op == "in"
        ok = hit == want
        return ok, "" if ok else f"{actual!r} {'不在' if want else '在'} 集合 {pool!r} 中"

    if op in _NUMERIC_OPS:
        a, e = _coerce(actual), _coerce(expected)
        if a is None or e is None:
            return False, f"无法比较：实际 {actual!r} 与预期 {expected!r} 不是数值"
        ok = {"gt": a > e, "gte": a >= e, "lt": a < e, "lte": a <= e}[op]
        return ok, "" if ok else f"实际 {a:g} 不满足 {op} {e:g}"

    if op == "type":
        want = _TYPE_NAMES.get(str(expected).lower())
        if want is None:
            return False, f"未知类型名 {expected!r}"
        ok = isinstance(actual, want) and not (want is int and isinstance(actual, bool))
        return ok, "" if ok else f"实际类型 {type(actual).__name__} ≠ {expected}"

    if op in ("len_eq", "len_gte", "len_lte"):
        try:
            length = len(actual)
        except TypeError:
            return False, f"无法取长度：{type(actual).__name__}"
        e = int(_coerce(expected) or 0)
        ok = {"len_eq": length == e, "len_gte": length >= e, "len_lte": length <= e}[op]
        return ok, "" if ok else f"长度 {length} 不满足 {op} {e}"

    return False, f"不支持的操作符: {op}"


_SHORT_RE = re.compile(r"^\s*([A-Za-z_][\w.\-]*)\s*(==|!=|>=|<=|>|<|=)\s*(.+?)\s*$")


def _normalize(assertion: Any) -> Optional[Dict[str, Any]]:
    """把简写字符串转成断言 dict"""
    if isinstance(assertion, dict):
        return assertion
    if not isinstance(assertion, str) or not assertion.strip():
        return None
    text = assertion.strip()
    m = _SHORT_RE.match(text)
    if m:
        left, op, right = m.group(1), m.group(2), m.group(3).strip().strip('"\'')
        mapping = {"==": "eq", "=": "eq", "!=": "ne", ">": "gt", ">=": "gte",
                   "<": "lt", "<=": "lte"}
        cmp_op = mapping.get(op, "eq")
        field_name = left.lower()
        if field_name in ("status", "code"):
            return {"type": "status", "op": cmp_op, "value": right}
        if field_name in ("time", "ms", "duration"):
            return {"type": "time", "op": cmp_op, "value": right}
        if field_name in ("size", "length"):
            return {"type": "size", "op": cmp_op, "value": right}
        return {"type": "json", "path": left, "op": cmp_op, "value": right}
    return {"type": "json", "path": text, "op": "exists"}


def evaluate_assertions(assertions: Any, response, body_obj: Any = None
                        ) -> List[AssertionResult]:
    """
    逐条求值。response 为 core.api.client.HttpResponse（或具备同名属性的对象）；
    连接层失败（response 为 None / response.error 非空）时，所有断言判失败并给出原因。
    """
    results: List[AssertionResult] = []
    if isinstance(assertions, dict):
        assertions = [assertions]
    if not assertions:
        return results

    conn_error = response is None or (getattr(response, "error", "") or "")
    data = body_obj if body_obj is not None else (response.json() if response is not None else None)

    for raw in list(assertions):
        spec = _normalize(raw)
        if not spec:
            continue
        kind = str(spec.get("type") or spec.get("kind") or "json").lower()
        op = str(spec.get("op") or spec.get("operator") or "eq").lower()
        expected = spec.get("value", spec.get("expected"))
        expr = (spec.get("expr") or spec.get("path") or spec.get("name") or kind)

        if conn_error:
            results.append(AssertionResult(
                expr=str(expr), op=op, expected=expected, actual=None, passed=False,
                kind=kind, message=f"请求未成功：{conn_error}"))
            continue

        if kind in ("ok", "success"):
            ok = bool(getattr(response, "ok", False))
            results.append(AssertionResult(
                expr=f"{kind}", op="truthy", expected=True,
                actual=getattr(response, "status", 0), passed=ok, kind=kind,
                message="" if ok else f"状态码 {getattr(response, 'status', 0)} 不是 2xx/3xx"))
            continue

        if kind == "status":
            actual, exists = getattr(response, "status", 0), True
            expr = "status"
        elif kind == "time":
            actual, exists = round(getattr(response, "ms", 0.0) or 0.0, 1), True
            expr = "time"
        elif kind == "size":
            actual, exists = getattr(response, "size", 0), True
            expr = "size"
        elif kind == "header":
            name = spec.get("name") or spec.get("path") or ""
            actual = response.header(str(name))
            exists = actual is not None
            expr = f"header[{name}]"
        elif kind == "body":
            actual, exists = response.text, True
            expr = "body"
        else:
            path = spec.get("path", "")
            exists, actual = json_path(data, path)
            expr = f"json:{path}" if path else "json"

        if op == "eq" and kind == "status" and expected is None:
            passed, message = bool(getattr(response, "ok", False)), ""
        else:
            try:
                passed, message = _compare(op, actual, expected, exists)
            except Exception as e:      # 单条断言出错只判失败，不掀翻整个请求
                passed, message = False, f"断言求值异常：{e}"
        results.append(AssertionResult(
            expr=str(expr), op=op, expected=expected, actual=actual,
            passed=passed, message=message, kind=kind))

    return results


def all_passed(results: List[AssertionResult]) -> bool:
    return all(r.passed for r in results)


def failed_results(results: List[AssertionResult]) -> List[AssertionResult]:
    return [r for r in results if not r.passed]