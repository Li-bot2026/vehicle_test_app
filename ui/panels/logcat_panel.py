"""
Logcat 日志面板
================
实时抓取车机 adb logcat，结构化展示与过滤，自动检测崩溃 / ANR / Native /
内存溢出等问题，给出离线规则解释，并可选调用 AI 做根因分析。

布局：
- 顶部：设备 + 抓取控制（开始/停止/清空设备/导入/导出）
- 过滤行：级别 / 关键字 / 包名 / 仅错误 / 自动滚动
- 指标卡片：总行数 / Error / Warn / 问题数
- 主区分栏：左侧实时日志 | 右侧问题列表 + 详情 + AI 分析
"""

import html
from typing import List, Optional

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGroupBox, QLabel, QSpinBox,
    QPushButton, QPlainTextEdit, QComboBox, QCheckBox, QFrame, QSplitter,
    QListWidget, QListWidgetItem, QLineEdit, QFileDialog, QMessageBox,
)
from PyQt6.QtCore import Qt, QTimer, QThread, pyqtSignal
from PyQt6.QtGui import QFont, QColor

from loguru import logger

from core.device.logcat import (
    LogcatMonitor, LogEntry, LogIssue, parse_logcat, detect_issues, LEVEL_ORDER,
)
from core.ai.logcat_analyzer import analyze_logcat, format_report
from ui.styles.theme import Tokens as T


_LEVEL_COLOR = {
    "V": T.TEXT_TERTIARY, "D": T.TEXT_TERTIARY, "I": T.TEXT_SECONDARY,
    "W": T.WARNING, "E": T.DANGER, "F": T.DANGER,
}


class _AnalysisWorker(QThread):
    """后台 AI 分析，避免阻塞 UI"""
    done = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, client, issues, entries, parent=None):
        super().__init__(parent)
        self._client = client
        self._issues = issues
        self._entries = entries

    def run(self):
        try:
            result = analyze_logcat(self._client, self._issues, self._entries)
            self.done.emit(result)
        except Exception as e:
            self.failed.emit(str(e))


class LogcatPanel(QWidget):
    """Logcat 日志抓取与错误分析面板"""

    def __init__(self, ai_client=None, parent=None):
        super().__init__(parent)
        self._ai_client = ai_client
        self._adb_device = None
        self._monitor: Optional[LogcatMonitor] = None
        self._all: List[LogEntry] = []
        self._last_seq = -1
        self._issues: List[LogIssue] = []
        self._analysis: Optional[dict] = None
        self._worker: Optional[_AnalysisWorker] = None

        self._init_ui()

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(400)
        self._poll_timer.timeout.connect(self._poll)

    # ---------- 设备 ----------

    def set_adb_device(self, device):
        was_running = self._monitor.running if self._monitor else False
        if was_running:
            self._stop_capture()
        self._adb_device = device
        self._monitor = LogcatMonitor(device, buffer_size=self._buffer_spin.value())
        self._all.clear()
        self._last_seq = -1
        self._issues = []
        self._analysis = None
        self._log_view.clear()
        self._issue_list.clear()
        self._refresh_issue_header()
        if device is not None:
            self._device_label.setText(device.device_id)
            self._device_label.setStyleSheet(
                f"color: {T.SUCCESS}; font-weight: bold; background: transparent;")
            self._start_btn.setEnabled(True)
            self._clear_dev_btn.setEnabled(True)
        else:
            self._device_label.setText("未连接")
            self._device_label.setStyleSheet(
                f"color: {T.TEXT_TERTIARY}; background: transparent;")
            self._start_btn.setEnabled(False)
            self._clear_dev_btn.setEnabled(False)

    # ---------- UI ----------

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        # ---- 顶部控制栏 ----
        top = QHBoxLayout()
        top.setSpacing(8)
        self._device_label = QLabel("未连接")
        self._device_label.setStyleSheet(f"color: {T.TEXT_TERTIARY};")
        top.addWidget(self._device_label)
        top.addSpacing(12)
        top.addWidget(QLabel("缓冲上限:"))
        self._buffer_spin = QSpinBox()
        self._buffer_spin.setRange(1000, 200000)
        self._buffer_spin.setValue(20000)
        self._buffer_spin.setSingleStep(1000)
        self._buffer_spin.setSuffix(" 行")
        self._buffer_spin.setFixedWidth(130)
        self._buffer_spin.setToolTip("本地保留的最大日志行数，超出后丢弃最旧")
        top.addWidget(self._buffer_spin)
        self._from_now_check = QCheckBox("仅抓取新日志")
        self._from_now_check.setToolTip("勾选后只抓取启动之后的日志，不回放设备已有缓冲")
        top.addWidget(self._from_now_check)
        top.addStretch()
        self._start_btn = QPushButton("开始抓取")
        self._start_btn.setEnabled(False)
        self._start_btn.clicked.connect(self._start_capture)
        top.addWidget(self._start_btn)
        self._stop_btn = QPushButton("停止")
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._stop_capture)
        top.addWidget(self._stop_btn)
        self._clear_dev_btn = QPushButton("清空设备日志")
        self._clear_dev_btn.setEnabled(False)
        self._clear_dev_btn.setToolTip("执行 adb logcat -c 清空设备端缓冲")
        self._clear_dev_btn.clicked.connect(self._clear_device)
        top.addWidget(self._clear_dev_btn)
        self._import_btn = QPushButton("导入日志")
        self._import_btn.clicked.connect(self._import_log)
        top.addWidget(self._import_btn)
        self._export_btn = QPushButton("导出日志")
        self._export_btn.clicked.connect(self._export_log)
        top.addWidget(self._export_btn)
        layout.addLayout(top)

        # ---- 过滤行 ----
        filt = QHBoxLayout()
        filt.setSpacing(8)
        filt.addWidget(QLabel("级别:"))
        self._level_combo = QComboBox()
        self._level_combo.addItems(["全部", "Verbose", "Debug", "Info", "Warn", "Error"])
        self._level_combo.currentIndexChanged.connect(self._render_log)
        filt.addWidget(self._level_combo)
        filt.addWidget(QLabel("关键字:"))
        self._keyword_edit = QLineEdit()
        self._keyword_edit.setPlaceholderText("标签 / 内容关键字")
        self._keyword_edit.setFixedWidth(180)
        self._keyword_edit.textChanged.connect(self._render_log)
        filt.addWidget(self._keyword_edit)
        filt.addWidget(QLabel("包名:"))
        self._package_edit = QLineEdit()
        self._package_edit.setPlaceholderText("如 com.android.settings")
        self._package_edit.setFixedWidth(180)
        self._package_edit.textChanged.connect(self._render_log)
        filt.addWidget(self._package_edit)
        self._error_only_check = QCheckBox("仅错误")
        self._error_only_check.stateChanged.connect(self._render_log)
        filt.addWidget(self._error_only_check)
        self._autoscroll_check = QCheckBox("自动滚动")
        self._autoscroll_check.setChecked(True)
        filt.addWidget(self._autoscroll_check)
        filt.addStretch()
        clear_btn = QPushButton("清空显示")
        clear_btn.clicked.connect(self._clear_display)
        filt.addWidget(clear_btn)
        layout.addLayout(filt)

        # ---- 指标卡片 ----
        cards = QHBoxLayout()
        cards.setSpacing(10)
        self._total_card, self._total_value = self._metric_card("总行数")
        self._error_card, self._error_value = self._metric_card("Error", danger=True)
        self._warn_card, self._warn_value = self._metric_card("Warn", warning=True)
        self._issue_card, self._issue_value = self._metric_card("问题数", danger=True)
        for card in (self._total_card, self._error_card, self._warn_card, self._issue_card):
            cards.addWidget(card, 1)
        layout.addLayout(cards)

        # ---- 主区分栏 ----
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(3)
        splitter.setChildrenCollapsible(False)

        log_group = QGroupBox("实时日志")
        log_lay = QVBoxLayout(log_group)
        self._log_view = QPlainTextEdit()
        self._log_view.setReadOnly(True)
        self._log_view.setMaximumBlockCount(self._buffer_spin.value())
        self._log_view.setFont(QFont("Consolas", 9))
        self._log_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        log_lay.addWidget(self._log_view)
        splitter.addWidget(log_group)

        right = QSplitter(Qt.Orientation.Vertical)
        right.setHandleWidth(3)
        right.setChildrenCollapsible(False)

        issue_group = QGroupBox("检测到的问题")
        issue_lay = QVBoxLayout(issue_group)
        issue_header = QHBoxLayout()
        self._issue_count_label = QLabel("0 个问题")
        issue_header.addWidget(self._issue_count_label)
        issue_header.addStretch()
        self._ai_btn = QPushButton("AI 分析")
        self._ai_btn.clicked.connect(self._run_analysis)
        issue_header.addWidget(self._ai_btn)
        self._report_btn = QPushButton("导出报告")
        self._report_btn.clicked.connect(self._export_report)
        issue_header.addWidget(self._report_btn)
        issue_lay.addLayout(issue_header)
        self._overall_label = QLabel("点击「AI 分析」获取根因，或直接查看各问题的内置解释。")
        self._overall_label.setWordWrap(True)
        self._overall_label.setStyleSheet(
            f"color: {T.TEXT_SECONDARY}; font-size: {T.FONT_SIZE_SM}pt; background: transparent;")
        issue_lay.addWidget(self._overall_label)
        self._issue_list = QListWidget()
        self._issue_list.currentRowChanged.connect(self._show_issue)
        issue_lay.addWidget(self._issue_list)
        right.addWidget(issue_group)

        detail_group = QGroupBox("问题详情")
        detail_lay = QVBoxLayout(detail_group)
        self._detail_view = QPlainTextEdit()
        self._detail_view.setReadOnly(True)
        self._detail_view.setFont(QFont("Consolas", 9))
        detail_lay.addWidget(self._detail_view)
        right.addWidget(detail_group)
        right.setSizes([260, 300])

        splitter.addWidget(right)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([640, 420])
        layout.addWidget(splitter, 1)

    def _metric_card(self, caption: str, danger: bool = False, warning: bool = False):
        card = QFrame()
        card.setStyleSheet(
            f"QFrame {{ background: {T.SURFACE}; border: 1px solid {T.BORDER}; "
            f"border-radius: {T.RADIUS_MD}; }}")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(2)
        value = QLabel("0")
        color = T.DANGER if danger else (T.WARNING if warning else T.PRIMARY)
        value.setStyleSheet(
            f"font-size: 16pt; font-weight: bold; color: {color}; "
            f"border: none; background: transparent;")
        cap = QLabel(caption)
        cap.setStyleSheet(
            f"font-size: {T.FONT_SIZE_SM}pt; color: {T.TEXT_SECONDARY}; "
            f"border: none; background: transparent;")
        lay.addWidget(value)
        lay.addWidget(cap)
        return card, value

    # ---------- 抓取控制 ----------

    def _start_capture(self):
        if self._monitor is None or self._adb_device is None:
            QMessageBox.information(self, "提示", "请先在左侧连接 ADB 设备")
            return
        self._monitor._buffer_size = self._buffer_spin.value()
        ok = self._monitor.start(from_now=self._from_now_check.isChecked())
        if not ok:
            QMessageBox.warning(self, "启动失败", self._monitor.error or "无法启动 logcat")
            return
        self._start_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._buffer_spin.setEnabled(False)
        self._from_now_check.setEnabled(False)
        self._poll_timer.start()
        self._overall_label.setText("正在抓取日志…")

    def _stop_capture(self):
        self._poll_timer.stop()
        if self._monitor:
            self._monitor.stop()
        self._start_btn.setEnabled(self._adb_device is not None)
        self._stop_btn.setEnabled(False)
        self._buffer_spin.setEnabled(True)
        self._from_now_check.setEnabled(True)
        self._poll()  # 收尾刷新
        self._overall_label.setText("已停止抓取。")

    def _clear_device(self):
        if self._monitor and self._monitor.clear_device():
            self._overall_label.setText("已清空设备端 logcat 缓冲。")
        else:
            QMessageBox.warning(self, "提示", "清空设备日志失败，请检查设备连接")

    # ---------- 轮询 ----------

    def _poll(self):
        if self._monitor is None:
            return
        new, latest = self._monitor.entries_after(self._last_seq)
        self._last_seq = latest
        if new:
            self._append_entries(new)
        self._update_stats()

    def _append_entries(self, new: List[LogEntry]):
        cap = self._buffer_spin.value()
        self._all.extend(new)
        if len(self._all) > cap:
            self._all = self._all[-cap:]
        for e in new:
            if self._visible(e):
                self._append_html(e)
        if self._autoscroll_check.isChecked():
            sb = self._log_view.verticalScrollBar()
            sb.setValue(sb.maximum())
        # 有新内容时刷新问题检测
        self._refresh_issues()

    def _append_html(self, e: LogEntry):
        color = _LEVEL_COLOR.get(e.level, T.TEXT_SECONDARY)
        text = html.escape(e.raw)
        self._log_view.appendHtml(
            f'<span style="color:{color}; white-space:pre;">{text}</span>')

    def _visible(self, e: LogEntry) -> bool:
        idx = self._level_combo.currentIndex()
        if idx > 0:
            min_level = "VDIWE"[idx - 1]
            if LEVEL_ORDER.get(e.level, 0) < LEVEL_ORDER[min_level]:
                return False
        if self._error_only_check.isChecked() and e.level not in ("E", "F"):
            return False
        kw = self._keyword_edit.text().strip().lower()
        if kw and kw not in (e.tag + " " + e.message).lower():
            return False
        pkg = self._package_edit.text().strip().lower()
        if pkg and pkg not in e.raw.lower():
            return False
        return True

    def _render_log(self):
        self._log_view.clear()
        self._log_view.setMaximumBlockCount(self._buffer_spin.value())
        for e in self._all:
            if self._visible(e):
                self._append_html(e)
        if self._autoscroll_check.isChecked():
            sb = self._log_view.verticalScrollBar()
            sb.setValue(sb.maximum())

    def _update_stats(self):
        stats = self._monitor.stats() if self._monitor else {"total": 0, "levels": {}}
        levels = stats.get("levels", {})
        self._total_value.setText(str(stats.get("total", 0)))
        self._error_value.setText(str(levels.get("E", 0) + levels.get("F", 0)))
        self._warn_value.setText(str(levels.get("W", 0)))
        self._issue_value.setText(str(len(self._issues)))

    def _refresh_issues(self):
        issues = detect_issues(self._all)
        # 仅在数量或末项变化时重建列表，避免频繁刷新打断选择
        changed = (len(issues) != len(self._issues)
                   or (issues and self._issues
                       and issues[-1].start_seq != self._issues[-1].start_seq))
        self._issues = issues
        if changed:
            self._rebuild_issue_list()
        self._issue_value.setText(str(len(issues)))

    def _rebuild_issue_list(self):
        current = self._issue_list.currentRow()
        self._issue_list.blockSignals(True)
        self._issue_list.clear()
        for i, issue in enumerate(self._issues):
            item = QListWidgetItem(f"[{issue.severity_label}] {issue.title}  ·  {issue.timestamp}")
            item.setForeground(QColor(T.DANGER if issue.severity == "critical" else T.WARNING))
            item.setData(Qt.ItemDataRole.UserRole, i)
            self._issue_list.addItem(item)
        self._issue_list.blockSignals(False)
        self._refresh_issue_header()
        if 0 <= current < self._issue_list.count():
            self._issue_list.setCurrentRow(current)
        elif self._issue_list.count():
            self._issue_list.setCurrentRow(self._issue_list.count() - 1)

    def _refresh_issue_header(self):
        self._issue_count_label.setText(f"{len(self._issues)} 个问题")

    def _show_issue(self, row: int):
        if row < 0 or row >= len(self._issues):
            return
        issue = self._issues[row]
        parts = [f"{issue.title}  ({issue.severity_label})",
                 f"时间：{issue.timestamp}    标签：{issue.tag}    包名：{issue.package or '未知'}",
                 f"摘要：{issue.summary}", ""]
        ai_item = None
        if self._analysis:
            ai_item = next((it for it in self._analysis.get("items", [])
                            if it.get("index") == row), None)
        if ai_item:
            parts.append(f"根因（{'AI' if self._analysis.get('source')=='llm' else '规则'}）：{ai_item.get('cause','')}")
            parts.append(f"建议：{ai_item.get('suggestion','')}")
        else:
            parts.append(f"内置解释：{issue.suggestion}")
        parts += ["", "---- 原始日志 ----"] + issue.lines
        self._detail_view.setPlainText("\n".join(parts))

    # ---------- 导入 / 导出 ----------

    def _import_log(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "导入 logcat 日志", "", "日志文件 (*.log *.txt *.text);;所有文件 (*)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except Exception as e:
            QMessageBox.warning(self, "导入失败", str(e))
            return
        entries = parse_logcat(text)
        if self._monitor is None:
            self._monitor = LogcatMonitor(None, buffer_size=self._buffer_spin.value())
        self._monitor.load_entries(entries)
        self._all = self._monitor.snapshot()
        self._last_seq = self._monitor._seq - 1
        self._analysis = None
        self._render_log()
        self._refresh_issues()
        self._update_stats()
        self._overall_label.setText(f"已导入 {len(entries)} 行日志，检测到 {len(self._issues)} 个问题。")

    def _export_log(self):
        entries = [e for e in self._all if self._visible(e)]
        if not entries:
            QMessageBox.information(self, "提示", "当前没有可导出的日志")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出日志", "logcat.log", "日志文件 (*.log *.txt)")
        if not path:
            return
        try:
            count = LogcatMonitor.export(entries, path)
            self._overall_label.setText(f"已导出 {count} 行日志到 {path}")
        except Exception as e:
            QMessageBox.warning(self, "导出失败", str(e))

    def _export_report(self):
        if not self._issues:
            QMessageBox.information(self, "提示", "未检测到问题，无需导出报告")
            return
        result = self._analysis or analyze_logcat(None, self._issues, self._all)
        path, _ = QFileDialog.getSaveFileName(
            self, "导出分析报告", "logcat_report.txt", "文本文件 (*.txt *.md)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(format_report(result, self._issues))
            self._overall_label.setText(f"分析报告已导出到 {path}")
        except Exception as e:
            QMessageBox.warning(self, "导出失败", str(e))

    def _clear_display(self):
        self._all.clear()
        self._log_view.clear()
        if self._monitor:
            self._monitor.clear_buffer()
            self._last_seq = self._monitor._seq - 1
        self._issues = []
        self._analysis = None
        self._issue_list.clear()
        self._detail_view.clear()
        self._refresh_issue_header()
        self._update_stats()

    # ---------- AI 分析 ----------

    def _run_analysis(self):
        if not self._issues:
            QMessageBox.information(self, "提示", "未检测到问题，无需分析")
            return
        if self._worker and self._worker.isRunning():
            return
        self._ai_btn.setEnabled(False)
        self._overall_label.setText("正在分析…")
        self._worker = _AnalysisWorker(self._ai_client, list(self._issues), list(self._all), self)
        self._worker.done.connect(self._on_analysis_done)
        self._worker.failed.connect(self._on_analysis_failed)
        self._worker.start()

    def _on_analysis_done(self, result: dict):
        self._analysis = result
        self._ai_btn.setEnabled(True)
        src = "AI 模型" if result.get("source") == "llm" else "内置规则引擎"
        self._overall_label.setText(f"[{src}] {result.get('overall','')}")
        row = self._issue_list.currentRow()
        if row >= 0:
            self._show_issue(row)

    def _on_analysis_failed(self, msg: str):
        self._ai_btn.setEnabled(True)
        self._overall_label.setText(f"分析失败：{msg}")