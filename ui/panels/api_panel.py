"""
接口测试面板
============
类 Postman 的本地接口测试台，与用例库/执行引擎/报告打通：

- 左侧集合树（集合 → 请求），支持新建/重命名/删除/导入导出
- 中部请求编辑：方法+URL、Params、Headers、Body、Auth、断言、变量提取、WebSocket
- 右侧响应：状态/耗时/大小、响应体、响应头、断言结果、提取变量、上下文、调用历史
- 环境管理：`{{host}}`、`{{token}}` 等占位符的取值来源
- 「存为用例步骤」把当前请求转成 StepType.API_REQUEST 用例，进入既有执行与报告链路

所有网络调用在后台线程执行，UI 不阻塞。
"""

import json
import time
from typing import Any, Dict, List, Optional

from loguru import logger
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QColor, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QLineEdit,
    QPushButton, QComboBox, QCheckBox, QSpinBox, QDoubleSpinBox, QTableWidget,
    QTableWidgetItem, QTreeWidget, QTreeWidgetItem, QSplitter, QTabWidget,
    QPlainTextEdit, QHeaderView, QDialog, QFileDialog, QMessageBox,
    QAbstractItemView, QMenu, QInputDialog, QFrame,
)

from ui.styles.theme import Tokens as T, style_combo_popups
from core.api.client import parse_curl
from core.api.runner import ApiRunner, RunResult
from core.api.store import ApiStore

_METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]
_ASSERT_TYPES = ["json", "status", "time", "size", "header", "body", "ok"]
_ASSERT_OPS = ["eq", "ne", "contains", "not_contains", "regex", "gt", "gte", "lt",
               "lte", "exists", "not_exists", "in", "type", "len_eq", "len_gte",
               "startswith", "endswith"]
_EXTRACT_SOURCES = ["json", "header", "body", "status", "time", "size", "regex"]
_BODY_TYPES = ["none", "json", "form", "raw"]

_METHOD_COLORS = {
    "GET": "#2e7d32", "POST": "#1565c0", "PUT": "#ef6c00",
    "DELETE": "#c62828", "PATCH": "#6a1b9a",
}


# ============================================================
# 通用小组件
# ============================================================

class _KvTable(QTableWidget):
    """两列键值表（Params / Headers 复用）"""

    def __init__(self, key_hint="名称", value_hint="值", parent=None):
        super().__init__(0, 2, parent)
        self.setColumnCount(2)
        self.setHorizontalHeaderLabels([key_hint, value_hint])
        self.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.verticalHeader().setVisible(False)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setAlternatingRowColors(True)

    def add_row(self, key: str = "", value: str = ""):
        row = self.rowCount()
        self.insertRow(row)
        self.setItem(row, 0, QTableWidgetItem(key))
        self.setItem(row, 1, QTableWidgetItem(value))

    def to_dict(self) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for row in range(self.rowCount()):
            key_item = self.item(row, 0)
            val_item = self.item(row, 1)
            key = (key_item.text().strip() if key_item else "")
            if not key:
                continue
            out[key] = val_item.text() if val_item else ""
        return out

    def load(self, data: Optional[Dict[str, Any]]):
        self.setRowCount(0)
        for key, value in (data or {}).items():
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            self.add_row(str(key), "" if value is None else str(value))


class _ApiWorker(QThread):
    """后台执行单个请求或整个集合"""

    done = pyqtSignal(object)          # RunResult 或 List[RunResult]
    progress = pyqtSignal(int, int, str, bool)   # idx, total, name, ok

    def __init__(self, runner: ApiRunner, items: List[Dict[str, Any]],
                 collection: bool = False, parent=None):
        super().__init__(parent)
        self._runner = runner
        self._items = items
        self._collection = collection

    def run(self):
        try:
            if self._collection:
                results = self._runner.run_collection(
                    self._items,
                    on_progress=lambda i, n, res: self.progress.emit(i, n, res.name, res.ok))
                self.done.emit(results)
            else:
                self.done.emit(self._runner.run(self._items[0]))
        except Exception as e:
            logger.error(f"接口测试执行异常: {e}")
            self.done.emit(RunResult(name="请求", error=str(e), ok=False))


# ============================================================
# 环境管理
# ============================================================

class _EnvDialog(QDialog):
    """环境变量增删改，并设置默认环境"""

    def __init__(self, store: ApiStore, parent=None):
        super().__init__(parent)
        self._store = store
        self.setWindowTitle("接口环境变量")
        self.resize(620, 420)
        self._env_id = ""

        grid = QGridLayout(self)
        self._env_list = QTableWidget(0, 2)
        self._env_list.setHorizontalHeaderLabels(["环境名称", "变量数"])
        self._env_list.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self._env_list.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self._env_list.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._env_list.itemSelectionChanged.connect(self._on_select)
        grid.addWidget(self._env_list, 0, 0, 1, 3)

        self._vars = _KvTable("变量名", "值")
        grid.addWidget(self._vars, 1, 0, 1, 3)

        for label, slot in (("新建环境", self._new_env), ("删除环境", self._del_env),
                            ("设为默认", self._set_default), ("保存", self._save)):
            btn = QPushButton(label)
            btn.clicked.connect(slot)
            grid.addWidget(btn, 2, [0, 1, 2, 2][list(
                ("新建环境", "删除环境", "设为默认", "保存")).index(label)])

        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        grid.addWidget(close, 3, 2)

        self._refresh_envs()

    def _refresh_envs(self, keep: str = ""):
        envs = self._store.list_environments()
        self._env_list.setRowCount(0)
        for env in envs:
            row = self._env_list.rowCount()
            self._env_list.insertRow(row)
            name = env["name"] + ("（默认）" if env["is_default"] else "")
            item = QTableWidgetItem(name)
            item.setData(Qt.ItemDataRole.UserRole, env["id"])
            self._env_list.setItem(row, 0, item)
            self._env_list.setItem(row, 1, QTableWidgetItem(str(len(env["variables"]))))
        if keep:
            for row in range(self._env_list.rowCount()):
                if self._env_list.item(row, 0).data(Qt.ItemDataRole.UserRole) == keep:
                    self._env_list.selectRow(row)
                    return
        if envs:
            self._env_list.selectRow(0)

    def _current(self) -> Optional[dict]:
        items = self._env_list.selectedItems()
        if not items:
            return None
        eid = items[0].data(Qt.ItemDataRole.UserRole)
        return next((e for e in self._store.list_environments() if e["id"] == eid), None)

    def _on_select(self):
        env = self._current()
        self._env_id = env["id"] if env else ""
        self._vars.load(env["variables"] if env else {})

    def _new_env(self):
        name, ok = QInputDialog.getText(self, "新建环境", "环境名称:")
        if ok and name.strip():
            eid = self._store.create_environment(name.strip())
            self._refresh_envs(keep=eid)

    def _del_env(self):
        env = self._current()
        if not env:
            return
        if QMessageBox.question(self, "确认", f"删除环境「{env['name']}」？") \
                == QMessageBox.StandardButton.Yes:
            self._store.delete_environment(env["id"])
            self._refresh_envs()

    def _set_default(self):
        env = self._current()
        if env:
            self._store.update_environment(env["id"], is_default=True)
            self._refresh_envs(keep=env["id"])

    def _save(self):
        env = self._current()
        if not env:
            QMessageBox.information(self, "提示", "请先选择环境")
            return
        self._store.update_environment(env["id"], variables=self._vars.to_dict())
        self._refresh_envs(keep=env["id"])
        QMessageBox.information(self, "已保存", "环境变量已保存")


# ============================================================
# 主面板
# ============================================================

class ApiPanel(QWidget):
    """接口测试（HTTP / WebSocket）工作台"""

    request_saved = pyqtSignal(dict)          # 供其它面板刷新

    def __init__(self, db=None, store: Optional[ApiStore] = None, parent=None):
        super().__init__(parent)
        self._store = store or ApiStore()
        self._db = db
        self._current: Dict[str, Any] = {}
        self._loading = False
        self._worker: Optional[_ApiWorker] = None
        self._last_result: Optional[RunResult] = None
        self._runner: Optional[ApiRunner] = None
        self._ctx: Dict[str, Any] = {}          # 跨请求上下文（手动连发也能串变量）
        self._marks: Dict[str, tuple] = {}       # 请求 id → 最近一次结果徽标
        self._init_ui()
        self.refresh()
        style_combo_popups(self)

    # ---------- UI ----------

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 10)
        layout.setSpacing(10)

        # ----- 顶部栏：环境选择（左） + 集合执行（右） -----
        bar = QHBoxLayout()
        bar.setSpacing(6)
        env_label = QLabel("变量环境")
        env_label.setStyleSheet(f"color: {T.TEXT_SECONDARY};")
        bar.addWidget(env_label)
        self._env_combo = QComboBox()
        self._env_combo.setMinimumWidth(160)
        self._env_combo.setToolTip("选择变量环境；请求中的 {{变量}} 取自该环境")
        bar.addWidget(self._env_combo)
        btn_env = QPushButton("管理…")
        btn_env.setToolTip("编辑环境变量、设置默认环境")
        btn_env.clicked.connect(self._open_env_dialog)
        bar.addWidget(btn_env)

        bar.addStretch()
        self._lbl_running = QLabel("")
        self._lbl_running.setStyleSheet(f"color: {T.TEXT_SECONDARY};")
        bar.addWidget(self._lbl_running)
        self._btn_run_collection = QPushButton("▶ 运行整个集合")
        self._btn_run_collection.setToolTip("顺序执行当前集合（含子集合）内全部请求，变量在请求间传递")
        self._btn_run_collection.clicked.connect(self._run_collection)
        bar.addWidget(self._btn_run_collection)
        layout.addLayout(bar)

        # ----- 主体三栏：集合树 / 请求编辑 / 响应 -----
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(8)
        splitter.setChildrenCollapsible(False)
        tree_pane, editor_pane, resp_pane = (
            self._build_tree_panel(), self._build_editor(), self._build_response())
        # 窗口变窄时先各自保底，别让集合树被挤到只剩图标
        tree_pane.setMinimumWidth(240)
        editor_pane.setMinimumWidth(470)
        resp_pane.setMinimumWidth(360)
        splitter.addWidget(tree_pane)
        splitter.addWidget(editor_pane)
        splitter.addWidget(resp_pane)
        splitter.setSizes([270, 470, 420])
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        splitter.setStretchFactor(2, 3)
        layout.addWidget(splitter, 1)

        self._status = QLabel("就绪")
        self._status.setStyleSheet(f"color: {T.TEXT_SECONDARY}; padding: 2px;")
        layout.addWidget(self._status)

        QShortcut(QKeySequence("Ctrl+Return"), self, activated=self._send)

    def _build_tree_panel(self) -> QWidget:
        """左栏：搜索 + 新建 + 折叠在菜单里的导入导出，避免工具栏挤成一行"""
        panel = QWidget()
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        head = QHBoxLayout()
        head.setSpacing(4)
        self._search = QLineEdit()
        self._search.setPlaceholderText("搜索集合 / 请求")
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(self._filter_tree)
        head.addWidget(self._search, 1)
        btn_new = QPushButton("新建")
        btn_new.setMinimumWidth(52)
        btn_new.setToolTip("新建集合 / 新建请求")
        btn_new.clicked.connect(self._create_menu)
        head.addWidget(btn_new)
        btn_more = QPushButton("更多")
        btn_more.setMinimumWidth(52)
        btn_more.setToolTip("导入 cURL / 导入 Postman / 导出 JSON / 刷新")
        btn_more.clicked.connect(self._more_menu)
        head.addWidget(btn_more)
        lay.addLayout(head)

        self._tree = QTreeWidget()
        # 全局样式给树条目留了 8px 内边距 + 4px 外边距，三列下来名称列几乎没空间，
        # 这里单独收紧，把宽度还给接口名
        self._tree.setStyleSheet(
            "QTreeView::item { padding: 4px 4px; margin: 1px 2px; }")
        self._tree.setColumnCount(3)
        self._tree.setHeaderLabels(["名称", "方法", "结果"])
        self._tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        # 方法/结果给固定窄宽度：内容只有 GET/POST/WS 和几个字，
        # 按内容自适应反而撑出横向滚动条，把名称列挤没
        self._tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self._tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        self._tree.header().setMinimumSectionSize(40)
        self._tree.header().setStretchLastSection(False)
        self._tree.setColumnWidth(1, 54)
        self._tree.setColumnWidth(2, 70)
        self._tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._tree.setRootIsDecorated(True)
        self._tree.setUniformRowHeights(True)
        self._tree.itemSelectionChanged.connect(self._on_select_request)
        self._tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._tree_menu)
        lay.addWidget(self._tree, 1)
        return panel

    def _create_menu(self):
        menu = QMenu(self)
        menu.addAction("新建集合", self._new_collection)
        menu.addAction("新建子集合", self._sub_collection_selected)
        menu.addSeparator()
        menu.addAction("新建请求", self._new_request)
        pos = self.sender().rect().bottomLeft() if self.sender() else (0, 0)
        menu.exec(self.mapToGlobal(pos))

    def _more_menu(self):
        menu = QMenu(self)
        menu.addAction("导入 cURL", self._import_curl)
        menu.addAction("导入 Postman Collection", self._import_postman)
        menu.addAction("导出为 JSON", self._export_json)
        menu.addSeparator()
        menu.addAction("刷新集合与历史", self.refresh)
        pos = self.sender().rect().bottomLeft() if self.sender() else (0, 0)
        menu.exec(self.mapToGlobal(pos))

    def _sub_collection_selected(self):
        items = self._tree.selectedItems()
        payload = items[0].data(0, Qt.ItemDataRole.UserRole) if items else None
        if payload and payload[0] == "collection":
            self._sub_collection(payload[1])
        else:
            QMessageBox.information(self, "提示", "请先在左侧选中一个集合")

    def _filter_tree(self, text: str):
        """按名称过滤树，空关键字恢复全部"""
        needle = text.strip().lower()

        def match(item: QTreeWidgetItem) -> bool:
            if not needle:
                return True
            if needle in item.text(0).lower() or needle in item.text(1).lower():
                return True
            return any(match(item.child(i)) for i in range(item.childCount()))

        for i in range(self._tree.topLevelItemCount()):
            item = self._tree.topLevelItem(i)
            hit = match(item)
            item.setHidden(not hit)
            if needle and hit:
                item.setExpanded(True)

    def _card(self, title: str, subtitle: str = ""):
        """带标题的卡片容器，返回 (卡片, 内容父级)"""
        frame = QFrame()
        frame.setObjectName("apiCard")
        frame.setStyleSheet(
            f"QFrame#apiCard {{ background-color: {T.SURFACE};"
            f" border: 1px solid {T.BORDER}; border-radius: {T.RADIUS_MD}; }}"
            f" QFrame#apiCard QLabel {{ background: transparent; }}"
        )
        lay = QVBoxLayout(frame)
        lay.setContentsMargins(16, 14, 16, 16)
        lay.setSpacing(10)
        head = QLabel(title)
        head.setStyleSheet("font-weight: bold; font-size: 10.5pt;")
        lay.addWidget(head)
        if subtitle:
            sub = QLabel(subtitle)
            sub.setStyleSheet(f"color: {T.TEXT_TERTIARY};")
            sub.setWordWrap(True)
            lay.addWidget(sub)
        body = QWidget()
        body.setStyleSheet("background: transparent;")
        lay.addWidget(body, 1)
        return frame, body

    def _build_editor(self) -> QWidget:
        card, box = self._card("请求", "URL 支持 {{变量}} 占位符，取自左上角所选环境")
        grid = QGridLayout(box)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(10)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(8)

        # 第 0 行：请求名 + 协议
        name_label = QLabel("名称")
        name_label.setFixedWidth(34)
        grid.addWidget(name_label, 0, 0)
        self._name_input = QLineEdit()
        self._name_input.setPlaceholderText("例如：媒体中心-搜索歌曲")
        grid.addWidget(self._name_input, 0, 1, 1, 3)
        grid.addWidget(QLabel("协议"), 0, 4)
        self._kind_combo = QComboBox()
        self._kind_combo.addItems(["HTTP", "WebSocket"])
        self._kind_combo.setToolTip(
            "HTTP：覆盖 REST/JSON/表单/XML/SOAP/GraphQL（本质都是 HTTP 报文）\n"
            "WebSocket：连接后按脚本收发消息并断言\n"
            "gRPC / MQTT 需要额外协议栈依赖，本工具按零依赖原则未实现")
        self._kind_combo.setMinimumWidth(84)
        self._kind_combo.currentIndexChanged.connect(self._on_kind_changed)
        grid.addWidget(self._kind_combo, 0, 5)

        # 第 1 行：方法 + URL + 发送 / 保存（视觉主体）
        self._method_combo = QComboBox()
        self._method_combo.addItems(_METHODS)
        self._method_combo.setEditable(True)
        self._method_combo.setToolTip(
            "常用方法已列出，也可直接输入自定义方法（如 PURGE、PROPFIND）")
        self._method_combo.setFixedWidth(92)
        grid.addWidget(self._method_combo, 1, 0, 1, 2)
        self._url_input = QLineEdit()
        self._url_input.setPlaceholderText(
            "http://{{host}}:8080/api/search  （支持 {{变量}} 占位符）")
        self._url_input.setMinimumHeight(30)
        self._url_input.returnPressed.connect(self._send)
        grid.addWidget(self._url_input, 1, 2, 1, 2)
        self._btn_send = QPushButton("▶ 发送")
        self._btn_send.setToolTip("Ctrl+Enter 也可发送")
        self._btn_send.setMinimumHeight(30)
        self._btn_send.setMinimumWidth(78)
        self._btn_send.setStyleSheet(
            f"QPushButton {{ background-color: {T.PRIMARY}; color: #ffffff;"
            f" border: none; border-radius: {T.RADIUS_SM}; font-weight: bold;"
            f" padding: 0 14px; }}"
            f" QPushButton:hover {{ background-color: {T.PRIMARY_HOVER}; }}"
            f" QPushButton:disabled {{ background-color: {T.TEXT_DISABLED}; }}"
        )
        self._btn_send.clicked.connect(self._send)
        grid.addWidget(self._btn_send, 1, 4)
        self._btn_save = QPushButton("保存")
        self._btn_save.setMinimumHeight(30)
        self._btn_save.setToolTip("保存/更新当前请求到接口库（Ctrl+S）")
        self._btn_save.clicked.connect(self._save_request)
        grid.addWidget(self._btn_save, 1, 5)
        QShortcut(QKeySequence("Ctrl+S"), self, activated=self._save_request)

        # 第 2 行：执行参数（左） + 用例打通（右）
        opts = QHBoxLayout()
        opts.setSpacing(10)
        opts.addWidget(QLabel("超时"))
        self._timeout_spin = QDoubleSpinBox()
        self._timeout_spin.setRange(0.5, 300.0)
        self._timeout_spin.setDecimals(1)
        self._timeout_spin.setValue(10.0)
        self._timeout_spin.setSuffix(" 秒")
        self._timeout_spin.setFixedWidth(104)
        opts.addWidget(self._timeout_spin)
        self._verify_chk = QCheckBox("校验证书")
        self._verify_chk.setToolTip("内网自签证书可取消勾选（仅建议测试环境）")
        opts.addWidget(self._verify_chk)
        self._redirect_chk = QCheckBox("跟随重定向")
        self._redirect_chk.setChecked(True)
        opts.addWidget(self._redirect_chk)
        opts.addStretch()
        # 窄窗口下这一行放不下两个长按钮，收进「更多」菜单，避免文字叠在一起
        # （⋯ 这类符号在部分字体下渲染成空框，这里统一用文字）
        btn_more_opts = QPushButton("更多")
        btn_more_opts.setMinimumWidth(52)
        btn_more_opts.setToolTip("清空上下文 / 存为用例步骤")
        opts_menu = QMenu(btn_more_opts)
        act_clear_ctx = opts_menu.addAction("清空上下文变量")
        act_clear_ctx.setToolTip("清空跨请求提取的变量（如 token），便于重新登录取新值")
        act_clear_ctx.triggered.connect(self._clear_context)
        self._btn_as_case = opts_menu.addAction("存为用例步骤…")
        self._btn_as_case.setToolTip("生成 api_request / api_ws 步骤的用例，"
                                     "纳入执行引擎、报告与缺陷闭环")
        self._btn_as_case.triggered.connect(self._save_as_case)
        btn_more_opts.setMenu(opts_menu)
        opts.addWidget(btn_more_opts)
        grid.addLayout(opts, 2, 0, 1, 6)

        grid.setColumnStretch(2, 4)
        grid.setColumnStretch(3, 2)

        # 第 3 行：分页编辑器
        self._tabs = QTabWidget()
        grid.addWidget(self._tabs, 3, 0, 1, 6)
        grid.setRowStretch(3, 1)

        self._params = _KvTable("参数名", "值")
        self._tabs.addTab(self._with_toolbar(
            self._params,
            ("添加参数", lambda: self._params.add_row()),
            ("删除选中", lambda: self._del_rows(self._params))), "参数")

        self._headers = _KvTable("请求头", "值")
        self._tabs.addTab(self._with_toolbar(
            self._headers,
            ("添加请求头", lambda: self._headers.add_row()),
            ("删除选中", lambda: self._del_rows(self._headers))), "请求头")

        body_page = QWidget()
        body_grid = QGridLayout(body_page)
        body_grid.addWidget(QLabel("类型:"), 0, 0)
        self._body_type = QComboBox()
        self._body_type.addItems(_BODY_TYPES)
        self._body_type.setFixedWidth(110)
        body_grid.addWidget(self._body_type, 0, 1)
        fmt = QPushButton("格式化 JSON")
        fmt.clicked.connect(self._format_body)
        body_grid.addWidget(fmt, 0, 2)
        body_grid.setColumnStretch(3, 1)
        self._body_input = QPlainTextEdit()
        self._body_input.setPlaceholderText('{"keyword": "晴天"}  或原始文本')
        body_grid.addWidget(self._body_input, 1, 0, 1, 4)
        self._tabs.addTab(body_page, "请求体")

        auth_page = QWidget()
        auth_grid = QGridLayout(auth_page)
        auth_grid.addWidget(QLabel("鉴权方式:"), 0, 0)
        self._auth_type = QComboBox()
        self._auth_type.addItems(["none", "bearer", "basic", "apikey"])
        self._auth_type.currentIndexChanged.connect(self._on_auth_changed)
        auth_grid.addWidget(self._auth_type, 0, 1)
        auth_grid.addWidget(QLabel("Token / Key:"), 1, 0)
        self._auth_a = QLineEdit()
        self._auth_a.setPlaceholderText("Bearer token，或 apikey 的 header 名")
        auth_grid.addWidget(self._auth_a, 1, 1, 1, 2)
        auth_grid.addWidget(QLabel("Secret / Value:"), 2, 0)
        self._auth_b = QLineEdit()
        self._auth_b.setPlaceholderText("basic 密码 / apikey 的值")
        auth_grid.addWidget(self._auth_b, 2, 1, 1, 2)
        auth_grid.setColumnStretch(1, 1)
        self._tabs.addTab(auth_page, "鉴权")

        self._asserts = QTableWidget(0, 4)
        self._asserts.setHorizontalHeaderLabels(["类型", "路径 / 名称", "操作", "期望值"])
        self._asserts.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self._asserts.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self._asserts.verticalHeader().setVisible(False)
        self._asserts.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._tabs.addTab(self._with_toolbar(
            self._asserts, ("添加断言", lambda: self._add_assert()),
            ("删除选中", lambda: self._del_rows(self._asserts))), "断言")

        self._extracts = QTableWidget(0, 3)
        self._extracts.setHorizontalHeaderLabels(["变量名", "来源", "路径 / 名称 / 正则"])
        self._extracts.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self._extracts.verticalHeader().setVisible(False)
        self._extracts.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._tabs.addTab(self._with_toolbar(
            self._extracts, ("添加提取", lambda: self._add_extract("新变量")),
            ("删除选中", lambda: self._del_rows(self._extracts))), "提取变量")

        ws_page = QWidget()
        ws_grid = QGridLayout(ws_page)
        ws_grid.addWidget(QLabel("发送消息(每行一条, 支持 JSON):"), 0, 0, 1, 2)
        self._ws_messages = QPlainTextEdit()
        self._ws_messages.setPlaceholderText('{"action":"ping"}\nhello')
        ws_grid.addWidget(self._ws_messages, 1, 0, 1, 2)
        ws_grid.addWidget(QLabel("期望包含:"), 2, 0)
        self._ws_contains = QLineEdit()
        ws_grid.addWidget(self._ws_contains, 2, 1)
        ws_grid.addWidget(QLabel("期望正则:"), 3, 0)
        self._ws_regex = QLineEdit()
        ws_grid.addWidget(self._ws_regex, 3, 1)
        ws_grid.addWidget(QLabel("JSON 路径 / 值:"), 4, 0)
        row4 = QHBoxLayout()
        self._ws_path = QLineEdit()
        self._ws_path.setPlaceholderText("type")
        self._ws_path_value = QLineEdit()
        self._ws_path_value.setPlaceholderText("ack")
        row4.addWidget(self._ws_path)
        row4.addWidget(self._ws_path_value)
        ws_grid.addLayout(row4, 4, 1)
        ws_grid.addWidget(QLabel("等待条数:"), 5, 0)
        self._ws_count = QSpinBox()
        self._ws_count.setRange(1, 100)
        ws_grid.addWidget(self._ws_count, 5, 1)
        ws_grid.setColumnStretch(1, 1)
        self._tabs.addTab(ws_page, "WS")

        return card

    def _with_toolbar(self, widget: QWidget, *pairs) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        bar = QHBoxLayout()
        for label, slot in pairs:
            btn = QPushButton(label)
            btn.clicked.connect(slot)
            bar.addWidget(btn)
        bar.addStretch()
        lay.addLayout(bar)
        lay.addWidget(widget, 1)
        return page

    def _chip(self, text: str = "—") -> QLabel:
        chip = QLabel(text)
        chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        chip.setMinimumWidth(74)
        chip.setStyleSheet(
            f"background-color: {T.BG}; border: 1px solid {T.BORDER};"
            f" border-radius: {T.RADIUS_SM}; padding: 4px 8px; font-weight: bold;"
        )
        return chip

    def _set_chip(self, chip: QLabel, text: str, color: str = ""):
        chip.setText(text)
        chip.setStyleSheet(
            f"background-color: {color or T.BG}; border: 1px solid"
            f" {color or T.BORDER}; border-radius: {T.RADIUS_SM};"
            f" padding: 4px 8px; font-weight: bold;"
            f" color: {'#ffffff' if color else T.TEXT_PRIMARY};"
        )

    def _build_response(self) -> QWidget:
        card, box = self._card("响应")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        metrics = QHBoxLayout()
        metrics.setSpacing(8)
        self._lbl_status = self._chip("待发送")
        self._lbl_ms = self._chip("— ms")
        self._lbl_size = self._chip("— B")
        self._lbl_assert = self._chip("无断言")
        for chip in (self._lbl_status, self._lbl_ms, self._lbl_size, self._lbl_assert):
            metrics.addWidget(chip)
        metrics.addStretch()
        lay.addLayout(metrics)

        self._resp_tabs = QTabWidget()
        self._resp_body = QPlainTextEdit()
        self._resp_body.setReadOnly(True)
        self._resp_tabs.addTab(self._resp_body, "响应体")
        self._resp_headers = QPlainTextEdit()
        self._resp_headers.setReadOnly(True)
        self._resp_tabs.addTab(self._resp_headers, "响应头")

        self._resp_asserts = QTableWidget(0, 5)
        self._resp_asserts.setHorizontalHeaderLabels(["结果", "表达式", "操作", "期望", "说明"])
        self._resp_asserts.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self._resp_asserts.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self._resp_asserts.verticalHeader().setVisible(False)
        self._resp_tabs.addTab(self._resp_asserts, "断言")

        self._resp_vars = QPlainTextEdit()
        self._resp_vars.setReadOnly(True)
        self._resp_tabs.addTab(self._resp_vars, "变量")

        self._history = QTableWidget(0, 6)
        self._history.setHorizontalHeaderLabels(["时间", "请求", "状态", "耗时", "大小", "结果"])
        self._history.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self._history.verticalHeader().setVisible(False)
        self._history.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        hist_page = QWidget()
        hist_lay = QVBoxLayout(hist_page)
        hist_lay.setContentsMargins(0, 0, 0, 0)
        hist_lay.setSpacing(4)
        hist_bar = QHBoxLayout()
        btn_refresh = QPushButton("刷新")
        btn_refresh.clicked.connect(self._load_history)
        btn_clear_hist = QPushButton("清空历史")
        btn_clear_hist.clicked.connect(self._clear_history)
        hist_bar.addWidget(btn_refresh)
        hist_bar.addWidget(btn_clear_hist)
        hist_bar.addStretch()
        hist_lay.addLayout(hist_bar)
        hist_lay.addWidget(self._history, 1)
        self._resp_tabs.addTab(hist_page, "历史")

        lay.addWidget(self._resp_tabs, 1)
        return card

    # ---------- 数据装载 ----------

    def refresh(self):
        self._load_envs()
        self._load_tree()
        self._load_history()

    def _load_envs(self):
        current = self._env_combo.currentData()
        self._env_combo.blockSignals(True)
        self._env_combo.clear()
        for env in self._store.list_environments():
            self._env_combo.addItem(env["name"], env["id"])
        index = self._env_combo.findData(current) if current else -1
        if index < 0:
            default = self._store.default_environment()
            index = self._env_combo.findData(default.get("id"))
        self._env_combo.setCurrentIndex(max(0, index))
        self._env_combo.blockSignals(False)

    def _load_tree(self):
        self._tree.clear()
        collections = self._store.list_collections()
        by_parent: Dict[str, List[dict]] = {}
        for col in collections:
            by_parent.setdefault(col.get("parent_id") or "", []).append(col)

        def add_collection(col: dict, parent_item):
            item = QTreeWidgetItem(parent_item, [col["name"], "", ""])
            item.setToolTip(0, col["name"])
            item.setData(0, Qt.ItemDataRole.UserRole, ("collection", col["id"]))
            item.setExpanded(True)
            for req in self._store.list_requests(col["id"]):
                label = "WS" if str(req.get("kind", "http")).lower() == "ws" else req["method"]
                sub = QTreeWidgetItem(item, [req["name"], label, ""])
                sub.setToolTip(0, f"{req['name']}  [{label}]")
                sub.setData(0, Qt.ItemDataRole.UserRole, ("request", req["id"]))
                color = "#00838f" if label == "WS" else _METHOD_COLORS.get(label)
                if color:
                    sub.setForeground(1, QColor(color))
            for child in by_parent.get(col["id"], []):
                add_collection(child, item)

        for col in by_parent.get("", []):
            add_collection(col, self._tree)

        orphans = [r for r in self._store.list_requests()
                   if not r.get("collection_id")
                   or r["collection_id"] not in {c["id"] for c in collections}]
        if orphans:
            root = QTreeWidgetItem(self._tree, ["未分组", "", ""])
            root.setData(0, Qt.ItemDataRole.UserRole, ("collection", ""))
            for req in orphans:
                sub = QTreeWidgetItem(root, [req["name"], req["method"], ""])
                sub.setToolTip(0, f"{req['name']}  [{req['method']}]")
                sub.setData(0, Qt.ItemDataRole.UserRole, ("request", req["id"]))
        self._apply_marks()

    def _mark_tree_result(self, result: RunResult):
        """把最近一次执行结果写进左侧树的「结果」列，一眼看出哪个接口挂了"""
        if result.kind == "ws":
            n = len((result.ws or {}).get("messages") or [])
            label = f"✔ {n}条" if result.ok else "✘ 失败"
        else:
            label = f"✔ {result.status}" if result.ok else f"✘ {result.status or '失败'}"
        key = str(result.request.get("id") or "") or f"name:{result.name}"
        self._marks[key] = (label, T.SUCCESS if result.ok else T.DANGER)
        self._apply_marks()

    def _apply_marks(self):
        def walk(item: QTreeWidgetItem):
            payload = item.data(0, Qt.ItemDataRole.UserRole)
            if payload and payload[0] == "request":
                mark = self._marks.get(payload[1]) or self._marks.get(f"name:{item.text(0)}")
                if mark:
                    item.setText(2, mark[0])
                    item.setForeground(2, QColor(mark[1]))
            for i in range(item.childCount()):
                walk(item.child(i))

        for i in range(self._tree.topLevelItemCount()):
            walk(self._tree.topLevelItem(i))

    # ---------- 选择与编辑 ----------

    def _on_select_request(self):
        items = self._tree.selectedItems()
        if not items:
            return
        payload = items[0].data(0, Qt.ItemDataRole.UserRole)
        if not payload:
            return
        if payload[0] == "collection":
            # 选中集合时以它为保存目标，否则「新建请求」会落到上一个请求的集合里
            self._current["collection_id"] = payload[1]
            self._current.setdefault("id", "")
            return
        defn = self._store.get_request(payload[1])
        if defn:
            self._load_defn(defn)

    def _load_defn(self, defn: Dict[str, Any]):
        """带保护的外壳：中途抛错也必须复位 _loading，否则后续断言清理会永久失效"""
        self._loading = True
        try:
            self._load_into(defn)
        except Exception as e:
            logger.warning(f"加载请求定义失败: {e}")
        finally:
            self._loading = False

    def _load_into(self, defn: Dict[str, Any]):
        self._current = dict(defn)
        self._name_input.setText(defn.get("name", ""))
        self._kind_combo.setCurrentIndex(1 if str(defn.get("kind", "http")).lower() == "ws" else 0)
        self._method_combo.setCurrentText(str(defn.get("method") or "GET").upper())
        self._url_input.setText(defn.get("url", ""))
        self._timeout_spin.setValue(float(defn.get("timeout") or 10.0))
        self._verify_chk.setChecked(bool(defn.get("verify", True)))
        self._redirect_chk.setChecked(bool(defn.get("follow_redirects", True)))
        self._params.load(defn.get("query") or {})
        self._headers.load(defn.get("headers") or {})
        body = defn.get("body") or ""
        self._body_input.setPlainText(
            json.dumps(body, ensure_ascii=False, indent=2) if isinstance(body, (dict, list))
            else str(body))
        self._body_type.setCurrentText(str(defn.get("body_type") or "none"))

        auth = defn.get("auth") or {}
        self._auth_type.setCurrentText(str(auth.get("type") or "none"))
        if auth.get("type") == "apikey":
            self._auth_a.setText(str(auth.get("name", "")))
            self._auth_b.setText(str(auth.get("value", "")))
        elif auth.get("type") == "basic":
            self._auth_a.setText(str(auth.get("user", "")))
            self._auth_b.setText(str(auth.get("pass", "")))
        else:
            self._auth_a.setText(str(auth.get("token", "")))
            self._auth_b.setText("")
        self._on_auth_changed()

        self._asserts.setRowCount(0)
        for item in defn.get("assertions") or []:
            if isinstance(item, str):
                item = {"type": "json", "path": item, "op": "exists", "value": ""}
            self._add_assert(item)
        self._extracts.setRowCount(0)
        for name, spec in (defn.get("extract") or {}).items():
            if isinstance(spec, str):
                spec = {"from": "json", "path": spec}
            self._add_extract(name, spec)

        messages = defn.get("messages") or []
        self._ws_messages.setPlainText("\n".join(
            json.dumps(m, ensure_ascii=False) if isinstance(m, (dict, list)) else str(m)
            for m in messages))
        expect = defn.get("expect") or {}
        self._ws_contains.setText(str(expect.get("contains", "")))
        self._ws_regex.setText(str(expect.get("regex", "")))
        self._ws_path.setText(str(expect.get("json_path", "")))
        self._ws_path_value.setText(str(expect.get("equals", "")))
        self._ws_count.setValue(int(expect.get("count") or 1))
        self._on_kind_changed()

    def _collect_defn(self) -> Dict[str, Any]:
        body_text = self._body_input.toPlainText().strip()
        body: Any = body_text
        if self._body_type.currentText() == "json" and body_text:
            try:
                body = json.loads(body_text)
            except Exception:
                body = body_text

        auth: Dict[str, Any] = {}
        atype = self._auth_type.currentText()
        if atype == "bearer":
            auth = {"type": "bearer", "token": self._auth_a.text().strip()}
        elif atype == "basic":
            auth = {"type": "basic", "user": self._auth_a.text().strip(),
                    "pass": self._auth_b.text()}
        elif atype == "apikey":
            auth = {"type": "apikey", "name": self._auth_a.text().strip(),
                    "value": self._auth_b.text()}

        assertions = []
        for row in range(self._asserts.rowCount()):
            kind = self._value(self._asserts, row, 0) or "json"
            path = self._value(self._asserts, row, 1)
            op = self._value(self._asserts, row, 2) or "eq"
            value = self._value(self._asserts, row, 3)
            if kind in ("json", "header") and not path:
                continue          # 未填路径的半行忽略
            item: Dict[str, Any] = {"type": kind, "op": op}
            if kind in ("json", "header"):
                item["path" if kind == "json" else "name"] = path
            if value:
                try:
                    item["value"] = json.loads(value)
                except Exception:
                    item["value"] = value
            assertions.append(item)

        extract: Dict[str, Any] = {}
        for row in range(self._extracts.rowCount()):
            name = self._value(self._extracts, row, 0)
            if not name:
                continue
            source = self._value(self._extracts, row, 1) or "json"
            spec = self._value(self._extracts, row, 2)
            if source == "json":
                extract[name] = {"from": "json", "path": spec}
            elif source == "header":
                extract[name] = {"from": "header", "name": spec}
            elif source == "regex":
                extract[name] = {"from": "regex", "pattern": spec}
            else:
                extract[name] = {"from": source}

        messages: List[Any] = []
        for line in self._ws_messages.toPlainText().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                messages.append(json.loads(line))
            except Exception:
                messages.append(line)
        expect: Dict[str, Any] = {}
        if self._ws_contains.text().strip():
            expect["contains"] = self._ws_contains.text().strip()
        if self._ws_regex.text().strip():
            expect["regex"] = self._ws_regex.text().strip()
        if self._ws_path.text().strip():
            expect["json_path"] = self._ws_path.text().strip()
            if self._ws_path_value.text().strip():
                expect["equals"] = self._ws_path_value.text().strip()
        if self._ws_count.value() > 1:
            expect["count"] = self._ws_count.value()

        defn = {
            "id": self._current.get("id", ""),
            "collection_id": self._current.get("collection_id", ""),
            "name": self._name_input.text().strip() or "未命名请求",
            "kind": "ws" if self._kind_combo.currentIndex() == 1 else "http",
            "method": self._method_combo.currentText().strip().upper() or "GET",
            "url": self._url_input.text().strip(),
            "headers": self._headers.to_dict(),
            "query": self._params.to_dict(),
            "body": body,
            "body_type": self._body_type.currentText(),
            "auth": auth,
            "timeout": self._timeout_spin.value(),
            "verify": self._verify_chk.isChecked(),
            "follow_redirects": self._redirect_chk.isChecked(),
            "assertions": assertions,
            "extract": extract,
            "messages": messages,
            "expect": expect,
            "sort": self._current.get("sort", 0),
            "tags": self._current.get("tags", ""),
            "notes": self._current.get("notes", ""),
        }
        return defn

    @staticmethod
    def _cell(table: QTableWidget, row: int, col: int) -> str:
        item = table.item(row, col)
        return item.text().strip() if item else ""

    @classmethod
    def _value(cls, table: QTableWidget, row: int, col: int) -> str:
        """读取单元格内容，兼容 QComboBox 作为 cellWidget 的列"""
        widget = table.cellWidget(row, col)
        if isinstance(widget, QComboBox):
            return widget.currentText().strip()
        return cls._cell(table, row, col)

    def _add_assert(self, spec: Optional[dict] = None):
        row = self._asserts.rowCount()
        self._asserts.insertRow(row)
        kind_box = QComboBox()
        kind_box.setEditable(True)
        kind_box.addItems(_ASSERT_TYPES + ["ws"])
        kind_box.setCurrentText((spec or {}).get("type", "json"))
        self._asserts.setCellWidget(row, 0, kind_box)
        op_box = QComboBox()
        op_box.setEditable(True)
        op_box.addItems(_ASSERT_OPS)
        op_box.setCurrentText((spec or {}).get("op", "eq"))
        self._asserts.setCellWidget(row, 2, op_box)
        self._asserts.setItem(row, 1, QTableWidgetItem(str((spec or {}).get("path")
                                                            or (spec or {}).get("name") or "")))
        value = (spec or {}).get("value", "")
        self._asserts.setItem(row, 3, QTableWidgetItem(
            "" if value == "" else (json.dumps(value, ensure_ascii=False)
                                     if isinstance(value, (dict, list)) else str(value))))

    def _add_extract(self, name: str = "", spec: Optional[dict] = None):
        row = self._extracts.rowCount()
        self._extracts.insertRow(row)
        self._extracts.setItem(row, 0, QTableWidgetItem(name))
        source_box = QComboBox()
        source_box.addItems(_EXTRACT_SOURCES)
        source_box.setCurrentText(str((spec or {}).get("from", "json")))
        self._extracts.setCellWidget(row, 1, source_box)
        detail = (spec or {}).get("path") or (spec or {}).get("name") \
            or (spec or {}).get("pattern") or ""
        self._extracts.setItem(row, 2, QTableWidgetItem(str(detail)))

    @staticmethod
    def _del_rows(table: QTableWidget):
        rows = sorted({i.row() for i in table.selectedIndexes()}, reverse=True)
        for row in rows:
            table.removeRow(row)

    def _on_auth_changed(self):
        atype = self._auth_type.currentText()
        labels = {"none": ("", ""), "bearer": ("Token", ""), "basic": ("用户名", "密码"),
                  "apikey": ("Header 名", "Header 值")}
        a, b = labels.get(atype, ("", ""))
        self._auth_a.setPlaceholderText(a)
        self._auth_b.setPlaceholderText(b)
        self._auth_a.setEnabled(bool(a))
        self._auth_b.setEnabled(bool(b))

    def _on_kind_changed(self):
        is_ws = self._kind_combo.currentIndex() == 1
        self._method_combo.setEnabled(not is_ws)
        self._params.setEnabled(not is_ws)
        self._body_type.setEnabled(not is_ws)
        self._body_input.setEnabled(not is_ws)
        self._redirect_chk.setEnabled(not is_ws)
        self._tabs.setCurrentIndex(6 if is_ws else 0)
        self._url_input.setPlaceholderText(
            "ws://{{host}}:8080/ws  （支持 {{变量}} 占位符）" if is_ws
            else "http://{{host}}:8080/api/search  （支持 {{变量}} 占位符）")
        if is_ws and not self._loading:
            # 状态码/耗时类断言对 WebSocket 无意义，留着只会误判失败
            for row in reversed(range(self._asserts.rowCount())):
                if self._value(self._asserts, row, 0) in ("status", "time", "size", "ok", "header"):
                    self._asserts.removeRow(row)
            if self._asserts.rowCount() == 0:
                self._add_assert({"type": "ws", "op": "matched"})
        elif not is_ws and not self._loading:
            for row in reversed(range(self._asserts.rowCount())):
                if self._value(self._asserts, row, 0) == "ws":
                    self._asserts.removeRow(row)

    def _format_body(self):
        text = self._body_input.toPlainText().strip()
        if not text:
            return
        try:
            self._body_input.setPlainText(json.dumps(json.loads(text), ensure_ascii=False, indent=2))
        except Exception as e:
            QMessageBox.warning(self, "JSON 无效", str(e))

    # ---------- 执行 ----------

    def _make_runner(self, context: Optional[Dict[str, Any]] = None) -> ApiRunner:
        env_id = self._env_combo.currentData()
        env = next((e for e in self._store.list_environments() if e["id"] == env_id),
                   self._store.default_environment())
        # context 必须原样传入（空 dict 也一样），ApiRunner 会把提取变量写回同一个对象
        return ApiRunner(env=env.get("variables") or {}, context=context,
                         store=self._store, env_name=env.get("name", ""))

    def _send(self):
        if self._worker and self._worker.isRunning():
            self._status.setText("上一个请求还在执行…")
            return
        defn = self._collect_defn()
        if not defn["url"]:
            QMessageBox.information(self, "提示", "请先填写请求 URL")
            return
        self._btn_send.setEnabled(False)
        self._status.setText("请求中…")
        self._lbl_running.setText(f"执行中 · {self._env_combo.currentText()}")
        self._runner = self._make_runner(self._ctx)
        self._worker = _ApiWorker(self._runner, [defn])
        # 必须连到绑定方法：连 lambda 会在子线程里直接执行，等于跨线程改控件
        self._worker.done.connect(self._on_result)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_worker_finished)
        self._worker.start()

    def _on_progress(self, idx: int, total: int, name: str, ok: bool):
        self._status.setText(f"[{idx}/{total}] {'✔' if ok else '✘'} {name}")
        self._lbl_running.setText(f"集合执行中 {idx}/{total}")

    def _on_worker_finished(self):
        """子线程结束后恢复按钮（由 finished 信号排队到 UI 线程执行）"""
        self._btn_send.setEnabled(True)
        self._btn_run_collection.setEnabled(True)
        self._lbl_running.setText("")

    def _on_result(self, result):
        self._lbl_running.setText("")
        if isinstance(result, list):
            self._render_collection_results(result)
            return
        self._last_result = result
        self._render_result(result)
        self._mark_tree_result(result)
        self._load_history()
        self._status.setText(f"{result.name}：{result.message()}")

    def _render_result(self, result: RunResult):
        resp = result.response
        if result.kind == "ws":
            messages = result.ws.get("messages") or []
            self._set_chip(self._lbl_status,
                           f"WS {len(messages)} 条" if messages else "连接失败",
                           T.SUCCESS if messages else T.DANGER)
            self._set_chip(self._lbl_ms, f"{result.ms:.0f} ms")
            self._set_chip(self._lbl_size, self._human_size(result.size))
            pretty = []
            for msg in messages:
                try:
                    pretty.append(json.dumps(json.loads(msg), ensure_ascii=False, indent=2))
                except Exception:
                    pretty.append(msg)
            self._resp_body.setPlainText("\n\n".join(pretty)
                                         or (result.error or "（无响应）"))
            self._resp_headers.setPlainText(
                f"WebSocket 收到 {len(messages)} 条消息"
                + (f"\n错误: {result.error}" if result.error else ""))
        elif resp is not None:
            self._set_chip(self._lbl_status, f"HTTP {resp.status} {resp.reason}".strip(),
                           T.SUCCESS if resp.ok else T.DANGER)
            self._set_chip(self._lbl_ms, f"{resp.ms:.0f} ms")
            self._set_chip(self._lbl_size, self._human_size(resp.size))
            body = resp.text
            data = resp.json()
            if data is not None:
                body = json.dumps(data, ensure_ascii=False, indent=2)
            self._resp_body.setPlainText(body if len(body) < 500_000 else body[:500_000] + "…")
            self._resp_headers.setPlainText("\n".join(
                f"{resp.header_names.get(k, k)}: {v}" for k, v in resp.headers.items()))
        else:
            # HTTP 连接层失败：没有响应对象，直接把原因摊开
            self._set_chip(self._lbl_status, "请求失败", T.DANGER)
            self._set_chip(self._lbl_ms, f"{result.ms:.0f} ms")
            self._set_chip(self._lbl_size, "0 B")
            self._resp_body.setPlainText(result.error or "请求未成功")
            self._resp_headers.setPlainText("（无响应头）")

        self._resp_asserts.setRowCount(0)
        for a in result.assertions:
            row = self._resp_asserts.rowCount()
            self._resp_asserts.insertRow(row)
            mark = QTableWidgetItem("✔ 通过" if a.passed else "✘ 失败")
            mark.setForeground(QColor("#16a34a" if a.passed else T.DANGER))
            self._resp_asserts.setItem(row, 0, mark)
            self._resp_asserts.setItem(row, 1, QTableWidgetItem(a.expr))
            self._resp_asserts.setItem(row, 2, QTableWidgetItem(a.op))
            self._resp_asserts.setItem(row, 3, QTableWidgetItem(str(a.expected)))
            self._resp_asserts.setItem(row, 4, QTableWidgetItem(
                a.message or f"实际: {a.actual}"))
        total = len(result.assertions)
        passed = sum(1 for a in result.assertions if a.passed)
        if not total:
            self._set_chip(self._lbl_assert, "无断言")
        else:
            self._set_chip(self._lbl_assert, f"断言 {passed}/{total}",
                           T.SUCCESS if passed == total else T.DANGER)

        context = dict(self._ctx)
        self._resp_vars.setPlainText(json.dumps(context, ensure_ascii=False,
                                                indent=2, default=str) or "（无）")

    @staticmethod
    def _human_size(size: int) -> str:
        size = int(size or 0)
        if size < 1024:
            return f"{size} B"
        if size < 1024 * 1024:
            return f"{size / 1024:.1f} KB"
        return f"{size / 1024 / 1024:.1f} MB"

    def _render_collection_results(self, results: List[RunResult]):
        ok = sum(1 for r in results if r.ok)
        self._set_chip(self._lbl_status, f"集合 {ok}/{len(results)}",
                       T.SUCCESS if ok == len(results) else T.DANGER)
        self._status.setText(f"集合执行完成：{ok}/{len(results)} 通过")
        for res in results:                      # 逐个标到左侧树，定位失败接口
            self._mark_tree_result(res)
        summary = ["# 接口集合执行结果", ""]
        for idx, res in enumerate(results, start=1):
            summary.append(f"{idx}. {'✔' if res.ok else '✘'} {res.name} — {res.message()}")
        self._resp_body.setPlainText("\n".join(summary))
        self._resp_asserts.setRowCount(0)
        for res in results:
            for a in res.assertions:
                row = self._resp_asserts.rowCount()
                self._resp_asserts.insertRow(row)
                mark = QTableWidgetItem("✔" if a.passed else "✘")
                mark.setForeground(QColor("#2e7d32" if a.passed else "#c62828"))
                self._resp_asserts.setItem(row, 0, mark)
                self._resp_asserts.setItem(row, 1, QTableWidgetItem(f"{res.name} · {a.expr}"))
                self._resp_asserts.setItem(row, 2, QTableWidgetItem(a.op))
                self._resp_asserts.setItem(row, 3, QTableWidgetItem(str(a.expected)))
                self._resp_asserts.setItem(row, 4, QTableWidgetItem(a.message or str(a.actual)))
        self._load_tree()
        self._load_history()

    def _run_collection(self):
        items = self._selected_collection_requests()
        if not items:
            QMessageBox.information(self, "提示", "请在左侧选中一个集合（或含请求的集合）")
            return
        if self._worker and self._worker.isRunning():
            return
        self._status.setText(f"执行集合中的 {len(items)} 个请求…")
        self._btn_run_collection.setEnabled(False)
        self._ctx = {}
        self._runner = self._make_runner(self._ctx)
        self._worker = _ApiWorker(self._runner, items, collection=True)
        self._worker.progress.connect(self._on_progress)
        self._worker.done.connect(self._on_result)
        self._worker.finished.connect(self._on_worker_finished)
        self._worker.start()

    def _selected_collection_requests(self) -> List[Dict[str, Any]]:
        items = self._tree.selectedItems()
        if not items:
            return []
        payload = items[0].data(0, Qt.ItemDataRole.UserRole)
        if not payload:
            return []
        if payload[0] == "request":
            defn = self._store.get_request(payload[1])
            return [defn] if defn else []
        return self._collection_requests(payload[1])

    def _collection_requests(self, cid: str) -> List[Dict[str, Any]]:
        """集合内请求，含子集合（按树顺序）"""
        if not cid:
            return self._store.list_requests()
        out = list(self._store.list_requests(cid))
        children = [c for c in self._store.list_collections()
                    if c.get("parent_id") == cid]
        for child in children:
            out.extend(self._collection_requests(child["id"]))
        return out

    # ---------- 保存 / 用例打通 ----------

    def _save_request(self):
        defn = self._collect_defn()
        if not defn["url"]:
            QMessageBox.information(self, "提示", "URL 不能为空")
            return False
        if defn.get("id") and self._store.get_request(defn["id"]):
            self._store.update_request(defn["id"], defn)
        else:
            if not defn["collection_id"]:
                first = self._tree.currentItem()
                payload = first.data(0, Qt.ItemDataRole.UserRole) if first else None
                if payload and payload[0] == "collection":
                    defn["collection_id"] = payload[1]
                elif payload and payload[0] == "request":
                    parent = self._store.get_request(payload[1])
                    defn["collection_id"] = (parent or {}).get("collection_id", "")
            defn["id"] = self._store.create_request(defn)
            self._current = defn
        self._load_tree()
        self._status.setText(f"已保存：{defn['name']}")
        self.request_saved.emit(defn)
        return True

    def _save_as_case(self):
        """把当前请求转成用例（API_REQUEST / API_WS 步骤），进入既有执行与报告链路"""
        if not self._db:
            QMessageBox.warning(self, "提示", "未连接用例库")
            return
        defn = self._collect_defn()
        if not defn["url"]:
            QMessageBox.information(self, "提示", "URL 不能为空")
            return
        name, ok = QInputDialog.getText(self, "存为用例", "用例名称:",
                                        text=f"接口测试-{defn['name']}")
        if not ok or not name.strip():
            return

        from core.testcase.model import Priority, TestCase, TestStep

        step_type_name = "api_ws" if defn["kind"] == "ws" else "api_request"
        from core.testcase.model import StepType
        params = {k: v for k, v in defn.items()
                  if k in ("method", "url", "headers", "query", "body", "body_type",
                           "auth", "timeout", "verify", "follow_redirects",
                           "assertions", "extract", "messages", "expect")}
        # 记下当前变量环境，用例在「测试用例」页执行时才不会退回默认环境
        params["env"] = self._env_combo.currentText()
        case = TestCase(name=name.strip(), description="接口测试用例（由接口测试面板生成）",
                        category="接口测试", priority=Priority.P1)
        case.steps = [TestStep(step_type=StepType(step_type_name),
                               description=f"{defn['method']} {defn['url']}"
                               if defn["kind"] != "ws" else f"WS {defn['url']}",
                               params=params, timeout=float(defn.get("timeout") or 10.0))]
        if self._db.save_case(case):
            self._status.setText(f"已生成用例：{case.name}（可在「测试用例」页执行）")
            QMessageBox.information(self, "已生成", f"用例「{case.name}」已写入用例库")
        else:
            QMessageBox.warning(self, "失败", "用例写入失败")

    # ---------- 树操作 ----------

    def _new_collection(self):
        name, ok = QInputDialog.getText(self, "新建集合", "集合名称:")
        if ok and name.strip():
            parent = ""
            items = self._tree.selectedItems()
            if items:
                payload = items[0].data(0, Qt.ItemDataRole.UserRole)
                if payload and payload[0] == "collection":
                    parent = payload[1]
            self._store.create_collection(name.strip(), parent)
            self._load_tree()

    def _new_request(self):
        cid = ""
        items = self._tree.selectedItems()
        if items:
            payload = items[0].data(0, Qt.ItemDataRole.UserRole)
            if payload:
                cid = payload[1] if payload[0] == "collection" else \
                    (self._store.get_request(payload[1]) or {}).get("collection_id", "")
        self._load_defn({"id": "", "collection_id": cid, "name": "新建请求",
                         "method": "GET", "url": "", "headers": {}, "query": {},
                         "body": "", "body_type": "none", "auth": {},
                         "timeout": 10.0, "verify": True, "follow_redirects": True,
                         "assertions": [{"type": "status", "op": "eq", "value": 200}],
                         "extract": {}, "messages": [], "expect": {}, "kind": "http"})
        self._url_input.setFocus()

    def _tree_menu(self, pos):
        item = self._tree.itemAt(pos)
        if not item:
            return
        payload = item.data(0, Qt.ItemDataRole.UserRole)
        if not payload:
            return
        menu = QMenu(self)
        kind, ident = payload
        if kind == "collection":
            menu.addAction("在此新建请求", lambda: (self._tree.setCurrentItem(item),
                                                    self._new_request()))
            menu.addAction("新建子集合", lambda: self._sub_collection(ident))
            menu.addSeparator()
            menu.addAction("重命名", lambda: self._rename_collection(ident, item))
            menu.addAction("删除集合", lambda: self._delete_collection(ident))
        else:
            menu.addAction("重命名", lambda: self._rename_request(ident, item))
            menu.addAction("复制请求", lambda: self._duplicate_request(ident))
            menu.addSeparator()
            menu.addAction("删除请求", lambda: self._delete_request(ident))
        menu.exec(self._tree.mapToGlobal(pos))

    def _sub_collection(self, parent_id: str):
        name, ok = QInputDialog.getText(self, "新建子集合", "集合名称:")
        if ok and name.strip():
            self._store.create_collection(name.strip(), parent_id)
            self._load_tree()

    def _rename_collection(self, cid: str, item: QTreeWidgetItem):
        name, ok = QInputDialog.getText(self, "重命名", "集合名称:", text=item.text(0))
        if ok and name.strip():
            self._store.rename_collection(cid, name.strip())
            self._load_tree()

    def _delete_collection(self, cid: str):
        if QMessageBox.question(self, "确认", "删除集合及其中的请求？") \
                == QMessageBox.StandardButton.Yes:
            self._store.delete_collection(cid)
            self._load_tree()

    def _rename_request(self, rid: str, item: QTreeWidgetItem):
        name, ok = QInputDialog.getText(self, "重命名", "请求名称:", text=item.text(0))
        if not ok or not name.strip():
            return
        defn = self._store.get_request(rid) or {}
        defn["name"] = name.strip()
        self._store.update_request(rid, defn)
        self._load_tree()

    def _duplicate_request(self, rid: str):
        defn = self._store.get_request(rid) or {}
        defn = dict(defn)
        defn.pop("id", None)
        defn["name"] = f"{defn.get('name', '请求')} 副本"
        self._store.create_request(defn)
        self._load_tree()

    def _delete_request(self, rid: str):
        if QMessageBox.question(self, "确认", "删除该请求及其历史？") \
                == QMessageBox.StandardButton.Yes:
            self._store.delete_request(rid)
            if self._current.get("id") == rid:
                self._current = {}
            self._load_tree()

    # ---------- 导入导出 ----------

    def _import_curl(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("从 cURL 导入")
        dialog.resize(620, 260)
        lay = QVBoxLayout(dialog)
        lay.addWidget(QLabel("粘贴 cURL 命令："))
        edit = QPlainTextEdit()
        edit.setPlaceholderText("curl -X POST 'http://127.0.0.1:8080/api' -H 'Content-Type: application/json' -d '{...}'")
        lay.addWidget(edit)
        row = QHBoxLayout()
        row.addStretch()
        ok_btn = QPushButton("导入")
        cancel = QPushButton("取消")
        row.addWidget(ok_btn)
        row.addWidget(cancel)
        lay.addLayout(row)
        ok_btn.clicked.connect(lambda: (self._apply_curl(edit.toPlainText()), dialog.accept()))
        cancel.clicked.connect(dialog.reject)
        dialog.exec()

    def _apply_curl(self, text: str) -> Optional[Dict[str, Any]]:
        """把 cURL 文本解析并装载到编辑器，返回解析结果"""
        try:
            defn = parse_curl(text)
        except Exception as e:
            QMessageBox.warning(self, "解析失败", str(e))
            return None
        if not defn.get("name"):
            defn["name"] = f"{defn.get('method', 'GET')} {defn.get('url', '')}"[:40]
        items = self._tree.selectedItems()
        if items:
            payload = items[0].data(0, Qt.ItemDataRole.UserRole)
            if payload:
                defn["collection_id"] = payload[1] if payload[0] == "collection" else \
                    (self._store.get_request(payload[1]) or {}).get("collection_id", "")
        self._load_defn({**defn, "id": "", "assertions": [
            {"type": "status", "op": "eq", "value": 200}], "extract": {}})
        self._status.setText(f"已导入 cURL：{defn['name']}（未保存）")
        return defn

    def _import_postman(self):
        path, _ = QFileDialog.getOpenFileName(self, "导入 Postman Collection",
                                              "", "JSON (*.json)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            stats = self._store.import_postman(data)
            self._load_tree()
            self._status.setText(
                f"Postman 导入完成：{stats['collections']} 个集合 / {stats['requests']} 个请求")
        except Exception as e:
            QMessageBox.warning(self, "导入失败", str(e))

    def _export_json(self):
        path, _ = QFileDialog.getSaveFileName(self, "导出接口库", "api_lab.json",
                                              "JSON (*.json)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self._store.export_json(), fh, ensure_ascii=False, indent=2)
            self._status.setText(f"已导出：{path}")
        except Exception as e:
            QMessageBox.warning(self, "导出失败", str(e))

    # ---------- 其它 ----------

    def _open_env_dialog(self):
        dlg = _EnvDialog(self._store, self)
        dlg.exec()
        self._load_envs()

    def _load_history(self):
        rid = self._current.get("id", "")
        rows = self._store.list_history(rid or None, limit=80)
        self._history.setRowCount(0)
        for item in rows:
            row = self._history.rowCount()
            self._history.insertRow(row)
            self._history.setItem(row, 0, QTableWidgetItem(
                time.strftime("%m-%d %H:%M:%S", time.localtime(item["ts"]))))
            self._history.setItem(row, 1, QTableWidgetItem(item.get("name", "")))
            self._history.setItem(row, 2, QTableWidgetItem(str(item.get("status") or "")))
            self._history.setItem(row, 3, QTableWidgetItem(f"{item.get('ms', 0):.0f}ms"))
            self._history.setItem(row, 4, QTableWidgetItem(f"{item.get('size', 0)}B"))
            mark = QTableWidgetItem("通过" if item.get("ok") else "失败")
            mark.setForeground(QColor("#2e7d32" if item.get("ok") else "#c62828"))
            self._history.setItem(row, 5, mark)

    def _clear_history(self):
        self._store.clear_history()
        self._load_history()

    def _clear_context(self):
        self._ctx = {}
        self._resp_vars.setPlainText("（已清空）")
        self._status.setText("上下文变量已清空")

    def _reload_current(self):
        if self._current.get("id"):
            defn = self._store.get_request(self._current["id"])
            if defn:
                self._load_defn(defn)
