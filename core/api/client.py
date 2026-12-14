"""
HTTP 客户端（零第三方依赖）
===========================
基于标准库 urllib 实现接口测试需要的能力：

- 任意方法（GET/POST/PUT/DELETE/PATCH/HEAD/OPTIONS 及自定义）
- query 参数合并、JSON / 表单 / 原始文本请求体
- 请求头、Basic / Bearer 鉴权
- 是否跟随重定向可控（3xx 作为响应返回而不是错误）
- 自签证书（内网车机服务）可关闭校验
- 4xx/5xx 视为"有响应"，返回状态码与响应体供断言
- 连接层失败（DNS/拒绝/超时/TLS）抛 HttpRequestError
- 记录耗时（ms）与响应大小，供性能断言使用
- `parse_curl()` 支持从 cURL 命令导入请求
"""

import base64
import json
import shlex
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

DEFAULT_TIMEOUT = 10.0
MAX_BODY_ECHO = 200_000          # 响应体最多保留 200KB，避免超大下载撑爆内存


class HttpRequestError(Exception):
    """连接层失败（不是 HTTP 状态码错误）"""


@dataclass
class HttpResponse:
    """一次接口调用的结果"""

    status: int = 0
    reason: str = ""
    headers: Dict[str, str] = field(default_factory=dict)   # key 已小写
    header_names: Dict[str, str] = field(default_factory=dict)  # 小写 → 原始大小写
    body: bytes = b""
    total: int = 0            # 响应体真实字节数（body 只保留前 MAX_BODY_ECHO）
    ms: float = 0.0
    url: str = ""
    method: str = "GET"
    error: str = ""

    @property
    def size(self) -> int:
        return self.total or len(self.body)

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 400

    def json(self) -> Optional[Any]:
        """响应体按 JSON 解析；非 JSON 返回 None（不抛异常）"""
        if not hasattr(self, "_json_cache"):
            text = self.text.strip()
            try:
                object.__setattr__(self, "_json_cache", json.loads(text) if text else None)
            except Exception:
                object.__setattr__(self, "_json_cache", None)
        return getattr(self, "_json_cache", None)

    def header(self, name: str) -> Optional[str]:
        if not name:
            return None
        return self.headers.get(str(name).strip().lower())

    def summary(self, limit: int = 400) -> str:
        text = self.text.strip().replace("\r", "")
        if len(text) > limit:
            text = text[:limit] + " …"
        return text


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """redirect_request 返回 None → urllib 把 3xx 作为 HTTPError 抛出"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def _merge_query(url: str, query: Optional[Dict[str, Any]]) -> str:
    if not query:
        return url
    parts = urllib.parse.urlsplit(url)
    existing = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    extra: List[Tuple[str, str]] = []
    for key, value in query.items():
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            extra.extend((str(key), str(v)) for v in value)
        else:
            extra.append((str(key), str(value)))
    merged = urllib.parse.urlencode(existing + extra, doseq=True)
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, merged, parts.fragment))


def _encode_body(body: Any, body_type: str) -> Tuple[Optional[bytes], Dict[str, str]]:
    """返回 (请求体, 需要补充的 Content-Type)"""
    bt = (body_type or "none").lower()
    if bt == "none" or body in (None, "", {}, []):
        return None, {}
    if isinstance(body, (dict, list)) and bt in ("json", "form"):
        if bt == "form":
            return urllib.parse.urlencode(body, doseq=True).encode("utf-8"), \
                {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"}
        return json.dumps(body, ensure_ascii=False).encode("utf-8"), \
            {"Content-Type": "application/json; charset=utf-8"}
    if isinstance(body, (dict, list)):
        return json.dumps(body, ensure_ascii=False).encode("utf-8"), \
            {"Content-Type": "application/json; charset=utf-8"}
    raw = body if isinstance(body, bytes) else str(body)
    data = raw if isinstance(raw, bytes) else raw.encode("utf-8")
    ctype = {"form": "application/x-www-form-urlencoded; charset=utf-8",
             "json": "application/json; charset=utf-8"}.get(bt, "text/plain; charset=utf-8")
    return data, {"Content-Type": ctype}


def _build_headers(headers: Optional[Dict[str, Any]], auth: Optional[Dict[str, Any]]
                   ) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for key, value in (headers or {}).items():
        if value is None or str(key).strip() == "":
            continue
        out[str(key).strip()] = str(value)
    lowered = {k.lower(): k for k in out}

    if auth:
        atype = str(auth.get("type") or "").lower()
        if atype == "basic":
            token = base64.b64encode(
                f"{auth.get('user', '')}:{auth.get('pass', auth.get('password', ''))}".encode()
            ).decode()
            if "authorization" not in lowered:
                out["Authorization"] = f"Basic {token}"
        elif atype == "bearer":
            token = str(auth.get("token") or "").strip()
            if token and "authorization" not in lowered:
                prefix = "" if token.lower().startswith("bearer ") else "Bearer "
                out["Authorization"] = f"{prefix}{token}"
        elif atype == "apikey" and auth.get("name"):
            out[str(auth["name"])] = str(auth.get("value", ""))
    return out


def _read_body(f) -> Tuple[bytes, int]:
    """
    只保留前 MAX_BODY_ECHO 字节用于展示，但把剩余字节读完并计数，
    否则 size 断言会把 5MB 的响应算成 200KB 而误判通过。
    """
    keep = f.read(MAX_BODY_ECHO + 1) or b""
    total = len(keep)
    while True:
        try:
            chunk = f.read(65536)
        except Exception:
            break
        if not chunk:
            break
        total += len(chunk)
    return keep[:MAX_BODY_ECHO], total


def _response_from_error(exc: urllib.error.HTTPError) -> HttpResponse:
    """4xx/5xx/3xx 也是有效响应：读出状态码、响应头与响应体"""
    try:
        raw, total = _read_body(exc)
    except Exception:
        raw, total = b"", 0
    headers, names = {}, {}
    try:
        for key, value in (exc.headers.items() if exc.headers else []):
            headers[key.lower()] = value
            names[key.lower()] = key
    except Exception:
        pass
    return HttpResponse(
        status=int(getattr(exc, "code", 0) or 0),
        reason=str(getattr(exc, "reason", "") or ""),
        headers=headers,
        header_names=names,
        body=raw[:MAX_BODY_ECHO],
        total=total,
    )


def http_request(method: str, url: str, headers: Optional[Dict[str, Any]] = None,
                 query: Optional[Dict[str, Any]] = None, body: Any = None,
                 body_type: str = "none", timeout: float = DEFAULT_TIMEOUT,
                 verify: bool = True, follow_redirects: bool = True,
                 auth: Optional[Dict[str, Any]] = None) -> HttpResponse:
    """
    发起一次 HTTP 请求。连接层失败抛 HttpRequestError；
    HTTP 状态码错误（含 4xx/5xx/3xx）返回 HttpResponse 供断言使用。
    """
    if not url:
        raise HttpRequestError("请求 URL 为空")
    if not url.startswith(("http://", "https://")):
        url = "http://" + url          # 允许省略协议，默认 http

    method = (method or "GET").upper()
    final_url = _merge_query(url, query)
    data, extra_ct = _encode_body(body, body_type)
    final_headers = _build_headers(headers, auth)
    for key, value in extra_ct.items():
        if key.lower() not in {k.lower() for k in final_headers}:
            final_headers[key] = value

    req = urllib.request.Request(final_url, data=data, method=method)
    for key, value in final_headers.items():
        req.add_header(key, value)
    req.add_header("User-Agent", req.get_header("User-agent") or "vehicle-test-app/1.0")

    handlers: List[Any] = []
    if not verify:
        # 仅用于车机内网自签证书调试：逐请求生效，不修改全局 SSL 默认配置
        logger.warning("已关闭 TLS 证书校验（verify=false），仅建议用于内网测试环境")
        handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
    if not follow_redirects:
        handlers.append(_NoRedirect())
    opener = urllib.request.build_opener(*handlers)

    start = time.perf_counter()
    try:
        with opener.open(req, timeout=float(timeout or DEFAULT_TIMEOUT)) as resp:
            raw, total = _read_body(resp)
            headers_out, names = {}, {}
            for key, value in resp.headers.items():
                headers_out[key.lower()] = value
                names[key.lower()] = key
            status = int(getattr(resp, "status", 0) or resp.getcode() or 0)
            reason = str(getattr(resp, "reason", "") or "")
    except urllib.error.HTTPError as e:
        result = _response_from_error(e)
        result.ms = (time.perf_counter() - start) * 1000.0
        result.url = final_url
        result.method = method
        return result
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        raise HttpRequestError(f"无法连接 {final_url}: {reason}") from e
    except ssl.SSLError as e:
        raise HttpRequestError(f"TLS 握手失败（自签证书可关闭 SSL 校验）: {e}") from e
    except TimeoutError as e:
        raise HttpRequestError(f"请求超时（>{timeout}s）: {final_url}") from e
    except Exception as e:
        raise HttpRequestError(f"请求失败: {e}") from e

    return HttpResponse(
        status=status, reason=reason, headers=headers_out, header_names=names,
        body=raw[:MAX_BODY_ECHO],
        total=total,
        ms=(time.perf_counter() - start) * 1000.0,
        url=final_url, method=method,
    )


# ---------- cURL 导入 ----------

_CURL_VALUE_FLAGS = {
    "-X": "--request", "-H": "--header", "-d": "--data",
    "--data-raw": "--data", "--data-binary": "--data", "--data-urlencode": "--data",
    "-u": "--user", "-o": "--output", "--connect-timeout": "--connect-timeout",
    "-m": "--max-time", "--url": "--url", "-A": "--user-agent", "-b": "--cookie",
}
_CURL_BOOL_FLAGS = {"-L", "--location", "-k", "--insecure", "-s", "--silent",
                    "-S", "--show-error", "-v", "--verbose", "-G", "--get"}


def parse_curl(text: str) -> Dict[str, Any]:
    """
    把 cURL 命令解析成请求定义 dict（method/url/headers/body/body_type/verify/timeout）。
    覆盖常见用法；不支持 -F 多文件上传等冷门选项。
    """
    text = (text or "").strip().replace("\\\n", " ").replace("^\n", " ")
    if not text:
        raise ValueError("cURL 内容为空")
    try:
        tokens = shlex.split(text, posix=True)
    except ValueError:
        tokens = text.split()
    if tokens and tokens[0].lower() in ("curl", "./curl"):
        tokens = tokens[1:]

    defn: Dict[str, Any] = {"method": "", "url": "", "headers": {},
                            "body": "", "body_type": "none",
                            "verify": True, "timeout": DEFAULT_TIMEOUT}
    data_chunks: List[str] = []
    user = ""
    method_override = ""
    is_get_flag = False

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in _CURL_BOOL_FLAGS:
            if tok in ("-k", "--insecure"):
                defn["verify"] = False
            elif tok in ("-G", "--get"):
                is_get_flag = True
            i += 1
            continue
        if tok in _CURL_VALUE_FLAGS or tok.startswith("--"):
            canonical = _CURL_VALUE_FLAGS.get(tok, tok)
            value = tokens[i + 1] if i + 1 < len(tokens) and not tokens[i + 1].startswith("-") else ""
            if canonical == "--request":
                method_override = value.upper()
            elif canonical == "--header":
                if ":" in value:
                    key, _, val = value.partition(":")
                    defn["headers"][key.strip()] = val.strip()
            elif canonical == "--data":
                data_chunks.append(value)
            elif canonical == "--user":
                user = value
            elif canonical == "--url":
                defn["url"] = value
            elif canonical in ("--max-time", "--connect-timeout"):
                try:
                    defn["timeout"] = float(value)
                except ValueError:
                    pass
            elif canonical == "--user-agent":
                defn["headers"]["User-Agent"] = value
            elif canonical == "--cookie":
                defn["headers"]["Cookie"] = value
            i += 2
            continue
        if tok.startswith("http://") or tok.startswith("https://") or (
                "." in tok and " " not in tok and not tok.startswith("-")):
            defn["url"] = tok
        i += 1

    if data_chunks:
        defn["body"] = "&".join(data_chunks)
        ctype = next((v for k, v in defn["headers"].items()
                      if k.lower() == "content-type"), "")
        stripped = str(defn["body"]).lstrip()
        if "json" in ctype.lower() or stripped.startswith(("{", "[")):
            defn["body_type"] = "json"
        else:
            defn["body_type"] = "form" if "=" in str(defn["body"]) else "raw"

    if method_override:
        defn["method"] = method_override
    elif is_get_flag:
        defn["method"] = "GET"
    elif data_chunks:
        defn["method"] = "POST"
    else:
        defn["method"] = "GET"

    if user:
        login, _, password = user.partition(":")
        defn["auth"] = {"type": "basic", "user": login, "pass": password}

    if defn["body_type"] == "json" and isinstance(defn["body"], str):
        try:
            defn["body"] = json.loads(defn["body"])
        except Exception:
            defn["body_type"] = "raw"

    defn.setdefault("method", "GET")
    return defn