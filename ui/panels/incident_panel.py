"""
问题诊断与一键修复面板
========================
把「掉帧监控」与「Logcat 日志」按时间戳对齐成统一问题时间线：
- 左侧：问题事件列表（时间 / 类型 / 严重度 / 标题）
- 右侧：根因解释 + 对齐证据（掉帧区间 + 同窗口日志）+ 解决方案 + 一键修复

一键修复会先弹出确认框列出将执行的 ADB 动作与风险，确认后后台执行并回显结果。
"""

import time
from pathlib import Path
from typing import List, Optional

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGroupBox, QLabel, QDoubleSpinBox,
    QPushButton, QPlainTextEdit, QListWidget, QListWidgetItem, QSplitter,
    QMessageBox, QFrame, QScrollArea, QDialog, QLineEdit, QComboBox,
    QGridLayout, QDialogButtonBox,
)
from PyQt6.QtCore import Qt, QTimer, QThread, pyqtSignal
from PyQt6.QtGui import QFont, QColor, QPixmap

from loguru import logger

from core.analysis.incident import (
    Incident, Remedy, align_incidents, one_click_plan, execute_plan, execute_remedy,
)
from core.analysis.defect import capture_evidence, submit_defect
from core.analysis.closure import (
    ClosureRecord, verify_remediation, load_records, save_record, get_record,
    render_closure_report,
)
from core.analysis.incident import log_ts_to_epoch
from config.settings import ConfigManager
from ui.styles.theme import Tokens as T


class _FixWorker(QThread):
    finished = pyqtSignal(list)

    def __init__(self, device, plan: List[Remedy], package: str, parent=None):
        super().__init__(parent)
        self._device = device
        self._plan = plan
        self._package = package

    def run(self):
        try:
            self.finished.emit(execute_plan(self._device, self._plan, self._package))
        except Exception as e:  # pragma: no cover
            logger.debug(f"一键修复执行异常: {e}")
            self.finished.emit([{"cmd": "-", "ok": False, "out": str(e),
                                 "remedy": "执行异常"}])


class _CaptureWorker(QThread):
    finished = pyqtSignal(object)

    def __init__(self, device, incident, out_dir, parent=None):
        super().__init__(parent)
        self._device = device
        self._incident = incident
        self._out_dir = out_dir

    def run(self):
        try:
            self.finished.emit(capture_evidence(self._device, self._incident, self._out_dir))
        except Exception as e:  # pragma: no cover
            logger.debug(f"证据采集异常: {e}")
            self.finished.emit(None)


class _SubmitWorker(QThread):
    finished = pyqtSignal(dict)

    def __init__(self, bundle, cfg, parent=None):
        super().__init__(parent)
        self._bundle = bundle
        self._cfg = cfg

    def run(self):
        try:
            self.finished.emit(submit_defect(self._bundle, self._cfg))
        except Exception as e:  # pragma: no cover
            self.finished.emit({"ok": False, "url": "", "key": "",
                                "message": f"提交异常: {e}"})


class _DefectConfigDialog(QDialog):
    """缺陷平台配置"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("缺陷管理平台配置")
        self.setMinimumWidth(460)
        cfg = ConfigManager().config.defect
        grid = QGridLayout(self)
        grid.setSpacing(8)
        self._platform = QComboBox()
        for key, label in [("github", "GitHub Issues"), ("jira", "Jira"),
                           ("zentao", "禅道 ZenTao"), ("webhook", "通用 Webhook")]:
            self._platform.addItem(label, key)
        idx = self._platform.findData(cfg.platform)
        self._platform.setCurrentIndex(max(0, idx))
        self._base_url = QLineEdit(cfg.base_url)
        self._token = QLineEdit(cfg.token)
        self._token.setEchoMode(QLineEdit.EchoMode.Password)
        self._owner = QLineEdit(cfg.owner)
        self._project = QLineEdit(cfg.project)
        self._username = QLineEdit(cfg.username)
        self._issue_type = QLineEdit(cfg.issue_type)
        self._branch = QLineEdit(cfg.branch)
        rows = [("平台", self._platform), ("Base URL", self._base_url),
                ("令牌 / PAT", self._token), ("Owner(github)", self._owner),
                ("项目/仓库/产品ID", self._project), ("账号(jira)", self._username),
                ("问题类型(jira)", self._issue_type), ("分支(github)", self._branch)]
        for r, (label, w) in enumerate(rows):
            grid.addWidget(QLabel(label), r, 0)
            grid.addWidget(w, r, 1)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        grid.addWidget(btns, len(rows), 0, 1, 2)

    def apply(self):
        cfg = ConfigManager().config.defect
        cfg.platform = self._platform.currentData()
        cfg.base_url = self._base_url.text().strip()
        cfg.token = self._token.text().strip()
        cfg.owner = self._owner.text().strip()
        cfg.project = self._project.text().strip()
        cfg.username = self._username.text().strip()
        cfg.issue_type = self._issue_type.text().strip() or "Bug"
        cfg.branch = self._branch.text().strip() or "main"
        ConfigManager().save()


class IncidentPanel(QWidget):
    """问题时间线对齐 + 解决方案 + 一键修复"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._adb_device = None
        self._frame_panel = None
        self._logcat_panel = None
        self._incidents: List[Incident] = []
        self._selected_key = None
        self._worker: Optional[_FixWorker] = None
        self._capture_worker: Optional[_CaptureWorker] = None
        self._submit_worker: Optional[_SubmitWorker] = None
        self._signature = None
        self._incident_cache = {}
        self._fix_incident = None
        self._fix_key = ""
        self._init_ui()
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(1000)
        self._poll_timer.timeout.connect(self._poll)
        self._poll_timer.start()

    # ---------- 来源 / 设备 ----------

    def set_sources(self, frame_panel, logcat_panel):
        self._frame_panel = frame_panel
        self._logcat_panel = logcat_panel

    def set_adb_device(self, device):
        self._adb_device = device
        if device is not None:
            self._device_label.setText(device.device_id)
            self._device_label.setStyleSheet(
                f"color: {T.SUCCESS}; font-weight: bold; background: transparent;")
        else:
            self._device_label.setText("未连接")
            self._device_label.setStyleSheet(
                f"color: {T.TEXT_TERTIARY}; background: transparent;")
            self._incidents = []
            self._signature = None
            self._list.clear()
            self._clear_detail()
        self._update_fix_enabled()

    # ---------- UI ----------

    def _init_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(QLabel("关联窗口:"))
        self._window_spin = QDoubleSpinBox()
        self._window_spin.setRange(0.5, 10.0)
        self._window_spin.setSingleStep(0.5)
        self._window_spin.setValue(2.0)
        self._window_spin.setSuffix(" s")
        self._window_spin.setFixedWidth(90)
        self._window_spin.setToolTip("掉帧区间前后该秒数内的日志视为同一问题")
        self._window_spin.valueChanged.connect(self._force_refresh)
        top.addWidget(self._window_spin)
        self._refresh_btn = QPushButton("立即对齐")
        self._refresh_btn.clicked.connect(self._force_refresh)
        top.addWidget(self._refresh_btn)
        self._config_btn = QPushButton("平台配置")
        self._config_btn.clicked.connect(self._open_config)
        top.addWidget(self._config_btn)
        self._device_label = QLabel("未连接")
        self._device_label.setStyleSheet(f"color: {T.TEXT_TERTIARY};")
        top.addWidget(self._device_label)
        top.addStretch()
        self._status_label = QLabel("就绪：连接设备并开启掉帧监控 / Logcat 后自动对齐")
        self._status_label.setStyleSheet(f"color: {T.TEXT_SECONDARY}; background: transparent;")
        top.addWidget(self._status_label)
        layout.addLayout(top)

        split = QSplitter(Qt.Orientation.Horizontal)
        # 左：时间线
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.addWidget(QLabel("问题时间线（按时间对齐）"))
        self._list = QListWidget()
        self._list.setFont(QFont("Consolas", 9))
        self._list.currentRowChanged.connect(self._on_select)
        ll.addWidget(self._list)
        split.addWidget(left)
        # 右：详情
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(8)
        self._title_label = QLabel("未选择问题")
        self._title_label.setStyleSheet(
            f"color: {T.TEXT_PRIMARY}; font-weight: bold; font-size: 11pt; background: transparent;")
        self._title_label.setWordWrap(True)
        rl.addWidget(self._title_label)
        self._meta_label = QLabel("")
        self._meta_label.setStyleSheet(f"color: {T.TEXT_SECONDARY}; background: transparent;")
        rl.addWidget(self._meta_label)

        cause_group = QGroupBox("根因解释")
        cl = QVBoxLayout(cause_group)
        self._cause_view = QPlainTextEdit()
        self._cause_view.setReadOnly(True)
        self._cause_view.setMaximumHeight(90)
        cl.addWidget(self._cause_view)
        rl.addWidget(cause_group)

        ev_group = QGroupBox("对齐证据（掉帧区间 + 同窗口日志）")
        el = QVBoxLayout(ev_group)
        self._evidence_view = QPlainTextEdit()
        self._evidence_view.setReadOnly(True)
        self._evidence_view.setFont(QFont("Consolas", 9))
        self._evidence_view.setMaximumHeight(150)
        el.addWidget(self._evidence_view)
        rl.addWidget(ev_group)

        fix_group = QGroupBox("解决方案 / 一键修复 / 提交缺陷")
        fl = QVBoxLayout(fix_group)
        fix_row = QHBoxLayout()
        fix_row.setSpacing(8)
        self._oneclick_btn = QPushButton("⚡ 一键修复（执行推荐动作链）")
        self._oneclick_btn.setEnabled(False)
        self._oneclick_btn.clicked.connect(self._one_click)
        fix_row.addWidget(self._oneclick_btn, 1)
        self._submit_btn = QPushButton("📤 提交缺陷（证据链+描述）")
        self._submit_btn.setEnabled(False)
        self._submit_btn.clicked.connect(self._submit_defect)
        fix_row.addWidget(self._submit_btn, 1)
        fl.addLayout(fix_row)
        closure_row = QHBoxLayout()
        closure_row.setSpacing(8)
        self._verify_btn = QPushButton("🔁 闭环验证（复测确认）")
        self._verify_btn.setEnabled(False)
        self._verify_btn.clicked.connect(self._manual_verify)
        closure_row.addWidget(self._verify_btn)
        self._records_btn = QPushButton("闭环记录")
        self._records_btn.clicked.connect(self._show_records)
        closure_row.addWidget(self._records_btn)
        self._export_closure_btn = QPushButton("导出闭环报告")
        self._export_closure_btn.clicked.connect(self._export_closure)
        closure_row.addWidget(self._export_closure_btn)
        closure_row.addStretch()
        fl.addLayout(closure_row)
        self._remedy_box = QVBoxLayout()
        self._remedy_box.setSpacing(6)
        fl.addLayout(self._remedy_box)
        rl.addWidget(fix_group)

        res_group = QGroupBox("执行结果")
        sl = QVBoxLayout(res_group)
        self._result_view = QPlainTextEdit()
        self._result_view.setReadOnly(True)
        self._result_view.setFont(QFont("Consolas", 9))
        self._result_view.setMaximumHeight(120)
        sl.addWidget(self._result_view)
        rl.addWidget(res_group)
        rl.addStretch()
        split.addWidget(right)
        split.setSizes([340, 700])
        layout.addWidget(split, 1)

        scroll.setWidget(content)
        outer.addWidget(scroll)

    def _clear_detail(self):
        self._title_label.setText("未选择问题")
        self._meta_label.setText("")
        self._cause_view.clear()
        self._evidence_view.clear()
        self._result_view.clear()
        self._clear_remedy_rows()
        self._update_fix_enabled()

    def _clear_remedy_rows(self):
        while self._remedy_box.count():
            item = self._remedy_box.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    # ---------- 轮询对齐 ----------

    def _force_refresh(self):
        self._signature = None
        self._poll()

    def _snapshots(self):
        frames = []
        entries = []
        if self._frame_panel is not None and getattr(self._frame_panel, "_monitor", None):
            frames = self._frame_panel._monitor.snapshot()
        if self._logcat_panel is not None and getattr(self._logcat_panel, "_monitor", None):
            entries = self._logcat_panel._monitor.snapshot()
        return frames, entries

    def _poll(self):
        frames, entries = self._snapshots()
        if not frames and not entries:
            return
        incidents = align_incidents(frames, entries, window=self._window_spin.value())
        self._incident_cache = {
            ClosureRecord.make_key(i.wall_time, i.kind): i for i in incidents}
        sig = tuple((round(i.wall_time, 3), i.kind, i.title) for i in incidents)
        if sig == self._signature:
            return
        self._signature = sig
        self._incidents = incidents
        self._rebuild_list()
        self._status_label.setText(
            f"对齐到 {len(incidents)} 个问题（掉帧 {sum(1 for i in incidents if i.frame)} / "
            f"日志 {sum(1 for i in incidents if i.kind == 'log')}）")

    def _rebuild_list(self):
        self._list.blockSignals(True)
        self._list.clear()
        for inc in self._incidents:
            color = T.DANGER if inc.severity == "critical" else T.WARNING
            short = inc.title if len(inc.title) <= 20 else inc.title[:19] + "…"
            item = QListWidgetItem(
                f"{inc.time_label} [{inc.kind_label}] {short}")
            item.setForeground(QColor(color))
            item.setData(Qt.ItemDataRole.UserRole, inc.id)
            item.setToolTip(inc.title)
            self._list.addItem(item)
        self._list.blockSignals(False)
        # 恢复选择
        row = -1
        if self._selected_key is not None:
            for r, inc in enumerate(self._incidents):
                if (round(inc.wall_time, 3), inc.kind) == self._selected_key:
                    row = r
                    break
        if row < 0 and self._incidents:
            row = len(self._incidents) - 1
        if row >= 0:
            self._list.setCurrentRow(row)
        else:
            self._clear_detail()

    def _current(self) -> Optional[Incident]:
        row = self._list.currentRow()
        if 0 <= row < len(self._incidents):
            return self._incidents[row]
        return None

    def _on_select(self, row: int):
        inc = self._current()
        if inc is None:
            self._clear_detail()
            return
        self._selected_key = (round(inc.wall_time, 3), inc.kind)
        sev = "严重" if inc.severity == "critical" else "警告"
        self._title_label.setText(f"{inc.time_label}  {inc.title}")
        self._meta_label.setText(
            f"类型：{inc.kind_label}    严重度：{sev}    包名：{inc.package or '未知'}")
        self._cause_view.setPlainText(inc.diagnosis or "（无细分根因，见对齐证据）")
        self._evidence_view.setPlainText(self._format_evidence(inc))
        self._result_view.clear()
        self._rebuild_remedy_rows(inc)
        self._update_fix_enabled()

    def _format_evidence(self, inc: Incident) -> str:
        lines = []
        if inc.frame is not None:
            s = inc.frame
            lines.append(
                f"[掉帧] {time.strftime('%H:%M:%S', time.localtime(s.wall_time))} "
                f"FPS {s.fps:.1f} 帧 {s.frames} 掉帧 {s.janky} ({s.janky_percent:.1f}%) "
                f"P95 {s.p95}ms  {s.note}")
        for i in inc.issues:
            lines.append(f"[{i.kind_label}] {i.timestamp} {i.tag} {i.summary}")
            for ln in i.lines[:6]:
                lines.append(f"    {ln}")
        for e in inc.evidence:
            lines.append(f"[日志] {e.timestamp} {e.level}/{e.tag} {e.message.splitlines()[0] if e.message else ''}")
        return "\n".join(lines) or "（无对齐证据）"

    def _rebuild_remedy_rows(self, inc: Incident):
        self._clear_remedy_rows()
        for r in inc.remedies:
            row = QWidget()
            hl = QHBoxLayout(row)
            hl.setContentsMargins(0, 0, 0, 0)
            hl.setSpacing(6)
            txt = QLabel(f"{r.label}（{r.risk}）：{r.description}")
            txt.setWordWrap(True)
            txt.setStyleSheet(f"color: {T.TEXT_SECONDARY}; background: transparent;")
            hl.addWidget(txt, 1)
            btn = QPushButton("执行")
            btn.setFixedWidth(60)
            btn.clicked.connect(lambda _=False, rem=r: self._run_single(rem))
            hl.addWidget(btn)
            self._remedy_box.addWidget(row)

    # ---------- 修复 ----------

    def _update_fix_enabled(self):
        busy = self._worker is not None and self._worker.isRunning()
        has = self._current() is not None and self._adb_device is not None
        self._oneclick_btn.setEnabled(has and not busy)
        submitting = ((self._capture_worker is not None and self._capture_worker.isRunning())
                      or (self._submit_worker is not None and self._submit_worker.isRunning()))
        self._submit_btn.setEnabled(has and not submitting)
        self._verify_btn.setEnabled(has and not busy and not submitting)

    def _confirm(self, plan: List[Remedy], title: str) -> bool:
        detail = "\n".join(
            f"· {r.label}［{r.risk}］\n    " + "\n    ".join(r.commands)
            for r in plan)
        msg = QMessageBox(self)
        msg.setWindowTitle(title)
        msg.setText(f"将对设备执行以下 {len(plan)} 项动作，是否继续？")
        msg.setDetailedText(detail)
        msg.setIcon(QMessageBox.Icon.Question)
        msg.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        msg.setDefaultButton(QMessageBox.StandardButton.No)
        return msg.exec() == QMessageBox.StandardButton.Yes

    def _run_single(self, remedy: Remedy):
        inc = self._current()
        if inc is None or self._adb_device is None:
            return
        if not self._confirm([remedy], f"执行：{remedy.label}"):
            return
        self._start_worker([remedy], inc.package)

    def _one_click(self):
        inc = self._current()
        if inc is None or self._adb_device is None:
            return
        plan = one_click_plan(inc)
        if not plan:
            QMessageBox.information(self, "提示", "该问题没有可执行的安全修复动作")
            return
        if not self._confirm(plan, "一键修复"):
            return
        self._start_worker(plan, inc.package)

    def _start_worker(self, plan: List[Remedy], package: str):
        self._fix_incident = self._current()
        self._result_view.setPlainText("执行中…\n" + "\n".join(
            f"[{r.label}] " + "; ".join(r.commands) for r in plan))
        self._worker = _FixWorker(self._adb_device, plan, package, self)
        self._worker.finished.connect(self._on_fix_done)
        self._worker.start()
        self._update_fix_enabled()

    def _on_fix_done(self, results: list):
        ok = sum(1 for r in results if r.get("ok"))
        lines = [f"完成：{ok}/{len(results)} 条命令成功"]
        for r in results:
            flag = "OK " if r.get("ok") else "FAIL"
            lines.append(f"[{flag}] ({r.get('remedy', '')}) {r.get('cmd', '')}")
            if r.get("out"):
                lines.append(f"       {r['out']}")
        self._result_view.setPlainText("\n".join(lines))
        self._status_label.setText(f"修复执行完成：{ok}/{len(results)} 成功")
        self._worker = None
        self._update_fix_enabled()
        # 闭环：归档修复动作，稍后自动复测确认
        inc = self._fix_incident
        if inc is not None:
            key = ClosureRecord.make_key(inc.wall_time, inc.kind)
            rec = ClosureRecord(
                key=key, wall_time=inc.wall_time, kind=inc.kind, title=inc.title,
                severity=inc.severity, package=inc.package, status="remediated",
                remedies=[r.get("remedy", "") for r in results], fix_time=time.time())
            save_record(rec)
            self._fix_key = key
            QTimer.singleShot(3000, lambda k=key: self._reverify(k))

    # ---------- 缺陷提交 ----------

    def _open_config(self):
        dlg = _DefectConfigDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            dlg.apply()
            cfg = ConfigManager().config.defect
            self._status_label.setText(f"缺陷平台已配置：{cfg.platform}")

    def _submit_defect(self):
        inc = self._current()
        if inc is None or self._adb_device is None:
            return
        self._status_label.setText("正在采集证据链（截屏/环境/日志）…")
        self._capture_worker = _CaptureWorker(
            self._adb_device, inc, "reports/incidents", self)
        self._capture_worker.finished.connect(self._on_captured)
        self._capture_worker.start()
        self._update_fix_enabled()

    def _on_captured(self, bundle):
        self._capture_worker = None
        self._update_fix_enabled()
        if bundle is None:
            QMessageBox.warning(self, "提交缺陷", "证据采集失败，请检查设备连接")
            return
        cfg = ConfigManager().config.defect
        dlg = QDialog(self)
        dlg.setWindowTitle("提交缺陷预览")
        dlg.setMinimumSize(640, 560)
        vl = QVBoxLayout(dlg)
        vl.addWidget(QLabel(
            f"平台：{cfg.platform}    目标：{cfg.owner + '/' if cfg.owner else ''}"
            f"{cfg.project or cfg.base_url or '（未配置）'}"))
        if bundle.screenshot_path:
            pix = QPixmap(bundle.screenshot_path)
            if not pix.isNull():
                lbl = QLabel()
                lbl.setPixmap(pix.scaledToWidth(300, Qt.TransformationMode.SmoothTransformation))
                lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                vl.addWidget(lbl)
        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.setPlainText(bundle.description)
        vl.addWidget(view, 1)
        vl.addWidget(QLabel(f"证据目录：{bundle.report_path}"))
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("确认提交")
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        vl.addWidget(btns)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            self._status_label.setText("已取消提交（证据已保存到本地）")
            return
        self._status_label.setText("正在提交到缺陷平台…")
        self._submit_worker = _SubmitWorker(bundle, cfg, self)
        self._submit_worker.finished.connect(self._on_submitted)
        self._submit_worker.start()
        self._update_fix_enabled()

    def _on_submitted(self, result: dict):
        self._submit_worker = None
        ok = result.get("ok")
        lines = ["提交成功" if ok else "提交失败",
                 f"平台返回：{result.get('message', '')}"]
        if result.get("key"):
            lines.append(f"缺陷编号：{result['key']}")
        if result.get("url"):
            lines.append(f"链接：{result['url']}")
        self._result_view.setPlainText("\n".join(lines))
        self._status_label.setText(
            f"缺陷提交{'成功' if ok else '失败'}：{result.get('message', '')}")
        self._update_fix_enabled()
        # 闭环：把缺陷链接归档；若已复测缓解则标记 closed
        if ok:
            inc = self._current()
            key = self._fix_key or (ClosureRecord.make_key(inc.wall_time, inc.kind)
                                   if inc else "")
            d = get_record(key)
            if d:
                rec = ClosureRecord(**d)
                rec.defect_url = result.get("url", "")
                rec.defect_key = result.get("key", "")
                if (rec.verification or {}).get("verdict") == "已缓解":
                    rec.status = "closed"
                save_record(rec)

    # ---------- 闭环验证 ----------

    def _reverify(self, key: str):
        d = get_record(key)
        inc = self._incident_cache.get(key)
        if d is None or inc is None:
            return
        fix_time = d.get("fix_time", 0.0)
        frames, entries = self._snapshots()
        post_frames = [s for s in frames if s.wall_time > fix_time]
        post_entries = [e for e in entries
                        if (log_ts_to_epoch(e.timestamp) or 0.0) > fix_time]
        v = verify_remediation(inc, post_frames, post_entries)
        rec = ClosureRecord(**d)
        rec.verification = v
        if v["verdict"] in ("已缓解", "部分缓解"):
            rec.status = "verified"
        save_record(rec)
        self._result_view.appendPlainText(
            f"\n[闭环复测] {v['verdict']}：{v['note']}")
        self._status_label.setText(f"闭环复测：{v['verdict']}")

    def _manual_verify(self):
        inc = self._current()
        if inc is None:
            return
        key = ClosureRecord.make_key(inc.wall_time, inc.kind)
        d = get_record(key)
        if d is None:
            rec = ClosureRecord(key=key, wall_time=inc.wall_time, kind=inc.kind,
                                title=inc.title, severity=inc.severity,
                                package=inc.package, status="open",
                                fix_time=inc.wall_time)
            save_record(rec)
        self._reverify(key)

    def _show_records(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("闭环验证记录")
        dlg.setMinimumSize(640, 480)
        vl = QVBoxLayout(dlg)
        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.setPlainText(render_closure_report(load_records()))
        vl.addWidget(view)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        btns.rejected.connect(dlg.reject)
        btns.accepted.connect(dlg.accept)
        vl.addWidget(btns)
        dlg.exec()

    def _export_closure(self):
        from PyQt6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getSaveFileName(
            self, "导出闭环报告", "closure_report.md", "Markdown (*.md)")
        if not path:
            return
        try:
            Path(path).write_text(render_closure_report(load_records()), encoding="utf-8")
            self._status_label.setText(f"闭环报告已导出：{path}")
        except Exception as e:
            QMessageBox.warning(self, "导出失败", str(e))