"""Main window: add panel on the left, download list on the right."""
import os
import threading
from collections import defaultdict
from typing import Dict, List, Set

from PySide6.QtCore import QObject, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QGuiApplication, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QDockWidget, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
    QPlainTextEdit, QSpinBox, QSplitter, QStyle, QTableView, QToolBar, QVBoxLayout,
    QWidget,
)

from core.browser_link import BrowserLink
from core.config import Config, get_domains, save_config
from core.download_engine import DownloadEngine
from core.local_index import is_page_only
from core.pixiv import is_session
from core.politeness import MAX_WORKERS
from core.resolver import LinkInfo, ResolveError, Resolver, parse_link, url_key
from core.secret_store import load_secret, save_secret
from core.task_store import (
    DONE, DOWNLOADING, FAILED, MISSING, PAUSED, PREVIEW_ONLY, QUEUED, Task, TaskStore,
)

from .add_panel import AddPanel
from .models import (
    COL_ARTIST, COL_NAME, COL_NOTE, COL_PATH, COL_POST, COL_PROGRESS, COL_SIZE,
    COL_SPEED, COL_STATUS, ProgressDelegate, TaskFilterProxy, TaskTableModel, TaskRole,
    human_size,
)
from .settings_dialog import SettingsDialog

FILTERS = [
    ("全部任务", None),
    ("未完成（等待 / 下载中 / 暂停）", [QUEUED, DOWNLOADING, PAUSED]),
    ("下载中", [DOWNLOADING]),
    ("失败", [FAILED]),
    ("服务器无此文件", [MISSING]),
    ("失败 + 服务器无此文件", [FAILED, MISSING]),
    ("已完成", [DONE]),
]


class _Bridge(QObject):
    log = Signal(str)
    done = Signal(list, str)
    ask_adult = Signal()
    ask_browser = Signal(object)  # a dict for the answer; Signal(dict) would copy it
    page_from_browser = Signal(str, str)  # address, Pixiv session or ""


class MainWindow(QMainWindow):
    def __init__(self, config: Config, store: TaskStore):
        super().__init__()
        self.config = config
        self.store = store
        self.resolver = Resolver(lambda: self.config)
        self.engine = DownloadEngine(store, lambda: self.config,
                                     self.resolver.relay)
        self._was_busy = False
        self._refreshing = False
        self._bridge = _Bridge()
        self._bridge.log.connect(self._log)
        self._bridge.done.connect(self._on_refresh_done)
        # The asking worker thread waits until the question is answered.
        self._bridge.ask_adult.connect(self._ask_adult, Qt.BlockingQueuedConnection)
        self.resolver.booth.confirm_adult = self._confirm_adult
        self.resolver.pixiv.set_session(load_secret("pixiv_session"))
        self._bridge.ask_browser.connect(self._ask_browser, Qt.BlockingQueuedConnection)
        self._bridge.page_from_browser.connect(self._on_page_from_browser)
        self.browser_link = None

        self.setWindowTitle("ArchiveLoader")
        self.resize(1400, 820)

        self.model = TaskTableModel(self)
        self.proxy = TaskFilterProxy(self)
        self.proxy.setSourceModel(self.model)

        self.add_panel = AddPanel(self.resolver)
        self.add_panel.tasks_ready.connect(self._on_tasks_ready)
        self.add_panel.log_message.connect(self._log)

        splitter = QSplitter(Qt.Horizontal)
        splitter.addWidget(self.add_panel)
        splitter.addWidget(self._build_download_area())
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([500, 900])
        self.setCentralWidget(splitter)

        self._build_toolbar()
        self._build_menu()
        self._build_log_dock()
        self.status_label = QLabel()
        self.statusBar().addPermanentWidget(self.status_label)

        recovered = self.store.recover_interrupted(resume=self.config.auto_resume)
        self.model.set_tasks(self.store.all_tasks())
        if recovered and not self.config.auto_resume:
            self._log(f"有 {recovered} 个上次未完成的任务，已暂停。点击“全部开始”继续下载。")
        elif recovered:
            self._log(f"继续上次未完成的 {recovered} 个任务。")
        self.engine.start()
        try:
            self.browser_link = BrowserLink(
                self._page_from_browser, self._confirm_browser,
                lambda: load_secret("browser_key"), lambda key: save_secret("browser_key", key))
        except OSError as error:
            self._log(f"浏览器插件暂时连不上本程序（可能已经开了一个 ArchiveLoader）：{error}")

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._refresh)
        self.timer.start(400)
        self._refresh()

    # ============================================================ layout
    def _build_download_area(self) -> QWidget:
        area = QWidget()
        layout = QVBoxLayout(area)
        layout.setContentsMargins(0, 0, 0, 0)

        bar = QHBoxLayout()
        title = QLabel("下载列表")
        title.setObjectName("stepTitle")
        self.filter_combo = QComboBox()
        for text, statuses in FILTERS:
            self.filter_combo.addItem(text, statuses)
        self.filter_combo.currentIndexChanged.connect(
            lambda: self.proxy.set_statuses(self.filter_combo.currentData()))
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索文件名 / 帖子 / 作者 / 错误")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self.proxy.set_text)
        bar.addWidget(title)
        bar.addStretch(1)
        bar.addWidget(QLabel("显示："))
        bar.addWidget(self.filter_combo)
        bar.addWidget(self.search_edit, 1)

        table = QTableView()
        table.setModel(self.proxy)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        table.setSortingEnabled(True)
        table.sortByColumn(-1, Qt.AscendingOrder)
        table.setAlternatingRowColors(True)
        table.setWordWrap(False)
        table.verticalHeader().setVisible(False)
        table.verticalHeader().setDefaultSectionSize(26)
        table.setItemDelegateForColumn(COL_PROGRESS, ProgressDelegate(table))
        table.setContextMenuPolicy(Qt.CustomContextMenu)
        table.customContextMenuRequested.connect(self._context_menu)
        table.doubleClicked.connect(self._open_row)
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        for col, width in ((COL_STATUS, 110), (COL_NAME, 250), (COL_PROGRESS, 100),
                           (COL_SIZE, 130), (COL_SPEED, 85), (COL_NOTE, 230),
                           (COL_POST, 240), (COL_ARTIST, 110), (COL_PATH, 260)):
            header.resizeSection(col, width)
        header.setStretchLastSection(True)
        self.table = table

        layout.addLayout(bar)
        layout.addWidget(table, 1)
        return area

    def _build_toolbar(self) -> None:
        toolbar = QToolBar("操作")
        toolbar.setMovable(False)
        toolbar.setIconSize(QSize(16, 16))
        toolbar.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.addToolBar(toolbar)

        def action(text, slot, tip="", shortcut=None, icon=None):
            act = QAction(text, self)
            if icon is not None:
                act.setIcon(self.style().standardIcon(icon))
            act.triggered.connect(slot)
            if tip:
                act.setToolTip(tip)
            if shortcut:
                act.setShortcut(shortcut)
            toolbar.addAction(act)
            return act

        self.act_start = action("全部开始", self._start_all, "继续所有已暂停的任务",
                                icon=QStyle.SP_MediaPlay)
        self.act_pause = action("全部暂停", self._pause_all,
                                "暂停所有等待中和下载中的任务（已下载部分会保留）",
                                icon=QStyle.SP_MediaPause)
        toolbar.addSeparator()
        self.act_retry = action("重试失败", self._retry_failed,
                                "只重新下载失败的文件（不包括“服务器无此文件”）",
                                icon=QStyle.SP_BrowserReload)
        action("清除已完成", self._clear_done, "把已完成的任务从列表移除（文件保留）",
               icon=QStyle.SP_DialogResetButton)
        toolbar.addSeparator()
        toolbar.addWidget(QLabel(" 同时下载 "))
        self.workers_spin = QSpinBox()
        self.workers_spin.setRange(1, MAX_WORKERS)
        self.workers_spin.setValue(self.config.max_workers)
        self.workers_spin.valueChanged.connect(self._set_workers)
        toolbar.addWidget(self.workers_spin)
        toolbar.addWidget(QLabel(" 个 "))
        toolbar.addSeparator()
        action("打开下载目录", self._open_root, icon=QStyle.SP_DirOpenIcon)
        action("设置", self._open_settings, icon=QStyle.SP_FileDialogDetailedView)

    def _build_menu(self) -> None:
        menu = self.menuBar()
        file_menu = menu.addMenu("文件")
        file_menu.addAction("打开下载目录").triggered.connect(self._open_root)
        file_menu.addSeparator()
        quit_act = file_menu.addAction("退出")
        quit_act.setShortcut(QKeySequence.Quit)
        quit_act.triggered.connect(self.close)

        task_menu = menu.addMenu("任务")
        task_menu.addAction("全部开始").triggered.connect(self._start_all)
        task_menu.addAction("全部暂停").triggered.connect(self._pause_all)
        task_menu.addAction("重试所有失败的文件").triggered.connect(self._retry_failed)
        task_menu.addAction("重新获取下载地址，重试所有失败和“服务器无此文件”").triggered.connect(
            self._retry_missing)
        task_menu.addSeparator()
        task_menu.addAction("清除已完成").triggered.connect(self._clear_done)

        account_menu = menu.addMenu("账号")
        account_menu.addAction("登录 Pixiv……").triggered.connect(self._login_pixiv)
        self.logout_action = account_menu.addAction("退出 Pixiv 登录")
        self.logout_action.triggered.connect(lambda: self._set_pixiv_session(""))
        self.logout_action.setEnabled(self.resolver.pixiv.logged_in)
        account_menu.addSeparator()
        account_menu.addAction("断开浏览器插件").triggered.connect(self._disconnect_browser)

        menu.addMenu("设置").addAction("打开设置……").triggered.connect(self._open_settings)
        help_menu = menu.addMenu("帮助")
        help_menu.addAction("使用说明").triggered.connect(self._show_help)

    def _build_log_dock(self) -> None:
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        dock = QDockWidget("日志", self)
        dock.setObjectName("logDock")
        dock.setWidget(self.log_view)
        dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable)
        self.addDockWidget(Qt.BottomDockWidgetArea, dock)
        self.resizeDocks([dock], [150], Qt.Vertical)

    # ======================================================== refreshing
    def _log(self, text: str) -> None:
        if not text.startswith("["):
            from time import strftime
            text = f"[{strftime('%H:%M:%S')}] {text}"
        self.log_view.appendPlainText(text)

    def _refresh(self) -> None:
        changed, live, logs = self.engine.poll()
        if changed:
            self.model.update_tasks(self.store.get_many(changed))
        speed = self.model.set_live(live)
        for line in logs:
            self.log_view.appendPlainText(line)

        counts = self.store.counts()
        total = sum(counts.values())
        busy = counts[QUEUED] + counts[DOWNLOADING]
        parts = [f"共 {total}", f"已完成 {counts[DONE]}", f"下载中 {counts[DOWNLOADING]}",
                 f"等待 {counts[QUEUED]}", f"暂停 {counts[PAUSED]}",
                 f"失败 {counts[FAILED]}", f"服务器无此文件 {counts[MISSING]}"]
        if speed:
            parts.append(f"速度 {human_size(speed)}/s")
        self.status_label.setText("   |   ".join(parts))
        self.act_retry.setText(f"重试失败（{counts[FAILED]}）")
        self.act_retry.setEnabled(counts[FAILED] > 0)

        if self._was_busy and busy == 0:
            message = f"本轮下载结束：已完成 {counts[DONE]}，失败 {counts[FAILED]}"
            if counts[MISSING]:
                message += f"，服务器无此文件 {counts[MISSING]}"
            if counts[FAILED]:
                message += "。可点击“重试失败”只重新下载失败的文件。"
            self._log(message)
            self.statusBar().showMessage(message, 15000)
            QApplication.alert(self)
        self._was_busy = busy > 0

    def _on_tasks_ready(self, items: List[Dict], renames: List) -> None:
        if renames:
            changed = self.store.apply_renames(renames)
            if changed:
                found = self.store.get_many(changed)
                self.model.update_tasks(found)
                self.model.remove_ids(set(changed) - {t.id for t in found})
            folders = sum(1 for old, _ in renames if os.path.isdir(_))
            files = len(renames) - folders
            parts = []
            if folders:
                parts.append(f"{folders} 个文件夹")
            if files:
                parts.append(f"{files} 个文件")
            self._log(f"已按新命名规则改名：{'、'.join(parts)}（{os.path.basename(renames[0][1])}）")
        new_ids, existing = self.store.add_tasks(items)
        new_tasks = self.store.get_many(new_ids)
        if new_tasks:
            self.model.add_tasks(new_tasks)
        if existing:
            # Re-adding a post retries its unfinished files.
            self.engine.queue(existing, [FAILED, PAUSED])
            self.model.update_tasks(self.store.get_many(existing))
        self.engine.wake()
        local = sum(1 for t in new_tasks if t.status == DONE)
        if items and (local or existing):
            post = items[0].get("post_title") or items[0].get("post_id", "")
            parts = []
            if local:
                parts.append(f"{local} 个本地已有（内容一致，不再下载）")
            if existing:
                parts.append(f"{len(existing)} 个已在列表中（不重复添加）")
            self._log(f"{post}：{'，'.join(parts)}")

    # ======================================================= selections
    def _selected_tasks(self) -> List[Task]:
        rows = {self.proxy.mapToSource(i).row() for i in self.table.selectionModel().selectedRows()}
        return [self.model.task_at(r) for r in sorted(rows)]

    def _context_menu(self, pos) -> None:
        tasks = self._selected_tasks()
        if not tasks:
            return
        ids = [t.id for t in tasks]
        statuses = {t.status for t in tasks}
        menu = QMenu(self)
        if statuses & {PAUSED, FAILED, MISSING}:
            menu.addAction(f"开始 / 重试选中的 {len(tasks)} 个").triggered.connect(
                lambda: self._queue(ids, [PAUSED, FAILED, MISSING]))
        if statuses & {FAILED, MISSING}:
            menu.addAction("重新获取下载地址并重试").triggered.connect(
                lambda: self._refresh_and_retry(ids))
        if statuses & {QUEUED, DOWNLOADING}:
            menu.addAction("暂停").triggered.connect(lambda: self.engine.pause(ids))
        if DONE in statuses:
            menu.addAction("重新校验 / 下载").triggered.connect(
                lambda: self._queue(ids, [DONE]))
        menu.addSeparator()
        first = tasks[0]
        if first.status == DONE and os.path.exists(first.path):
            menu.addAction("打开文件").triggered.connect(lambda: self._open_path(first.path))
        menu.addAction("打开所在文件夹").triggered.connect(
            lambda: self._open_path(os.path.dirname(first.path)))
        if first.post_url:
            menu.addAction("在浏览器中打开帖子").triggered.connect(
                lambda: QDesktopServices.openUrl(QUrl(first.post_url)))
        menu.addAction("复制文件链接").triggered.connect(
            lambda: QGuiApplication.clipboard().setText("\n".join(t.url for t in tasks)))
        menu.addSeparator()
        menu.addAction("从列表移除（保留文件）").triggered.connect(
            lambda: self._remove(ids, delete_partial=False))
        menu.addAction("从列表移除并删除未下完的临时文件").triggered.connect(
            lambda: self._remove(ids, delete_partial=True))
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Delete and self.table.hasFocus():
            tasks = self._selected_tasks()
            if tasks:
                self._remove([t.id for t in tasks], delete_partial=False)
                return
        super().keyPressEvent(event)

    def _open_row(self, index) -> None:
        task: Task = self.proxy.data(index, TaskRole)
        if task.status == DONE and os.path.exists(task.path):
            self._open_path(task.path)
        else:
            self._open_path(os.path.dirname(task.path))

    # =========================================================== actions
    def _queue(self, ids, from_statuses) -> None:
        changed = self.engine.queue(ids, from_statuses)
        if changed:
            self.model.update_tasks(self.store.get_many(changed))
            self._log(f"已重新排队 {len(changed)} 个任务")

    def _start_all(self) -> None:
        self._queue(self.store.ids_with_status([PAUSED]), [PAUSED])

    def _pause_all(self) -> None:
        ids = self.store.ids_with_status([QUEUED, DOWNLOADING])
        self.engine.pause(ids)

    def _retry_failed(self) -> None:
        ids = self.store.ids_with_status([FAILED])
        if ids:
            self._queue(ids, [FAILED])

    def _retry_missing(self) -> None:
        ids = self.store.ids_with_status([FAILED, MISSING])
        if ids:
            self._refresh_and_retry(ids)

    def _refresh_and_retry(self, ids: List[int]) -> None:
        """Ask the site for each post's current file addresses, then retry.

        Old records may hold addresses the site no longer uses; the file is
        matched by its content hash, which stays the same across servers.
        """
        if self._refreshing:
            self._log("正在获取下载地址，请稍候……")
            return
        tasks = [t for t in self.store.get_many(ids) if t.status in (FAILED, MISSING, PAUSED)]
        if not tasks:
            return
        self._refreshing = True
        self.resolver.booth.declined = False
        self._log(f"正在向网站获取 {len({(t.site, t.user_id, t.post_id) for t in tasks})} 个帖子的最新下载地址……")
        threading.Thread(target=self._refresh_worker, args=(tasks,), daemon=True).start()

    def _refresh_worker(self, tasks: List[Task]) -> None:
        groups: Dict[tuple, List[Task]] = defaultdict(list)
        for task in tasks:
            groups[(task.site, task.service, task.user_id, task.post_id)].append(task)
        domains = {**get_domains(), "booth": "booth.pm", "pixiv": "www.pixiv.net"}
        updated = incomplete = errors = 0
        gone: List[int] = []
        for (site, service, user_id, post_id), group in groups.items():
            domain = domains.get(site)
            if not (domain and service and user_id and post_id):
                continue
            link = LinkInfo("", site, domain, service, user_id, post_id)
            try:
                files = self.resolver.current_files(link, post_id)
            except Exception as error:  # noqa: BLE001
                errors += 1
                self._bridge.log.emit(f"获取帖子 {post_id} 失败：{error}")
                continue
            incomplete += any(f["preview_only"] for f in files)
            by_key = {url_key(f["url"]): f for f in files}
            for task in group:
                found = by_key.get(url_key(task.url).removeprefix("thumb:"))
                if found is None and 0 < task.file_index <= len(files) and len(files) == len(by_key):
                    candidate = files[task.file_index - 1]
                    if candidate["name"] and candidate["name"] in task.name:
                        found = candidate
                if found is None:
                    gone.append(task.id)
                    self.store.update(task.id, status=MISSING, error_kind="gone",
                                      error="临时链接已没有，网站不再提供此文件"
                                      if is_page_only(task.url) else "网站上的帖子已不再包含此文件")
                    continue
                new_url = found["url"]
                if new_url != task.url:
                    self.store.update(task.id, url=new_url, content_key=url_key(new_url))
                    updated += 1
                self.store.update(task.id, error_kind=PREVIEW_ONLY if found["preview_only"] else "")
        summary = f"下载地址已更新 {updated} 个"
        if gone:
            summary += f"；{len(gone)} 个文件网站帖子里已经没有了，不再重试"
        if incomplete:
            summary += f"；{incomplete} 个帖子有文件网站没保存原图：先试临时链接，没有则下预览图"
        if errors:
            summary += f"；{errors} 个帖子获取失败"
        gone_set = set(gone)
        self._bridge.done.emit([t.id for t in tasks if t.id not in gone_set], summary)
        if gone:
            self.engine.notify_changed(gone)

    def _confirm_adult(self) -> bool:
        if not self.config.booth_adult:
            self._bridge.ask_adult.emit()
        return self.config.booth_adult

    def _ask_adult(self) -> None:
        answer = QMessageBox.question(
            self, "BOOTH 年龄确认",
            "这是 BOOTH 的成人商品。BOOTH 打开这类商品页前会询问年龄。\n\n"
            "你已满 18 岁吗？\n\n选“是”会记住，以后不再询问（可在设置 → 站点与服务器里取消）。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer == QMessageBox.Yes:
            self.config.booth_adult = True
            save_config(self.config)

    def _on_refresh_done(self, ids: List[int], summary: str) -> None:
        self._refreshing = False
        self._log(summary + "，开始重试")
        self._queue(ids, [FAILED, MISSING, PAUSED])

    def _remove(self, ids: List[int], delete_partial: bool) -> None:
        if len(ids) > 1:
            answer = QMessageBox.question(self, "从列表移除",
                                          f"从列表移除 {len(ids)} 个任务？已下载的文件不会被删除。")
            if answer != QMessageBox.Yes:
                return
        self.engine.remove(ids, delete_partial)
        self.model.remove_ids(set(ids))

    def _clear_done(self) -> None:
        ids = self.store.ids_with_status([DONE])
        if not ids:
            return
        answer = QMessageBox.question(self, "清除已完成",
                                      f"从列表移除 {len(ids)} 个已完成的任务？文件会保留在硬盘上。")
        if answer == QMessageBox.Yes:
            self.store.delete(ids)
            self.model.remove_ids(set(ids))

    def _set_workers(self, value: int) -> None:
        self.config.max_workers = value
        save_config(self.config)
        self.engine.set_workers(value)

    def _open_path(self, path: str) -> None:
        if os.path.exists(path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        else:
            QMessageBox.information(self, "找不到", f"路径不存在：\n{path}")

    def _open_root(self) -> None:
        root = self.config.resolved_download_root()
        os.makedirs(root, exist_ok=True)
        self._open_path(root)

    # ==================================================== browser extension
    def _page_from_browser(self, url: str, session: str) -> str:
        """Called by the browser link's threads. Returns an error text or ""."""
        try:
            link = parse_link(url)
        except ResolveError as error:
            return str(error)
        use = session if link.site == "pixiv" and is_session(session) else ""
        self._bridge.page_from_browser.emit(url, use)
        return ""

    def _on_page_from_browser(self, url: str, session: str) -> None:
        if session and session != self.resolver.pixiv.session:
            self._set_pixiv_session(session)
        self._log(f"来自浏览器：{url}")
        self.add_panel.open_link(url)
        self._come_to_front()

    def _confirm_browser(self) -> bool:
        answer: Dict[str, bool] = {}
        self._bridge.ask_browser.emit(answer)
        return answer.get("allowed", False)

    def _ask_browser(self, answer: Dict[str, bool]) -> None:
        self._come_to_front()
        reply = QMessageBox.question(
            self, "连接浏览器插件",
            "浏览器插件“流光”请求连接 ArchiveLoader。\n\n"
            "允许后，在插件里点“交给 ArchiveLoader”，会把当前网页的地址发过来；"
            "Pixiv 网页还会带上浏览器里的登录状态。只在这台电脑上传递。\n\n"
            "刚才是你在插件里点的吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        answer["allowed"] = reply == QMessageBox.Yes
        self._log("已连接浏览器插件" if answer["allowed"] else "已拒绝浏览器插件的连接")

    def _disconnect_browser(self) -> None:
        if self.browser_link:
            self.browser_link.forget()
        self._log("已断开浏览器插件，下次使用时会重新询问")

    def _come_to_front(self) -> None:
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.raise_()
        self.activateWindow()

    def _login_pixiv(self) -> None:
        from .pixiv_login import PixivLoginDialog
        dialog = PixivLoginDialog(self)
        if dialog.exec():
            self._set_pixiv_session(dialog.session)
            self._log("请重新解析链接")
        dialog.deleteLater()

    def _set_pixiv_session(self, value: str) -> None:
        self.resolver.pixiv.set_session(value)
        self.logout_action.setEnabled(self.resolver.pixiv.logged_in)
        try:
            save_secret("pixiv_session", value)
        except OSError as error:
            self._log(f"登录状态没能保存到本机，下次启动需要重新登录：{error}")
        self._log("已登录 Pixiv" if value else "已清除本机的 Pixiv 登录状态")

    def _open_settings(self) -> None:
        dialog = SettingsDialog(self.config, self)
        if dialog.exec():
            config = dialog.result_values()
            self.config = config
            save_config(config)
            self.workers_spin.blockSignals(True)
            self.workers_spin.setValue(config.max_workers)
            self.workers_spin.blockSignals(False)
            self.engine.set_workers(config.max_workers)
            self._log("设置已保存")

    def _show_help(self) -> None:
        QMessageBox.information(self, "使用说明", (
            "1. 左侧粘贴作者主页或帖子链接，点“解析链接”。\n"
            "2. 勾选要下载的帖子（可筛选、全选、反选），点“加入下载队列”。\n"
            "   任何时候都可以点“返回修改链接”回到上一步。\n"
            "3. 右侧列表显示每个文件的状态和进度。\n\n"
            "失败处理：\n"
            "• 网络中断会自动重试，并从断点继续，不会从头下载。\n"
            "• 下载失败的文件留在列表里，点“重试失败”只重新下载它们。\n"
            "• 所有服务器都返回 404 的文件标为“服务器无此文件”，不会被反复重试。\n"
            "  网站之后补全了原图时，右键“重新获取下载地址并重试”即可。\n"
            "• 关闭程序后再打开，列表和进度都还在。\n\n"
            "右键列表可对选中的文件单独开始、暂停、重试、打开文件夹或移除。"))

    # ============================================================ close
    def closeEvent(self, event) -> None:
        self.timer.stop()
        if self.browser_link:
            self.browser_link.close()
        self.add_panel.shutdown()
        self.engine.shutdown()
        self.store.close()
        super().closeEvent(event)
