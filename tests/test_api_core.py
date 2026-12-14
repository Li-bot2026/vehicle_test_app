"""接口测试核心层单元测试：变量 / HTTP 客户端 / 断言 / 存储 / 编排 / WebSocket"""
import base64
import hashlib
import json
import os
import socket
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from core.api.assertions import evaluate_assertions
from core.api.client import HttpRequestError, http_request, parse_curl
from core.api.runner import ApiRunner
from core.api.store import ApiStore
from core.api.vars import apply_extractors, json_path, render, unresolved_placeholders
from core.api.ws_client import WsClient, run_ws_script


# ============================================================
# 本地测试服务
# ============================================================

class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):        # 静默
        pass

    def _json(self, code, payload, extra_headers=None):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("X-Trace-Id", "trace-123")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", "/hello")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path.startswith("/missing"):
            self._json(404, {"error": "not found"})
            return
        if self.path.startswith("/boom"):
            self._json(500, {"code": 500, "msg": "internal"})
            return
        self._json(200, {"code": 0, "data": {"list": [{"id": 7}, {"id": 9}],
                                             "token": "tk-" + self.headers.get("Authorization", "")}})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            body = {"_raw": raw.decode("utf-8", "replace")}
        self._json(200, {"code": 0, "echo": body,
                         "auth": self.headers.get("Authorization", ""),
                         "ctype": self.headers.get("Content-Type", "")})

    do_PUT = do_POST
    do_DELETE = do_GET


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


# ============================================================
# 变量与 JSON 路径
# ============================================================

def test_render_recursive_and_object_injection():
    ctx = {"host": "10.0.0.1:8080", "obj": {"a": 1}, "n": 5}
    assert render("http://{{host}}/api", ctx) == "http://10.0.0.1:8080/api"
    assert render({"Authorization": "Bearer {{n}}"}, ctx) == {"Authorization": "Bearer 5"}
    # 整串占位符 → 注入原始对象
    assert render("{{obj}}", ctx) == {"a": 1}
    assert render(["{{host}}", "x"], ctx) == ["10.0.0.1:8080", "x"]


def test_render_keeps_unknown_and_reports():
    out = render({"url": "{{base}}/x?k={{missing}}"}, {"base": "http://a"})
    assert out["url"] == "http://a/x?k={{missing}}"
    assert unresolved_placeholders(out) == ["missing"]


def test_json_path_variants():
    data = {"data": {"list": [{"id": 7}], "x.y": "quoted"}, "n": 3}
    assert json_path(data, "data.list[0].id") == (True, 7)
    assert json_path(data, "$.n") == (True, 3)
    assert json_path(data, 'data["x.y"]') == (True, "quoted")
    assert json_path(data, "data.list[5].id") == (False, None)
    assert json_path(data, "nope.deep") == (False, None)
    assert json_path(data, "")[1] is data


def test_apply_extractors():
    class Resp:
        status, ms, size, text = 201, 12.34, 5, '{"a":{"b":9}}'

        def json(self):
            return {"a": {"b": 9}}

        def header(self, name):
            return {"x-trace": "T1"}.get(str(name).lower())

    got = apply_extractors({
        "b": {"from": "json", "path": "a.b"},
        "trace": {"from": "header", "name": "X-Trace"},
        "code": {"from": "status"},
        "ms": {"from": "time"},
        "shorthand": "a.b",
        "ip": {"from": "regex", "pattern": r"\d+"},
    }, Resp())
    assert got == {"b": 9, "trace": "T1", "code": 201, "ms": 12.3,
                   "shorthand": 9, "ip": "9"}


# ============================================================
# HTTP 客户端
# ============================================================

def test_http_get_and_json(server):
    resp = http_request("GET", server + "/hello", query={"a": 1, "b": ["x", "y"]})
    assert resp.status == 200 and resp.ok
    assert resp.json()["code"] == 0
    assert "a=1" in resp.url and "b=x" in resp.url
    assert resp.header("content-type").startswith("application/json")
    assert resp.header("X-TRACE-ID") == "trace-123"      # 大小写不敏感
    assert resp.ms > 0 and resp.size > 0


def test_http_error_status_is_response_not_exception(server):
    resp = http_request("GET", server + "/missing")
    assert resp.status == 404 and not resp.ok
    assert resp.json()["error"] == "not found"
    assert http_request("GET", server + "/boom").status == 500


def test_http_post_json_and_headers(server):
    resp = http_request("POST", server + "/hello",
                        headers={"Authorization": "Bearer tk"},
                        body={"k": "值"}, body_type="json")
    data = resp.json()
    assert data["echo"] == {"k": "值"}
    assert data["auth"] == "Bearer tk"
    assert "application/json" in data["ctype"]


def test_http_form_body(server):
    resp = http_request("POST", server + "/hello",
                        body={"u": "a", "p": "1"}, body_type="form")
    data = resp.json()
    assert "u=a" in data["echo"]["_raw"] and "p=1" in data["echo"]["_raw"]
    assert "x-www-form-urlencoded" in data["ctype"]


def test_http_redirect_control(server):
    followed = http_request("GET", server + "/redirect")
    assert followed.status == 200
    stopped = http_request("GET", server + "/redirect", follow_redirects=False)
    assert stopped.status == 302
    assert stopped.header("location") == "/hello"


def test_http_connection_error():
    with pytest.raises(HttpRequestError):
        http_request("GET", "http://127.0.0.1:1/nope", timeout=1.0)


def test_http_requires_url():
    with pytest.raises(HttpRequestError):
        http_request("GET", "")


def test_parse_curl():
    defn = parse_curl(
        "curl -X POST 'http://10.0.0.1/api' -H 'Content-Type: application/json' "
        "-H 'X-A: 1' -d '{\"a\":1}' -u user:pass --max-time 3 -k")
    assert defn["method"] == "POST"
    assert defn["url"] == "http://10.0.0.1/api"
    assert defn["headers"]["X-A"] == "1"
    assert defn["body"] == {"a": 1} and defn["body_type"] == "json"
    assert defn["auth"] == {"type": "basic", "user": "user", "pass": "pass"}
    assert defn["verify"] is False and defn["timeout"] == 3.0


# ============================================================
# 断言
# ============================================================

class _FakeResp:
    def __init__(self, status=200, ms=42.0, text='{"code":0,"data":{"id":7}}'):
        self.status, self.ms, self.text = status, ms, text
        self.size = len(text)
        self.error = ""
        self.ok = 200 <= status < 400

    def json(self):
        return json.loads(self.text)

    def header(self, name):
        return {"content-type": "application/json"}.get(str(name).lower())


def test_assertions_pass_and_fail():
    results = evaluate_assertions([
        {"type": "status", "op": "eq", "value": 200},
        {"type": "time", "op": "lt", "value": 1000},
        {"type": "json", "path": "data.id", "op": "eq", "value": 7},
        {"type": "header", "name": "Content-Type", "op": "contains", "value": "json"},
        {"type": "body", "op": "regex", "value": r'"code"\s*:\s*0'},
        "status==200",
        "code",
        "data.id==7",
        "time<1000",
    ], _FakeResp())
    assert all(r.passed for r in results), [r.message for r in results]

    bad = evaluate_assertions([{"type": "json", "path": "data.id", "op": "eq", "value": 8}],
                              _FakeResp())
    assert not bad[0].passed and "≠" in bad[0].message


def test_assertion_ops():
    resp = _FakeResp()
    cases = [
        ({"type": "json", "path": "data", "op": "type", "value": "dict"}, True),
        ({"type": "json", "path": "data.id", "op": "gt", "value": 6}, True),
        ({"type": "json", "path": "data.id", "op": "in", "value": [1, 7]}, True),
        ({"type": "json", "path": "data.id", "op": "not_exists"}, False),
        ({"type": "json", "path": "nope", "op": "not_exists"}, True),
        ({"type": "body", "op": "contains", "value": "code"}, True),
        ({"type": "body", "op": "not_contains", "value": "code"}, False),
        ({"type": "size", "op": "len_lt", "value": 1}, False),
        ({"type": "time", "op": "lte", "value": 42}, True),
        ({"type": "ok"}, True),
    ]
    for spec, expected in cases:
        got = evaluate_assertions([spec], resp)
        assert got and got[0].passed is expected, spec


def test_assertions_on_connection_error():
    class Broken:
        status, ms, size, text, error = 0, 0.0, 0, "", "无法连接"

        def json(self):
            return None

        def header(self, name):
            return None

    results = evaluate_assertions([{"type": "status", "op": "eq", "value": 200}], Broken())
    assert not results[0].passed and "请求未成功" in results[0].message


# ============================================================
# 存储
# ============================================================

@pytest.fixture()
def store(tmp_path):
    return ApiStore(str(tmp_path / "api_lab.db"))


def test_store_collection_cascade(store):
    parent = store.create_collection("车机服务")
    child = store.create_collection("媒体", parent)
    store.create_request({"collection_id": child, "name": "列表", "url": "http://a/b"})
    assert len(store.list_requests(child)) == 1
    store.delete_collection(parent)
    assert store.list_requests(child) == []
    assert [c["name"] for c in store.list_collections()] == []


def test_store_request_roundtrip(store):
    rid = store.create_request({
        "collection_id": "", "name": "登录", "method": "post", "url": "http://h/login",
        "headers": {"A": "1"}, "query": {"q": "1"}, "body": {"u": "a"},
        "body_type": "json", "auth": {"type": "bearer", "token": "t"},
        "assertions": [{"type": "status", "op": "eq", "value": 200}],
        "extract": {"tk": "data.token"}, "timeout": 3.5, "verify": False,
    })
    got = store.get_request(rid)
    assert got["method"] == "POST" and got["headers"] == {"A": "1"}
    assert got["body"] == '{"u": "a"}' and got["verify"] is False
    assert got["assertions"][0]["type"] == "status"
    assert got["extract"] == {"tk": "data.token"}
    assert abs(got["timeout"] - 3.5) < 1e-6

    store.update_request(rid, {"name": "登录2", "url": "http://h/v2/login",
                               "method": "GET", "headers": {}, "assertions": []})
    again = store.get_request(rid)
    assert again["name"] == "登录2" and again["url"] == "http://h/v2/login"
    assert again["method"] == "GET"
    store.delete_request(rid)
    assert store.get_request(rid) is None


def test_store_environments(store):
    envs = store.list_environments()
    assert envs and envs[0]["is_default"]
    eid = store.create_environment("台架", {"host": "192.168.1.5", "port": "8080"})
    store.update_environment(eid, is_default=True)
    default = store.default_environment()
    assert default["name"] == "台架" and default["variables"]["host"] == "192.168.1.5"
    store.delete_environment(eid)
    assert store.default_environment()["name"] != "台架"


def test_store_history_and_export(store):
    rid = store.create_request({"name": "健康检查", "url": "http://h/health"})
    for i in range(3):
        store.add_history({"request_id": rid, "name": "健康检查", "status": 200,
                           "ms": 10 + i, "size": 20, "ok": True, "assertions": []})
    hist = store.list_history(rid)
    assert len(hist) == 3 and hist[0]["ms"] >= hist[-1]["ms"]
    store.clear_history(rid)
    assert store.list_history(rid) == []

    payload = store.export_json()
    other = ApiStore(str(Path(store.db_path).with_name("other.db")))
    stats = other.import_json(payload)
    assert stats["requests"] >= 1
    assert other.list_requests() and other.list_environments()


def test_import_postman(store):
    collection = {
        "info": {"name": "车机接口"},
        "item": [
            {"name": "认证", "item": [
                {"name": "登录", "request": {
                    "method": "POST", "url": "http://h/login",
                    "header": [{"key": "Content-Type", "value": "application/json"}],
                    "body": {"mode": "raw", "raw": '{"u":"a"}'}}},
            ]},
            {"name": "状态", "request": {"method": "GET", "url": {"raw": "http://h/status"}}},
        ],
    }
    stats = store.import_postman(collection)
    assert stats["collections"] == 2 and stats["requests"] == 2
    names = {r["name"] for r in store.list_requests()}
    assert names == {"登录", "状态"}
    login = next(r for r in store.list_requests() if r["name"] == "登录")
    assert login["method"] == "POST" and login["body_type"] == "json"


# ============================================================
# 编排（环境 + 上下文传递）
# ============================================================

def test_runner_end_to_end_with_extraction(store, server):
    store.create_request({
        "name": "取 token", "method": "GET", "url": server + "/hello",
        "headers": {"Authorization": "Bearer seed"},
        "assertions": [{"type": "status", "op": "eq", "value": 200},
                       {"type": "json", "path": "code", "op": "eq", "value": 0}],
        "extract": {"token": "data.token", "trace": {"from": "header", "name": "X-Trace-Id"}},
    })
    saved = store.list_requests()[0]
    runner = ApiRunner(env={"host": "127.0.0.1"}, context={}, store=store, env_name="测试")
    first = runner.run(saved)
    assert first.ok, first.message()
    assert first.extracted["token"].startswith("tk-Bearer seed")
    assert first.extracted["trace"] == "trace-123"
    assert runner.context["token"] == first.extracted["token"]

    second = runner.run({"name": "带上下文", "method": "GET",
                         "url": server + "/hello",
                         "headers": {"Authorization": "{{token}}"},
                         "assertions": [{"type": "json", "path": "data.token",
                                         "op": "contains", "value": "tk-Bearer seed"}]})
    assert second.ok, second.message()


def test_runner_reports_failing_assertion(store):
    runner = ApiRunner(env={}, context={}, store=None)
    res = runner.run({"name": "坏请求", "method": "GET", "url": "http://127.0.0.1:1/x",
                      "timeout": 1.0, "assertions": [{"type": "status", "op": "eq", "value": 200}]},
                     record=False)
    assert not res.ok and "无法连接" in res.error
    assert all(not a.passed for a in res.assertions)


def test_runner_flags_unresolved_variables():
    runner = ApiRunner(env={}, context={}, store=None)
    res = runner.run({"name": "缺变量", "method": "GET", "url": "http://127.0.0.1:1/{{nope}}",
                      "timeout": 1.0}, record=False)
    assert "nope" in res.unresolved and not res.ok


# ============================================================
# WebSocket（最小服务端）
# ============================================================

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_server(sock, reply='{"type":"ack","value":42}'):
    conn, _ = sock.accept()
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            return
        data += chunk
    key = ""
    for line in data.decode("latin-1").split("\r\n"):
        if line.lower().startswith("sec-websocket-key:"):
            key = line.split(":", 1)[1].strip()
    accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
    conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                  f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n").encode())

    header = conn.recv(2)
    if len(header) < 2:
        conn.close()
        return
    length = header[1] & 0x7F
    mask = conn.recv(4)
    payload = conn.recv(length) if length else b""
    text = bytes(b ^ mask[i % 4] for i, b in enumerate(payload)).decode("utf-8")
    try:
        obj = json.loads(reply)
        obj["got"] = text
        reply = json.dumps(obj, ensure_ascii=False)
    except Exception:
        reply = f"{reply}|got:{text}"
    out = reply.encode("utf-8")
    conn.sendall(bytes([0x81, len(out)]) + out)
    time.sleep(0.05)
    conn.close()


@pytest.fixture()
def ws_url():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    thread = threading.Thread(target=_ws_server, args=(sock,), daemon=True)
    thread.start()
    yield f"ws://127.0.0.1:{sock.getsockname()[1]}/ws"
    sock.close()


def test_ws_client_handshake_and_echo(ws_url):
    client = WsClient(ws_url, timeout=3.0).connect()
    try:
        client.send_text("ping")
        got = client.recv(timeout=3.0)
        assert got and json.loads(got)["type"] == "ack"
        assert json.loads(got)["got"] == "ping"
    finally:
        client.close()


def test_ws_script_with_expect_and_extract(ws_url):
    out = run_ws_script(ws_url, messages=["hello"],
                        expect={"json_path": "type", "equals": "ack"}, timeout=3.0)
    assert out["ok"] and out["matched"] and len(out["messages"]) == 1
    assert out["ms"] > 0


def test_ws_script_reports_failure():
    out = run_ws_script("ws://127.0.0.1:1/ws", messages=["x"], timeout=1.0)
    assert not out["ok"] and "无法连接" in out["error"]


def test_ws_rejects_bad_scheme():
    with pytest.raises(Exception):
        WsClient("http://127.0.0.1:1/x", timeout=1.0).connect()


def test_runner_ws_definition(ws_url):
    runner = ApiRunner(env={}, context={}, store=None)
    res = runner.run({"kind": "ws", "name": "ACK", "url": ws_url,
                      "messages": ["go"], "expect": {"contains": "ack"},
                      "timeout": 3.0}, record=False)
    assert res.ok, res.message()
    assert res.kind == "ws" and res.size > 0


# ============================================================
# 执行引擎打通（StepType.API_REQUEST / API_WS）
# ============================================================

def _run_case(steps):
    from core.device.manager import DeviceManager
    from core.execution.engine import ExecutionEngine
    from core.execution.runner import TestRunner
    from core.testcase.model import TestCase, TestSuite

    dm = DeviceManager()
    engine = ExecutionEngine(dm)
    TestRunner(engine, dm)
    case = TestCase(case_id="API_CASE_" + uuid.uuid4().hex[:6], name="接口用例")
    case.steps = steps
    suite = TestSuite(name="接口打通")
    suite.add_case(case)
    engine.execute_batch(suite)
    for _ in range(200):
        if not engine.is_running:
            break
        time.sleep(0.05)
    return case


def test_engine_runs_api_request_step(server):
    from core.testcase.model import StepType, TestStatus, TestStep
    step = TestStep(step_type=StepType.API_REQUEST, description="健康检查", params={
        "method": "GET", "url": server + "/hello",
        "assertions": [{"type": "status", "op": "eq", "value": 200},
                       {"type": "json", "path": "code", "op": "eq", "value": 0}],
    })
    case = _run_case([step])
    assert case.status == TestStatus.PASSED, step.error_message
    assert "HTTP 200" in str(step.actual)


def test_engine_marks_failed_assertion(server):
    from core.testcase.model import StepType, TestStatus, TestStep
    step = TestStep(step_type=StepType.API_REQUEST, description="错误断言", params={
        "method": "GET", "url": server + "/missing",
        "assertions": [{"type": "status", "op": "eq", "value": 200}],
    })
    case = _run_case([step])
    assert case.status == TestStatus.FAILED
    assert "200" in step.error_message


def test_engine_passes_variables_between_steps(server):
    from core.testcase.model import StepType, TestStatus, TestStep
    s1 = TestStep(step_type=StepType.API_REQUEST, description="取变量", params={
        "method": "GET", "url": server + "/hello",
        "headers": {"Authorization": "Bearer abc"},
        "extract": {"tk": "data.token"},
    })
    s2 = TestStep(step_type=StepType.API_REQUEST, description="用变量", params={
        "method": "GET", "url": server + "/hello",
        "headers": {"Authorization": "{{tk}}"},
        "assertions": [{"type": "json", "path": "data.token",
                        "op": "contains", "value": "tk-tk-Bearer abc"}],
    })
    case = _run_case([s1, s2])
    assert case.status == TestStatus.PASSED, s2.error_message