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

    assert panel._lbl_status.text() == "HTTP 200 OK"
    assert panel._lbl_assert.text() == "断言 2/2"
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


def test_tree_search_filter(panel):
    for cid_name, req_name in (("媒体中心", "搜索歌曲"), ("车辆中心", "查询内存")):
        cid = panel._store.create_collection(cid_name)
        _fill(panel, name=req_name)
        panel._current["collection_id"] = cid
        panel._save_request()
    panel._load_tree()
    assert all(not panel._tree.topLevelItem(i).isHidden()
               for i in range(panel._tree.topLevelItemCount()))
    panel._search.setText("内存")
    visible = [panel._tree.topLevelItem(i).text(0)
               for i in range(panel._tree.topLevelItemCount())
               if not panel._tree.topLevelItem(i).isHidden()]
    assert visible == ["车辆中心"]
    panel._search.setText("")
    assert all(not panel._tree.topLevelItem(i).isHidden()
               for i in range(panel._tree.topLevelItemCount()))


def test_human_size():
    from ui.panels.api_panel import ApiPanel as P

    assert P._human_size(512) == "512 B"
    assert P._human_size(2048) == "2.0 KB"
    assert P._human_size(3 * 1024 * 1024) == "3.0 MB"


def test_http_connection_error_renders_as_http(panel):
    """连接失败的 HTTP 请求不能被当成 WebSocket 结果渲染"""
    from core.api.runner import RunResult

    res = RunResult(name="不可达", kind="http", request={"url": "http://127.0.0.1:1/x"},
                    error="无法连接 127.0.0.1:1", ok=False)
    panel._render_result(res)
    assert panel._lbl_status.text() == "请求失败"
    assert "无法连接" in panel._resp_body.toPlainText()
    assert panel._resp_headers.toPlainText() == "（无响应头）"


def test_ws_failure_renders_as_ws(panel):
    from core.api.runner import RunResult

    res = RunResult(name="推送", kind="ws", request={"url": "ws://x"},
                    ws={"messages": [], "error": "握手失败 HTTP 404", "ms": 12.0},
                    error="握手失败 HTTP 404", ok=False)
    panel._render_result(res)
    assert panel._lbl_status.text() == "连接失败"
    assert "握手失败" in panel._resp_body.toPlainText()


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


def test_save_as_case_records_environment(panel, monkeypatch):
    """用例里要带上当前变量环境，否则执行时会退回默认环境、变量对不上"""
    from ui.panels import api_panel as mod

    panel._store.create_environment("车机台架", {"host": "10.0.0.9"})
    panel._load_envs()
    idx = next(i for i in range(panel._env_combo.count())
               if panel._env_combo.itemText(i) == "车机台架")
    panel._env_combo.setCurrentIndex(idx)
    monkeypatch.setattr(mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("环境用例", True)))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: None))
    _fill(panel, url="http://{{host}}/api/x")
    panel._save_as_case()
    case = panel._db.list_cases(category="接口测试")[0]
    assert case.steps[0].params["env"] == "车机台架"


def test_load_defn_resets_loading_flag(panel):
    """坏定义（timeout 不是数字）不能让 _loading 永久卡在 True"""
    panel._load_defn({"name": "坏", "url": "http://a", "timeout": "abc"})
    assert panel._loading is False
    # 复位后协议切换的断言清理逻辑仍然生效
    panel._kind_combo.setCurrentIndex(1)
    panel._kind_combo.setCurrentIndex(0)
    kinds = [panel._value(panel._asserts, r, 0) for r in range(panel._asserts.rowCount())]
    assert "ws" not in kinds


def test_selecting_collection_redirects_save_target(panel):
    cid = panel._store.create_collection("网关")
    panel._load_tree()
    for i in range(panel._tree.topLevelItemCount()):
        if panel._tree.topLevelItem(i).text(0) == "网关":
            panel._tree.setCurrentItem(panel._tree.topLevelItem(i))
            break
    panel._new_request()
    panel._name_input.setText("落在网关下")
    panel._url_input.setText("http://a/b")
    panel._save_request()
    assert [r["name"] for r in panel._store.list_requests(cid)] == ["落在网关下"]


def test_worker_finished_reenables_buttons(panel):
    panel._btn_send.setEnabled(False)
    panel._btn_run_collection.setEnabled(False)
    panel._on_worker_finished()
    assert panel._btn_send.isEnabled() and panel._btn_run_collection.isEnabled()


def test_last_result_marks_tree(panel):
    """集合树的「结果」列要能显示最近一次执行结果（此前一直是空列）"""
    from core.api.runner import RunResult
    cid = panel._store.create_collection("标记组")
    rid = panel._store.create_request(
        {"collection_id": cid, "name": "健康检查", "method": "GET", "url": "http://a/b"})
    panel._load_tree()

    def item():
        for i in range(panel._tree.topLevelItemCount()):
            top = panel._tree.topLevelItem(i)
            if top.text(0) == "标记组":
                return top.child(0)
        raise AssertionError("树里找不到刚建的请求")

    assert item().text(2) == ""
    panel._mark_tree_result(RunResult(name="健康检查", ok=True, status=200,
                                      request={"id": rid}))
    assert item().text(2) == "✔ 200"
    panel._mark_tree_result(RunResult(name="健康检查", kind="ws", ok=False,
                                      request={"id": rid}, ws={}))
    assert item().text(2) == "✘ 失败"
    # 刷新树（重新装载条目）后标记仍然保留
    panel._load_tree()
    assert item().text(2) == "✘ 失败"


def test_combo_popups_are_painted(panel):
    """可编辑下拉框的 popup 必须显式上色，否则 Windows 上是黑底深字"""
    for combo in (panel._method_combo, panel._kind_combo, panel._env_combo):
        sheet = combo.view().styleSheet()
        assert "background-color" in sheet, f"{combo.objectName() or combo} 的视图没上色"
        assert "#ffffff" in sheet
