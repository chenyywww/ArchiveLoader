"""
Left-hand "add downloads" panel.

Step 1: paste links.  Step 2: tick the posts you want (back button returns to
step 1 with the links kept).  "Add to queue" resolves the files of the ticked
posts in the background; tasks appear in the download list post by post, so
downloading starts right away.
"""
import os
import queue
import re
import threading
from typing import Dict, List, Optional

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QPlainTextEdit, QProgressBar, QPushButton, QStackedWidget, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from core.resolver import Cancelled, LinkInfo, PostEntry, ResolveError, Resolver, parse_link

LINK_SPLIT = re.compile(r"[\s,，;；]+")


class _Signals(QObject):
    listing_page = Signal(int, list)          # generation, entries
    listing_status = Signal(int, str)
    listing_note = Signal(int, str)           # shown below the final status
    listing_done = Signal(int, bool)          # generation, cancelled
    add_progress = Signal(int, int, str)      # done, total, current
    add_tasks = Signal(list, list)            # task dicts of one post, renames
    add_finished = Signal(int, int, bool)     # posts ok, posts failed, cancelled
    log = Signal(str)


class _PostItem(QTreeWidgetItem):
    def __lt__(self, other):
        col = self.treeWidget().sortColumn() if self.treeWidget() else 0
        if col == 3:
            return int(self.text(3) or 0) < int(other.text(3) or 0)
        if col == 0:
            a, b = self.text(0), other.text(0)
            if a.isdigit() and b.isdigit():
                return int(a) < int(b)
        return self.text(col) < other.text(col)


class AddPanel(QWidget):
    """Emits task dicts through `tasks_ready`; the main window stores them."""

    tasks_ready = Signal(list, list)  # task dicts, [(old_path, new_path)]
    log_message = Signal(str)

    def __init__(self, resolver: Resolver, parent=None):
        super().__init__(parent)
        self.resolver = resolver
        self.signals = _Signals()
        self._generation = 0
        self._listing_cancel = threading.Event()
        self._entries: Dict[str, PostEntry] = {}
        self._listing_note = ""
        self._add_queue: "queue.Queue[List[PostEntry]]" = queue.Queue()
        self._add_cancel = threading.Event()
        self._add_total = 0
        self._add_done = 0
        self._add_lock = threading.Lock()
        self._add_thread: Optional[threading.Thread] = None

        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_input_page())
        self.stack.addWidget(self._build_select_page())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.stack, 1)
        layout.addWidget(self._build_job_frame())

        s = self.signals
        s.listing_page.connect(self._on_listing_page)
        s.listing_status.connect(self._on_listing_status)
        s.listing_note.connect(self._on_listing_note)
        s.listing_done.connect(self._on_listing_done)
        s.add_progress.connect(self._on_add_progress)
        s.add_tasks.connect(self.tasks_ready.emit)
        s.add_finished.connect(self._on_add_finished)
        s.log.connect(self.log_message.emit)

    # ================================================================ UI
    def _build_input_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        title = QLabel("① 输入链接")
        title.setObjectName("stepTitle")
        hint = QLabel(
            "每行一个，可混合粘贴：\n"
            "  作者主页：https://网站/服务/user/作者ID\n"
            "  单个帖子：https://网站/服务/user/作者ID/post/帖子ID\n"
            "  BOOTH 商品、店铺、分类页或搜索页（分类和搜索只读取粘贴的那一页）\n"
            "  Pixiv 作品或用户作品页（全年龄以外的作品需先登录：菜单“账号”）"
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        self.links_edit = QPlainTextEdit()
        self.links_edit.setPlaceholderText("在此粘贴链接……")
        self.input_error = QLabel()
        self.input_error.setObjectName("error")
        self.input_error.setWordWrap(True)
        self.input_error.hide()
        parse_button = QPushButton("解析链接  →")
        parse_button.setObjectName("primary")
        parse_button.clicked.connect(self._start_listing)
        clear_button = QPushButton("清空")
        clear_button.clicked.connect(self.links_edit.clear)
        row = QHBoxLayout()
        row.addWidget(clear_button)
        row.addStretch(1)
        row.addWidget(parse_button)
        layout.addWidget(title)
        layout.addWidget(hint)
        layout.addWidget(self.links_edit, 1)
        layout.addWidget(self.input_error)
        layout.addLayout(row)
        return page

    def _build_select_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        title = QLabel("② 选择要下载的帖子")
        title.setObjectName("stepTitle")
        self.list_status = QLabel()
        self.list_status.setObjectName("hint")
        self.list_status.setWordWrap(True)
        self.list_busy = QProgressBar()
        self.list_busy.setRange(0, 0)
        self.list_busy.setMaximumHeight(6)
        self.list_busy.setTextVisible(False)

        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("按标题 / ID 筛选")
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.textChanged.connect(self._apply_filter)
        self.hide_empty = QCheckBox("隐藏无文件的帖子")
        self.hide_empty.setChecked(True)
        self.hide_empty.toggled.connect(self._apply_filter)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["帖子ID", "发布日期", "标题", "文件", "作者"])
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(1, Qt.DescendingOrder)
        self.tree.setSelectionMode(QTreeWidget.ExtendedSelection)
        header = self.tree.header()
        header.setStretchLastSection(False)
        for col in (0, 1, 3, 4):
            header.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        self.tree.itemChanged.connect(lambda *_: self._update_add_button())

        select_row = QHBoxLayout()
        for text, handler in (("全选", lambda: self._check_visible(True)),
                              ("全不选", lambda: self._check_visible(False)),
                              ("反选", self._invert_visible),
                              ("勾选选中行", self._check_selected)):
            button = QPushButton(text)
            button.setObjectName("small")
            button.clicked.connect(handler)
            select_row.addWidget(button)
        select_row.addStretch(1)

        self.back_button = QPushButton("←  返回修改链接")
        self.back_button.clicked.connect(self._go_back)
        self.add_button = QPushButton("加入下载队列")
        self.add_button.setObjectName("primary")
        self.add_button.clicked.connect(self._add_checked)
        bottom = QHBoxLayout()
        bottom.addWidget(self.back_button)
        bottom.addStretch(1)
        bottom.addWidget(self.add_button)

        filter_row = QHBoxLayout()
        filter_row.addWidget(self.filter_edit, 1)
        filter_row.addWidget(self.hide_empty)

        layout.addWidget(title)
        layout.addWidget(self.list_status)
        layout.addWidget(self.list_busy)
        layout.addLayout(filter_row)
        layout.addWidget(self.tree, 1)
        layout.addLayout(select_row)
        layout.addLayout(bottom)
        return page

    def _build_job_frame(self) -> QFrame:
        frame = QFrame()
        frame.setObjectName("jobFrame")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(10, 8, 10, 8)
        self.job_label = QLabel()
        self.job_label.setWordWrap(True)
        self.job_bar = QProgressBar()
        self.job_bar.setMaximumHeight(14)
        cancel = QPushButton("停止解析")
        cancel.setObjectName("small")
        cancel.clicked.connect(self._cancel_add)
        row = QHBoxLayout()
        row.addWidget(self.job_bar, 1)
        row.addWidget(cancel)
        layout.addWidget(self.job_label)
        layout.addLayout(row)
        frame.hide()
        self.job_frame = frame
        return frame

    def open_link(self, url: str) -> None:
        """A page sent from the browser: list it as if it had been pasted."""
        self.links_edit.setPlainText(url)
        self._start_listing()

    # ========================================================== step 1→2
    def _start_listing(self) -> None:
        raw = [p for p in LINK_SPLIT.split(self.links_edit.toPlainText()) if p.strip()]
        links: List[LinkInfo] = []
        errors = []
        seen = set()
        for text in raw:
            try:
                link = parse_link(text)
            except ResolveError as error:
                errors.append(f"{text}：{error}")
                continue
            key = (link.domain, link.service, link.user_id, link.post_id, link.list_url)
            if key not in seen:
                seen.add(key)
                links.append(link)
        if errors:
            self.input_error.setText("以下链接无法识别：\n" + "\n".join(errors[:8]))
            self.input_error.show()
        else:
            self.input_error.hide()
        if not links:
            if not raw:
                self.input_error.setText("请先粘贴至少一个链接。")
                self.input_error.show()
            return

        self.resolver.booth.declined = False
        self._listing_cancel.set()
        self._listing_cancel = threading.Event()
        self._generation += 1
        self._entries.clear()
        self._listing_note = ""
        self.tree.clear()
        self.filter_edit.clear()
        self.list_busy.show()
        self.list_status.setText("正在读取帖子列表……")
        self._update_add_button()
        self.stack.setCurrentIndex(1)
        generation, cancel = self._generation, self._listing_cancel
        threading.Thread(target=self._listing_worker, args=(links, generation, cancel),
                         daemon=True).start()

    def _listing_worker(self, links: List[LinkInfo], generation: int,
                        cancel: threading.Event) -> None:
        s = self.signals
        try:
            for number, link in enumerate(links, start=1):
                prefix = f"[{number}/{len(links)}] " if len(links) > 1 else ""
                try:
                    s.listing_status.emit(generation, f"{prefix}读取作者资料 {link.user_id}……")
                    profile = self.resolver.fetch_profile(link, cancel)
                    artist = profile.get("name") or link.user_id
                    if link.is_post:
                        s.listing_status.emit(generation, f"{prefix}读取帖子 {link.post_id}……")
                        entry = self.resolver.single_post(link, artist, cancel)
                        s.listing_page.emit(generation, [entry])
                    else:
                        def on_page(entries, page, _artist=artist, _prefix=prefix):
                            s.listing_page.emit(generation, entries)
                            s.listing_status.emit(
                                generation, f"{_prefix}{_artist}：已读取第 {page} 页")
                        self.resolver.list_posts(link, artist, on_page, cancel)
                        if link.site == "pixiv" and self.resolver.pixiv.notice:
                            s.log.emit(self.resolver.pixiv.notice)
                            s.listing_note.emit(generation, self.resolver.pixiv.notice)
                except Cancelled:
                    raise
                except Exception as error:  # noqa: BLE001
                    s.log.emit(f"读取失败：{link.url} — {error}")
                    s.listing_status.emit(generation, f"{prefix}读取失败：{error}")
            s.listing_done.emit(generation, False)
        except Cancelled:
            s.listing_done.emit(generation, True)

    def _on_listing_page(self, generation: int, entries: List[PostEntry]) -> None:
        if generation != self._generation:
            return
        self.tree.setSortingEnabled(False)
        self.tree.blockSignals(True)
        for entry in entries:
            key = f"{entry.link.domain}/{entry.link.service}/{entry.link.user_id}/{entry.post_id}"
            if key in self._entries:
                continue
            self._entries[key] = entry
            item = _PostItem([entry.post_id, entry.published, entry.title,
                              "" if entry.file_count is None else str(entry.file_count),
                              entry.artist])
            item.setData(0, Qt.UserRole, key)
            item.setToolTip(2, entry.title)
            if not entry.complete:
                for col in range(5):
                    item.setForeground(col, Qt.gray)
                    item.setToolTip(col, "网站没有永久保存这个帖子的全部原文件：会先试临时原图链接，没有则下载预览图")
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(0, Qt.Checked if entry.preselect and entry.file_count != 0
                               else Qt.Unchecked)
            self.tree.addTopLevelItem(item)
            self._filter_item(item)
        self.tree.blockSignals(False)
        self.tree.setSortingEnabled(True)
        artists = {e.artist for e in self._entries.values()}
        self.tree.setColumnHidden(4, len(artists) <= 1)
        self._update_add_button()

    def _on_listing_status(self, generation: int, text: str) -> None:
        if generation == self._generation:
            self.list_status.setText(text)

    def _on_listing_note(self, generation: int, text: str) -> None:
        if generation == self._generation:
            self._listing_note = text

    def _on_listing_done(self, generation: int, cancelled: bool) -> None:
        if generation != self._generation:
            return
        self.list_busy.hide()
        total = len(self._entries)
        files = self._files_text(self._entries.values())
        if cancelled:
            self.list_status.setText(f"已停止读取。已列出 {total} 个帖子。")
        elif total:
            self.list_status.setText(f"共 {total} 个帖子，{files}。勾选后加入下载队列。")
        else:
            self.list_status.setText("没有读取到帖子，请检查链接后返回重试。")
        if self._listing_note:
            self.list_status.setText(f"{self.list_status.text()}\n{self._listing_note}")

    def _go_back(self) -> None:
        self._listing_cancel.set()
        self.stack.setCurrentIndex(0)

    # ======================================================== list tools
    def _visible_items(self):
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            if not item.isHidden():
                yield item

    def _check_visible(self, checked: bool) -> None:
        state = Qt.Checked if checked else Qt.Unchecked
        self.tree.blockSignals(True)
        for item in self._visible_items():
            item.setCheckState(0, state)
        self.tree.blockSignals(False)
        self._update_add_button()

    def _invert_visible(self) -> None:
        self.tree.blockSignals(True)
        for item in self._visible_items():
            item.setCheckState(0, Qt.Unchecked if item.checkState(0) == Qt.Checked else Qt.Checked)
        self.tree.blockSignals(False)
        self._update_add_button()

    def _check_selected(self) -> None:
        self.tree.blockSignals(True)
        for item in self.tree.selectedItems():
            item.setCheckState(0, Qt.Checked)
        self.tree.blockSignals(False)
        self._update_add_button()

    @staticmethod
    def _files_text(entries) -> str:
        counts = [e.file_count for e in entries]
        if None in counts:
            return "文件数加入时确定"
        return f"约 {sum(counts)} 个文件"

    def _filter_item(self, item: QTreeWidgetItem) -> None:
        text = self.filter_edit.text().strip().lower()
        hidden = bool(text) and text not in item.text(2).lower() and text not in item.text(0)
        if self.hide_empty.isChecked() and item.text(3) == "0":
            hidden = True
        item.setHidden(hidden)

    def _apply_filter(self) -> None:
        for i in range(self.tree.topLevelItemCount()):
            self._filter_item(self.tree.topLevelItem(i))
        self._update_add_button()

    def _checked_entries(self) -> List[PostEntry]:
        result = []
        for item in self._visible_items():
            if item.checkState(0) == Qt.Checked:
                entry = self._entries.get(item.data(0, Qt.UserRole))
                if entry:
                    result.append(entry)
        return result

    def _update_add_button(self) -> None:
        entries = self._checked_entries()
        files = self._files_text(entries)
        self.add_button.setText(f"加入下载队列（{len(entries)} 帖 / {files}）")
        self.add_button.setEnabled(bool(entries))

    # ============================================================== add
    def _add_checked(self) -> None:
        entries = self._checked_entries()
        if not entries:
            return
        self.resolver.booth.declined = False
        order_oldest = self.resolver.config_provider().process_from_oldest
        entries.sort(key=lambda e: (e.published, int(e.post_id) if e.post_id.isdigit() else 0),
                     reverse=not order_oldest)
        with self._add_lock:
            if self._add_thread is None or not self._add_thread.is_alive():
                self._add_cancel = threading.Event()
                self._add_total = 0
                self._add_done = 0
            self._add_total += len(entries)
        self._add_queue.put(entries)
        self.job_frame.show()
        self._on_add_progress(self._add_done, self._add_total, "")
        if self._add_thread is None or not self._add_thread.is_alive():
            self._add_thread = threading.Thread(target=self._add_worker, daemon=True)
            self._add_thread.start()
        self.log_message.emit(f"开始解析 {len(entries)} 个帖子的文件列表并加入队列")
        self.stack.setCurrentIndex(0)

    def _add_worker(self) -> None:
        s = self.signals
        ok = failed = incomplete = 0
        cancelled = False
        cancel = self._add_cancel
        while True:
            try:
                entries = self._add_queue.get(timeout=0.5)
            except queue.Empty:
                with self._add_lock:
                    if self._add_queue.empty():
                        self._add_thread = None
                        break
                continue
            for entry in entries:
                if cancel.is_set():
                    cancelled = True
                    break
                with self._add_lock:
                    self._add_done += 1
                    done, total = self._add_done, self._add_total
                s.add_progress.emit(done, total, entry.title or entry.post_id)
                try:
                    tasks, _folder, renames = self.resolver.tasks_for_post(entry, cancel)
                    if self.resolver.last_page_error:
                        s.log.emit(f"{entry.title or entry.post_id}：{self.resolver.last_page_error}；"
                                   "可稍后重新添加这个帖子")
                    for old, aside in self.resolver.last_set_aside:
                        s.log.emit(f"同名的其他文件已改名保留：{os.path.basename(aside)}")
                    if tasks or renames:
                        s.add_tasks.emit(tasks, renames)
                    if not entry.complete:
                        incomplete += 1
                    ok += 1
                except Cancelled:
                    cancelled = True
                    break
                except Exception as error:  # noqa: BLE001
                    failed += 1
                    s.log.emit(f"解析帖子失败：{entry.post_id} {entry.title} — {error}")
            if cancelled:
                while not self._add_queue.empty():
                    self._add_queue.get_nowait()
                with self._add_lock:
                    self._add_thread = None
                break
        if incomplete:
            s.log.emit(f"注意：{incomplete} 个帖子有文件网站没保存原图：先试临时原图链接，没有则下载预览图"
                       "（文件夹里附有说明 txt；以后网站补全后重新添加即可换成原图）")
        s.add_finished.emit(ok, failed, cancelled)

    def _on_add_progress(self, done: int, total: int, current: str) -> None:
        self.job_bar.setRange(0, max(total, 1))
        self.job_bar.setValue(done)
        label = f"正在解析帖子文件列表 {done}/{total}"
        if current:
            label += f"：{current[:40]}"
        self.job_label.setText(label)

    def _on_add_finished(self, ok: int, failed: int, cancelled: bool) -> None:
        self.job_frame.hide()
        text = f"解析完成：{ok} 个帖子已加入队列"
        if failed:
            text += f"，{failed} 个帖子解析失败（见日志）"
        if cancelled:
            text += "（已手动停止）"
        self.log_message.emit(text)

    def _cancel_add(self) -> None:
        self._add_cancel.set()

    def shutdown(self) -> None:
        self._listing_cancel.set()
        self._add_cancel.set()
