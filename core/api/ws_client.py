"""
极简 WebSocket 客户端（RFC6455，零第三方依赖）
==============================================
车机本地服务、座舱网关常用 WebSocket 推送。这里实现接口测试够用的子集：

- ws:// 与 wss://（wss 复用系统证书校验，自签可关）
- 握手校验 Sec-WebSocket-Accept
- 发送掩码文本帧；接收自动应答 ping、忽略 pong、处理分片与关闭帧
- 文本/二进制消息按超时收集

不支持：扩展协商、子协议强制、每消息分片发送（服务端下行分片可正常聚合）。
"""

import base64
import hashlib
import json
import os
import re
import socket
import ssl
import struct
import time
import urllib.parse
from typing import Any, Dict, List, Optional

from loguru import logger

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_OP_CONT, _OP_TEXT, _OP_BIN, _OP_CLOSE, _OP_PING, _OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


class WebSocketError(Exception):
    """握手失败、连接中断等协议层错误"""


def _read_exact(f, n: int) -> bytes:
    data = f.read(n)
    if data is None or len(data) < n:
        raise WebSocketError("连接已被对端关闭或读取超时")
    return data


def _encode_frame(opcode: int, payload: bytes, mask: bool = True) -> bytes:
    header = bytearray()
    header.append(0x80 | opcode)          # FIN + opcode
    length = len(payload)
    if length < 126:
        first = length
    elif length < 65536:
        first, header = 126, header + struct.pack("!H", length)
    else:
        first, header = 127, header + struct.pack("!Q", length)
    header.append((0x80 if mask else 0x00) | first)
    if mask:
        key = os.urandom(4)
        header += key
        payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    return bytes(header) + payload


class WsClient:
    """一次 WebSocket 会话"""

    def __init__(self, url: str, timeout: float = 10.0, verify: bool = True,
                 headers: Optional[Dict[str, str]] = None):
        self.url = url
        self.timeout = float(timeout or 10.0)
        self.verify = verify
        self.extra_headers = dict(headers or {})
        self.sock = None
        self._f = None
        self._frag_buf = bytearray()
        self._frag_op = None
        self.closed = True

    # ---------- 连接 ----------

    def connect(self) -> "WsClient":
        parts = urllib.parse.urlsplit(self.url)
        if parts.scheme not in ("ws", "wss"):
            raise WebSocketError(f"不支持的协议: {parts.scheme or self.url}（需 ws:// 或 wss://）")
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "wss" else 80)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query

        try:
            raw = socket.create_connection((host, port), timeout=self.timeout)
        except OSError as e:
            raise WebSocketError(f"无法连接 {host}:{port}: {e}") from e

        if parts.scheme == "wss":
            ctx = ssl.create_default_context()
            if not self.verify:
                logger.warning("WebSocket 已关闭证书校验，仅建议用于内网测试环境")
                ctx = ssl._create_unverified_context()
            try:
                raw = ctx.wrap_socket(raw, server_hostname=host)
            except ssl.SSLError as e:
                raw.close()
                raise WebSocketError(f"TLS 握手失败: {e}") from e

        self.sock = raw
        self._f = raw.makefile("rwb")

        key = base64.b64encode(os.urandom(16)).decode()
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host}:{port}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        for name, value in self.extra_headers.items():
            if value is None or not str(name).strip():
                continue
            lines.append(f"{name}: {value}")
        self._f.write(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
        self._f.flush()

        status_line = self._f.readline().decode("latin-1", "replace").strip()
        if not status_line:
            raise WebSocketError("握手无响应")
        code = 0
        try:
            code = int(status_line.split()[1])
        except (IndexError, ValueError):
            raise WebSocketError(f"握手响应异常: {status_line}")

        headers = {}
        while True:
            line = self._f.readline()
            if line in (b"\r\n", b"\n", b""):
                break
            name, _, value = line.decode("latin-1", "replace").partition(":")
            headers[name.strip().lower()] = value.strip()

        if code != 101:
            self.close()
            raise WebSocketError(f"握手失败 HTTP {code} {headers.get('upgrade', '')}")
        if headers.get("sec-websocket-accept") != base64.b64encode(
                hashlib.sha1((key + _GUID).encode()).digest()).decode():
            self.close()
            raise WebSocketError("握手校验失败：Sec-WebSocket-Accept 不匹配")

        self.closed = False
        return self

    # ---------- 收发 ----------

    def send_text(self, text: str) -> None:
        if self.closed:
            raise WebSocketError("连接未建立或已关闭")
        self._f.write(_encode_frame(_OP_TEXT, text.encode("utf-8")))
        self._f.flush()

    def recv(self, timeout: Optional[float] = None) -> Optional[str]:
        """收一条消息；超时返回 None，对端关闭返回 None 并置 closed"""
        if self.closed:
            return None
        deadline = time.time() + (self.timeout if timeout is None else float(timeout))
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                return None
            try:
                self.sock.settimeout(remaining)
                b1, b2 = _read_exact(self._f, 2)
            except (socket.timeout, WebSocketError):
                return None
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", _read_exact(self._f, 2))[0]
            elif length == 127:
                length = struct.unpack("!Q", _read_exact(self._f, 8))[0]
            mask_key = _read_exact(self._f, 4) if masked else b""
            payload = _read_exact(self._f, length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))

            if opcode == _OP_PING:
                self._f.write(_encode_frame(_OP_PONG, payload))
                self._f.flush()
                continue
            if opcode == _OP_PONG:
                continue
            if opcode == _OP_CLOSE:
                self.close()
                return None
            if opcode in (_OP_TEXT, _OP_BIN):
                if fin:
                    return payload.decode("utf-8", "replace")
                self._frag_buf = bytearray(payload)
                self._frag_op = opcode
                continue
            if opcode == _OP_CONT:
                self._frag_buf += payload
                if fin:
                    data = bytes(self._frag_buf)
                    self._frag_buf = bytearray()
                    return data.decode("utf-8", "replace")
                continue
            raise WebSocketError(f"未知帧类型: {opcode}")

    def close(self) -> None:
        self.closed = True
        try:
            if self._f:
                self._f.write(_encode_frame(_OP_CLOSE, b""))
                self._f.flush()
        except Exception:
            pass
        for closer in (getattr(self, "_f", None), self.sock):
            try:
                if closer:
                    closer.close()
            except Exception:
                pass
        self._f = None
        self.sock = None

    def __enter__(self):
        return self.connect()

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def run_ws_script(url: str, messages: Optional[List[Any]] = None,
                  expect: Optional[Dict[str, Any]] = None,
                  timeout: float = 10.0, verify: bool = True,
                  headers: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    一次「连接 → 发送若干条 → 收集回包 → 断言」的 WebSocket 交互。

    messages: ["文本", {"delay": 0.2}, 123]  —— dict 形式可带 {"text":..., "delay":...}
    expect:   {"contains": "pong"} / {"regex": "..."} / {"json_path": "type", "equals": "ack"}
              / {"count": 3}（收到 N 条即结束）
    """
    result: Dict[str, Any] = {"ok": False, "messages": [], "error": "",
                              "ms": 0.0, "matched": False}
    expect = expect or {}
    wait = float(expect.get("timeout") or timeout or 10.0)
    client = WsClient(url, timeout=timeout, verify=verify, headers=headers)
    start = time.perf_counter()
    try:
        client.connect()
        for item in (messages or []):
            if isinstance(item, dict):
                delay = float(item.get("delay", 0) or 0)
                if delay:
                    time.sleep(delay)
                text = item.get("text", item.get("data", ""))
            else:
                text = item
            if isinstance(text, (dict, list)):
                text = json.dumps(text, ensure_ascii=False)
            if str(text) == "":
                continue
            client.send_text(str(text))

        need = int(expect.get("count") or 1)
        deadline = time.time() + wait
        while len(result["messages"]) < need and time.time() < deadline:
            msg = client.recv(timeout=max(0.1, deadline - time.time()))
            if msg is None:
                break
            result["messages"].append(msg)
            if _matches(msg, expect):
                result["matched"] = True
                break
        result["ok"] = bool(result["messages"]) and (
            result["matched"] if expect else True)
    except WebSocketError as e:
        result["error"] = str(e)
    except Exception as e:
        result["error"] = f"WebSocket 交互失败: {e}"
    finally:
        result["ms"] = round((time.perf_counter() - start) * 1000.0, 1)
        client.close()
    return result


def _matches(text: str, expect: Dict[str, Any]) -> bool:
    if not expect:
        return True
    if expect.get("contains") and str(expect["contains"]) not in text:
        return False
    if expect.get("regex") and not re.search(str(expect["regex"]), text, re.S):
        return False
    path = expect.get("json_path")
    if path:
        from .vars import json_path
        try:
            obj = json.loads(text)
        except Exception:
            return False
        found, value = json_path(obj, path)
        if not found:
            return False
        if "equals" in expect and str(value) != str(expect["equals"]):
            return False
        return True
    if expect.get("equals") is not None and text.strip() != str(expect["equals"]).strip():
        return False
    return True