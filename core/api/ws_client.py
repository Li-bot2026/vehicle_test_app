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
        self._buf = bytearray()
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
        if any(c in path + host for c in "\r\n\x00"):
            raise WebSocketError("URL 含非法换行（变量未正确填充）")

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
            except Exception as e:
                # 不只是 SSLError：超时等 OSError 也要关掉已连上的 socket，否则句柄泄漏
                raw.close()
                raise WebSocketError(f"TLS 握手失败: {e}") from e

        self.sock = raw
        self._buf = bytearray()          # 私有接收缓冲：握手与帧读取共用，避免混用丢字节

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
            name, value = str(name).strip(), str(value)
            # 变量替换后的值可能带换行，会污染握手请求（响应头注入）
            if any(c in name + value for c in "\r\n\x00"):
                raise WebSocketError(f"握手请求头非法（含换行）: {name}")
            lines.append(f"{name}: {value}")
        self._send_raw(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))

        deadline = time.time() + self.timeout
        status_line = (self._readline(deadline) or b"").decode("latin-1", "replace").strip()
        if not status_line:
            raise WebSocketError("握手无响应")
        code = 0
        try:
            code = int(status_line.split()[1])
        except (IndexError, ValueError):
            raise WebSocketError(f"握手响应异常: {status_line}")

        headers = {}
        while True:
            raw_line = self._readline(deadline)
            if raw_line in (b"\r\n", b"\n", b""):
                break
            name, _, value = raw_line.decode("latin-1", "replace").partition(":")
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

    # ---------- 底层收发 ----------

    def _send_raw(self, data: bytes) -> None:
        if self.sock is None:
            raise WebSocketError("连接未建立或已关闭")
        self.sock.sendall(data)

    def _fill(self, deadline: float) -> None:
        """从 socket 续读一段数据进缓冲；超时静默返回，EOF/中断抛错"""
        remaining = deadline - time.time()
        if remaining <= 0:
            return
        try:
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(65536)
        except (socket.timeout, TimeoutError):
            return
        except OSError as e:
            raise WebSocketError(f"连接中断: {e}") from e
        if not chunk:
            raise WebSocketError("对端关闭了连接")
        self._buf += chunk

    def _read(self, n: int, deadline: float) -> Optional[bytes]:
        """
        读满 n 字节。超时返回 None 而不是抛错：已到达的字节留在 self._buf，
        下一轮从断点续读，长帧不会被误判成连接关闭。
        """
        while len(self._buf) < n:
            before = len(self._buf)
            self._fill(deadline)
            if len(self._buf) == before:        # 超时且无新数据
                return None
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _readline(self, deadline: float) -> Optional[bytes]:
        """读到换行符为止；超时且无换行返回 None（数据仍留在缓冲）"""
        idx = self._buf.find(b"\n")
        while idx < 0:
            before = len(self._buf)
            self._fill(deadline)
            if len(self._buf) == before:
                return None
            idx = self._buf.find(b"\n")
        line = bytes(self._buf[:idx + 1])
        del self._buf[:idx + 1]
        return line

    # ---------- 收发 ----------

    def send_text(self, text: str) -> None:
        if self.closed:
            raise WebSocketError("连接未建立或已关闭")
        self._send_raw(_encode_frame(_OP_TEXT, text.encode("utf-8")))

    def recv(self, timeout: Optional[float] = None) -> Optional[str]:
        """收一条消息；超时返回 None，对端关闭返回 None 并置 closed"""
        if self.closed:
            return None
        deadline = time.time() + (self.timeout if timeout is None else float(timeout))
        while True:
            if deadline - time.time() <= 0:
                return None
            head = self._read(2, deadline)
            if head is None:
                return None
            b1, b2 = head
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                ext = self._read(2, deadline)
                if ext is None:
                    return None
                length = struct.unpack("!H", ext)[0]
            elif length == 127:
                ext = self._read(8, deadline)
                if ext is None:
                    return None
                length = struct.unpack("!Q", ext)[0]
            if opcode >= 0x8 and length > 125:
                raise WebSocketError(f"控制帧长度非法: {length} > 125")
            mask_key = b""
            if masked:
                mask_key = self._read(4, deadline)
                if mask_key is None:
                    return None
            payload = b""
            if length:
                payload = self._read(length, deadline)
                if payload is None:
                    return None
            if masked:
                payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))

            if opcode == _OP_PING:
                self._send_raw(_encode_frame(_OP_PONG, payload))
                continue
            if opcode == _OP_PONG:
                continue
            if opcode == _OP_CLOSE:
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1000
                if code not in (1005, 1006):        # 1005/1006 不得回发
                    try:
                        self._send_raw(_encode_frame(_OP_CLOSE, struct.pack("!H", code)))
                    except Exception:
                        pass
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
                    self._frag_op = None
                    return data.decode("utf-8", "replace")
                continue
            raise WebSocketError(f"未知帧类型: {opcode}")

    def close(self) -> None:
        was_open = not self.closed
        self.closed = True
        try:
            if was_open and self.sock is not None:
                self.sock.sendall(_encode_frame(_OP_CLOSE, b""))
        except Exception:
            pass
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception:
                pass
        self.sock = None
        self._buf = bytearray()
        self._frag_buf = bytearray()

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

        need = max(1, int(expect.get("count") or 1))
        # 只给条数时不能靠 _matches 提前退出（它对纯 count 期望恒为 True），
        # 否则「等待 3 条」会在第 1 条就结束并误报通过
        matcher = {k: v for k, v in expect.items()
                   if k in ("contains", "regex", "json_path", "equals") and v not in (None, "")}
        deadline = time.time() + wait
        while len(result["messages"]) < need and time.time() < deadline:
            msg = client.recv(timeout=max(0.1, deadline - time.time()))
            if msg is None:
                break
            result["messages"].append(msg)
        got = len(result["messages"])
        if matcher:
            result["matched"] = got >= need and any(_matches(m, matcher) for m in result["messages"])
        else:
            result["matched"] = got >= need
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