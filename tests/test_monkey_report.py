"""
Monkey 日志与报告测试
=====================
覆盖：日志头尾内容、一次运行翻译成 TestSuite 的判定口径、执行记录入库后能被
报告页重新加载并导出 HTML、MonkeyWorker 边跑边写日志文件、面板结束回调落库。
"""

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtWidgets import QApplication

from core.testing.monkey import ActionType, MonkeyAction, MonkeyConfig, MonkeyStats
from core.testing.monkey_report import (
    build_monkey_suite, default_log_path, log_footer, log_header,
    stats_from_dict, weight_text, write_log,
)
from core.testcase.database import TestDatabase
from core.testcase.model import TestSuite

_app = QApplication.instance() or QApplication([])


def _stats(**kw) -> MonkeyStats:
    base = dict(total_actions=100, successful_actions=99, failed_actions=1,
                duration=60.0, event_counts={"点击": 60, "滑动": 40},
                stop_reason="completed")
    base.update(kw)
    return MonkeyStats(**base)


# ---------- 日志 ----------

def test_log_header_carries_the_setup():
    cfg = MonkeyConfig(package="com.x.media", seed=77, throttle_ms=150,
                       duration=120.0)
    text = "\n".join(log_header(cfg, "559890a8", time.time()))
    assert "559890a8" in text
    assert "com.x.media" in text
    assert "120 秒" in text and "150 ms" in text and "77" in text
    assert weight_text(cfg).split("/")[0] in text


def test_log_footer_lists_crash_and_stop_reason():
    st = _stats(crashes=1, crash_details=["FATAL EXCEPTION: main"],
                stop_reason="crash")
    text = "\n".join(log_footer(st))
    assert "[CRASH] FATAL EXCEPTION: main" in text
    assert "检测到 Crash 提前停止" in text
    assert "点击" in text and "60.0%" in text


def test_log_footer_without_findings():
    text = "\n".join(log_footer(_stats()))
    assert "--- Crash / ANR 明细 ---\n无" in text


def test_default_log_path_is_created_and_unique(tmp_path):
    a = default_log_path("559890a8", base_dir=str(tmp_path), when=time.time())
    b = default_log_path("559890a8", base_dir=str(tmp_path), when=time.time() + 3)
    assert a != b and os.path.dirname(a) == str(tmp_path / "monkey")
    write_log(a, ["hello"])
    assert open(a, encoding="utf-8").read().strip() == "hello"


# ---------- 套件构造 ----------

def test_clean_run_passes_all_checks():
    suite = build_monkey_suite(_stats(), MonkeyConfig(package="com.x.media"))
    assert suite.total_count == 3 and suite.failed_count == 0
    assert suite.name.startswith("Monkey 稳定性测试")
    assert suite.total_duration == pytest.approx(60.0)


def test_crash_fails_only_the_crash_check():
    st = _stats(crashes=2, crash_details=["FATAL EXCEPTION: main", "Fatal signal 11"])
    suite = build_monkey_suite(st, MonkeyConfig())
    by_name = {c.name: c for c in suite.test_cases}
    assert by_name["全程无 Crash"].status.value == "failed"
    assert "FATAL EXCEPTION" in by_name["全程无 Crash"].error_message
    assert by_name["全程无 ANR"].status.value == "passed"
    assert suite.failed_count == 1


def test_low_success_rate_fails_event_check():
    st = _stats(total_actions=100, successful_actions=70, failed_actions=30)
    suite = build_monkey_suite(st, MonkeyConfig())
    case = suite.test_cases[0]
    assert case.status.value == "failed"
    assert "低于门限" in case.error_message


def test_no_events_is_a_failure_not_a_pass():
    """跑出 0 个事件（设备没连上/启动即挂）不能被当成通过"""
    st = MonkeyStats(duration=1.0, stop_reason="manual")
    suite = build_monkey_suite(st, MonkeyConfig())
    assert suite.test_cases[0].status.value == "failed"
    assert "未产生任何事件" in suite.test_cases[0].error_message


def test_anr_details_and_log_attachment(tmp_path):
    log = tmp_path / "monkey.log"
    log.write_text("x", encoding="utf-8")
    st = _stats(anrs=1, anr_details=["ANR in com.x.media"])
    suite = build_monkey_suite(st, MonkeyConfig(), log_path=str(log))
    by_name = {c.name: c for c in suite.test_cases}
    assert by_name["全程无 ANR"].status.value == "failed"
    assert all(str(log) in c.attachments for c in suite.test_cases)
    # 不存在的日志文件不该塞进报告附件
    suite2 = build_monkey_suite(st, MonkeyConfig(), log_path=str(tmp_path / "no.log"))
    assert suite2.test_cases[0].attachments == []


def test_stats_from_dict_roundtrip():
    payload = {"total": 10, "success": 9, "failed": 1, "crashes": 1, "anrs": 0,
               "success_rate": 90.0, "duration": 5.0, "aps": 2.0,
               "event_counts": {"点击": 10}, "crash_details": ["boom"],
               "anr_details": [], "stop_reason": "crash"}
    st = stats_from_dict(payload)
    assert st.crash_details == ["boom"] and st.stop_reason == "crash"
    assert st.successful_actions == 9 and st.actions_per_second == 2.0


# ---------- 入库与导出 ----------

def test_record_survives_database_roundtrip(tmp_path):
    db = TestDatabase(str(tmp_path / "cases.db"))
    try:
        st = _stats(crashes=1, crash_details=["FATAL EXCEPTION: main"])
        suite = build_monkey_suite(st, MonkeyConfig(package="com.x.media"))
        rid = db.save_execution(suite, environment="559890a8", operator="Monkey")
        assert rid
        history = [r for r in db.get_execution_history() if r["record_id"] == rid]
        assert history and history[0]["total_count"] == 3
        assert history[0]["failed_count"] == 1
        reloaded = TestSuite.from_dict(__import__("json").loads(history[0]["record_data"]))
        assert reloaded.test_cases[1].steps[0].expected == "0 次"
        details = db.get_execution_details(rid)
        assert len(details) == 3
        assert any("FATAL EXCEPTION" in (d["error_message"] or "") for d in details)
    finally:
        db.close()


def test_html_report_contains_the_run(tmp_path):
    jinja2 = pytest.importorskip("jinja2")  # noqa: F841
    from core.reporting.generator import ReportGenerator

    st = _stats(crashes=1, crash_details=["FATAL EXCEPTION: com.x.media"])
    suite = build_monkey_suite(st, MonkeyConfig(package="com.x.media"),
                               device_id="559890a8")
    out = str(tmp_path / "monkey.html")
    gen = ReportGenerator(template_dir=str(tmp_path / "tpl"))
    path = gen.generate_html(suite, out)
    assert path and os.path.exists(path)
    html = open(path, encoding="utf-8").read()
    assert "Monkey 稳定性测试" in html
    assert "全程无 Crash" in html and "FATAL EXCEPTION" in html
    # 通过项也要看得见实测值（模板只在失败行显示「实际」）
    assert "99.0%（99/100）" in html


# ---------- 面板（离屏） ----------

@pytest.fixture
def panel(tmp_path):
    from ui.panels.monkey_panel import MonkeyPanel
    db = TestDatabase(str(tmp_path / "cases.db"))
    p = MonkeyPanel(db=db)
    p._tmp = tmp_path
    yield p
    db.close()


def test_worker_streams_events_into_the_log_file(tmp_path):
    from ui.panels.monkey_panel import MonkeyWorker
    cfg = MonkeyConfig(duration=1.0, throttle_ms=0, seed=5, max_events=8)
    path = str(tmp_path / "run.log")
    worker = MonkeyWorker(cfg, adb_device=None, log_path=path)
    collected = []
    worker.finished_signal.connect(lambda d: collected.append(d))
    worker.run()          # 同步跑，避免等待线程调度
    assert collected
    payload = collected[0]
    assert payload["total"] >= 1
    assert payload["log_path"] == path
    text = open(path, encoding="utf-8").read()
    assert "Monkey 随机压力测试日志" in text
    assert "#1 [点击]" in text or "#1 [" in text
    assert "--- 统计 ---" in text


def test_worker_without_log_path_still_finishes():
    from ui.panels.monkey_panel import MonkeyWorker
    worker = MonkeyWorker(MonkeyConfig(duration=0.2, throttle_ms=0, max_events=3),
                          log_path="")
    out = []
    worker.finished_signal.connect(lambda d: out.append(d))
    worker.run()
    assert out and out[0]["log_path"] == ""


def test_panel_persists_record_and_exposes_log(panel, monkeypatch):
    from ui.panels import monkey_panel as mp
    monkeypatch.setattr(mp.QMessageBox, "information", staticmethod(lambda *a, **k: None))
    log = panel._tmp / "panel.log"
    log.write_text("header\n#1 [点击] tap (1, 2)\n", encoding="utf-8")
    stats = {"total": 50, "success": 50, "failed": 0, "crashes": 0, "anrs": 0,
             "success_rate": 100.0, "duration": 30.0, "aps": 1.6,
             "event_counts": {ActionType.TAP.value: 50}, "crash_details": [],
             "anr_details": [], "stop_reason": "completed", "log_path": str(log)}
    panel._config = MonkeyConfig(package="com.x.media")
    panel._on_finished(stats)

    assert panel._last_record_id
    history = panel._db.get_execution_history(limit=5)
    assert any(r["record_id"] == panel._last_record_id for r in history)
    assert panel._btn_view_report.isEnabled()
    assert "已写入测试报告" in "\n".join(t for _, t in panel._log_entries)
    assert str(log) in panel._out_hint.text()


def test_panel_skips_report_when_unchecked(panel, monkeypatch):
    from ui.panels import monkey_panel as mp
    monkeypatch.setattr(mp.QMessageBox, "information", staticmethod(lambda *a, **k: None))
    panel._chk_report.setChecked(False)
    stats = {"total": 5, "success": 5, "failed": 0, "crashes": 0, "anrs": 0,
             "success_rate": 100.0, "duration": 1.0, "aps": 5.0,
             "event_counts": {}, "crash_details": [], "anr_details": [],
             "stop_reason": "completed", "log_path": ""}
    panel._on_finished(stats)
    assert panel._last_record_id is None
    assert panel._db.get_execution_history(limit=5) == []


def test_panel_without_db_disables_report_option(tmp_path):
    from ui.panels.monkey_panel import MonkeyPanel
    p = MonkeyPanel()
    assert not p._chk_report.isEnabled() and not p._chk_report.isChecked()
    p.set_db(TestDatabase(str(tmp_path / "c2.db")))
    assert p._chk_report.isEnabled()


def test_view_report_emits_record_id(panel, monkeypatch):
    from ui.panels import monkey_panel as mp
    monkeypatch.setattr(mp.QMessageBox, "information", staticmethod(lambda *a, **k: None))
    seen = []
    panel.report_requested.connect(seen.append)
    panel._on_finished({"total": 1, "success": 1, "failed": 0, "crashes": 0,
                        "anrs": 0, "success_rate": 100.0, "duration": 1.0,
                        "aps": 1.0, "event_counts": {}, "crash_details": [],
                        "anr_details": [], "stop_reason": "completed",
                        "log_path": ""})
    panel._on_view_report()
    assert seen == [panel._last_record_id]


def test_report_panel_focuses_the_monkey_record(panel, monkeypatch):
    """Monkey 结束后点「前往测试报告」应选中那条记录，且详情显示检查项名称而非 ID"""
    from ui.panels import monkey_panel as mp
    from ui.panels.report_panel import ReportPanel
    from core.reporting.generator import ReportGenerator

    monkeypatch.setattr(mp.QMessageBox, "open", lambda self: None)
    rp = ReportPanel(ReportGenerator(template_dir=str(panel._tmp / "tpl")), panel._db)
    stats = {"total": 20, "success": 20, "failed": 0, "crashes": 1, "anrs": 0,
             "success_rate": 100.0, "duration": 5.0, "aps": 4.0,
             "event_counts": {}, "crash_details": ["FATAL EXCEPTION: main"],
             "anr_details": [], "stop_reason": "crash", "log_path": ""}
    panel._config = MonkeyConfig(package="com.x.media")
    panel._on_finished(stats)
    assert panel._last_record_id
    assert rp.focus_record(panel._last_record_id) is True
    row = rp._history_table.currentRow()
    assert rp._history_table.item(row, 2).text().startswith("Monkey 稳定性测试")
    detail = rp._detail_text.toPlainText()
    assert "全程无 Crash" in detail and "FATAL EXCEPTION" in detail
    assert rp.focus_record(999999) is False
    rp.deleteLater()
