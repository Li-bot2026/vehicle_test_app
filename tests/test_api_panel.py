"""
接口测试面板测试（离屏 Qt）
==========================
覆盖：请求定义往返（HTTP / WebSocket）、WS 字段持久化、协议切换时断言清理、
真实发送后 UI 更新与历史落库、集合含子集合、以及「存为用例步骤」写入用例库。
"""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QMessageBox

from core.api.store import ApiStore
from core.testcase.database import TestDatabase
from ui.panels.api_panel import ApiPanel

_app = QApplication.instance() or QApplication([])


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        payload = json.dumps({"code": 0, "data": {"token": "abc123",
                                                   "list": [1, 2, 3]}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture
def panel(tmp_path):
    db = TestDatabase(str(tmp_path / "cases.db"))
    p = ApiPanel(db=db, store=ApiStore(str(tmp_path / "api.db")))
    yield p
    db.close()


def _fill(panel, **overrides):
    panel._new_request()
    panel._name_input.setText(overrides.get("name", "搜索接口"))
    panel._url_input.setText(overrides.get("url", "http://{{host}}/api/search"))
    panel._method_combo.setCurrentText(overrides.get("method", "GET"))
    for key, value in (overrides.get("query") or {}).items():
        panel._params.add_row(key, value)
    for key, value in (overrides.get("headers") or {}).items():
        panel._headers.add_row(key, value)
    return panel._collect_defn()


def test_defn_roundtrip_http(panel):
    panel._store.create_environment("车机", {"host": "10.0.0.5"})
    defn = _fill(panel, query={"kw": "晴天"}, headers={"X-Trace": "1"})
    panel._current["collection_id"] = panel._store.create_collection("媒体中心")
    panel._add_assert({"type": "json", "path": "data.token", "op": "exists"})
    panel._add_extract("tk", {"from": "json", "path": "data.token"})
    assert panel._save_request() is True
    stored = panel._store.get_request(panel._current["id"])
    # _new_request 预置了 status==200，手动添加的断言排在后面
    assert stored["assertions"] == [{"type": "status", "op": "eq", "value": 200},
                                    {"type": "json", "path": "data.token",
                                     "op": "exists"}]
    assert stored["extract"] == {"tk": {"from": "json", "path": "data.token"}}
    assert stored["query"] == {"kw": "晴天"}
    assert stored["headers"] == {"X-Trace": "1"}

    again = ApiPanel(store=panel._store)
    again._load_defn(stored)
    assert again._name_input.text() == "搜索接口"
    assert again._url_input.text() == "http://{{host}}/api/search"
    assert again._extracts.rowCount() == 1
    # 未填路径的空断言行不会被写入定义
    assert all(a.get("path") for a in again._collect_defn()["assertions"]
               if a["type"] == "json")


def test_ws_definition_persisted(panel):
    panel._new_request()
    panel._name_input.setText("座舱推送")
    panel._url_input.setText("ws://{{host}}:9001/ws")
    panel._kind_combo.setCurrentIndex(1)
    panel._ws_messages.setPlainText('{"action":"ping"}\nhello')
    panel._ws_contains.setText("pong")
    panel._ws_count.setValue(2)
    # 协议切到 WS 后，默认的状态码断言应被换成 ws 断言
    assert [panel._value(panel._asserts, r, 0) for r in range(panel._asserts.rowCount())] == ["ws"]
    panel._current["collection_id"] = panel._store.create_collection("网关")
    panel._save_request()
    stored = panel._store.get_request(panel._current["id"])
    assert stored["kind"] == "ws"
    assert stored["messages"] == [{"action": "ping"}, "hello"]
    assert stored["expect"] == {"contains": "pong", "count": 2}


def test_switch_back_to_http_drops_ws_assertion(panel):
    _fill(panel)
    panel._kind_combo.setCurrentIndex(1)
    panel._kind_combo.setCurrentIndex(0)
    kinds = [panel._value(panel._asserts, r, 0) for r in range(panel._asserts.rowCount())]
    assert "ws" not in kinds


def test_tree_groups_requests(panel):
    cid = panel._store.create_collection("车辆中心")
    _fill(panel)
    panel._current["collection_id"] = cid
    panel._save_request()
    panel._load_tree()
    names = [panel._tree.topLevelItem(i).text(0) for i in range(panel._tree.topLevelItemCount())]
    assert "车辆中心" in names
    idx = names.index("车辆中心")
    assert panel._tree.topLevelItem(idx).childCount() >= 1


def test_collection_run_includes_subcollections(panel):
    parent = panel._store.create_collection("整车")
    child = panel._store.create_collection("车机子集", parent)
    for cid, name in ((parent, "父请求"), (child, "子请求")):
        panel._new_request()
        panel._name_input.setText(name)
        panel._url_input.setText("http://{{host}}/x")
        panel._current["collection_id"] = cid
        panel._current["id"] = ""
        panel._save_request()
    requests = panel._collection_requests(parent)
    assert {r["name"] for r in requests} >= {"父请求", "子请求"}


def test_send_updates_ui_and_history(panel, server):
    panel._new_request()
    panel._name_input.setText("健康检查")
    panel._url_input.setText(f"{server}/hello")
    panel._body_type.setCurrentText("none")
    panel._add_assert({"type": "json", "path": "data.token", "op": "eq", "value": "abc123"})
    panel._add_extract("tk", {"from": "json", "path": "data.token"})
    panel._send()
    panel._worker.wait(15000)
    _app.processEvents()

    assert "状态: 200" in panel._lbl_status.text()
    assert panel._lbl_assert.text().endswith("通过")
    assert "abc123" in panel._resp_body.toPlainText()
    assert panel._ctx.get("tk") == "abc123"
    assert "abc123" in panel._resp_vars.toPlainText()
    history = panel._store.list_history()
    assert history and history[0]["ok"] is True


def test_save_as_case_writes_step(panel, monkeypatch):
    from ui.panels import api_panel as mod

    monkeypatch.setattr(mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("接口用例", True)))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: None))
    _fill(panel, url="http://10.0.0.5/api/search", method="POST")
    panel._save_as_case()

    cases = panel._db.list_cases(category="接口测试")
    assert cases, "用例未写入用例库"
    case = panel._db.get_case(cases[0].case_id) if hasattr(panel._db, "get_case") else cases[0]
    step = case.steps[0]
    assert step.step_type.value == "api_request"
    assert step.params["url"] == "http://10.0.0.5/api/search"
    assert step.params["method"] == "POST"


def test_apply_curl_loads_editor(panel, monkeypatch):
    from ui.panels import api_panel as mod

    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: None))
    defn = panel._apply_curl(
        "curl -X POST 'http://127.0.0.1:8080/api/v1/login' "
        "-H 'Content-Type: application/json' -d '{\"u\":\"a\"}'")
    assert defn["method"] == "POST"
    assert defn["url"] == "http://127.0.0.1:8080/api/v1/login"
    assert defn["headers"]["Content-Type"] == "application/json"
    assert panel._method_combo.currentText() == "POST"
    assert panel._url_input.text() == defn["url"]
    assert panel._headers.to_dict()["Content-Type"] == "application/json"
    assert "u" in panel._body_input.toPlainText()
    assert panel._current.get("id", "") == ""      # 导入结果未保存

    bad = panel._apply_curl("")
    assert bad is None or bad.get("url", "") == ""


def test_env_dialog_edits_variables(panel, monkeypatch):
    from ui.panels import api_panel as mod

    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: None))
    dlg = mod._EnvDialog(panel._store)
    eid = panel._store.create_environment("测试环境", {"host": "1.2.3.4"})
    dlg._refresh_envs(keep=eid)
    assert dlg._current()["name"] == "测试环境"
    dlg._vars.load({"host": "9.9.9.9"})
    dlg._save()
    env = next(e for e in panel._store.list_environments() if e["id"] == eid)
    assert env["variables"]["host"] == "9.9.9.9"
    dlg._set_default()
    assert panel._store.default_environment()["id"] == eid
