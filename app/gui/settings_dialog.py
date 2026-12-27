"""Settings dialog."""
import copy
from typing import Dict, List, Tuple

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QPushButton, QSpinBox, QTabWidget,
    QVBoxLayout, QWidget,
)

from PySide6.QtCore import Qt

from core.config import (
    DEFAULT_DOWNLOAD_DIR, DEFAULT_FILE_TEMPLATE, DEFAULT_FOLDER_TEMPLATE, Config,
    default_file_mirrors,
)
from core.politeness import MAX_WORKERS
from core.resolver import file_name_for, naming_values, post_folder_name

FOLDER_PRESETS = [
    "{date}{title} ({service})",
    "{date} {title}",
    "{id}_{title}",
    "{date}_{id}_{title}",
    "{id}",
]
FILE_PRESETS = [
    "{index}-{name}",
    "{date}{title}_{index}",
    "{title}_{index}",
    "{name}",
]


def mirrors_to_text(mirrors: Dict[str, List[str]]) -> str:
    return "\n".join(f"{domain} = {', '.join(urls)}" for domain, urls in mirrors.items())


def text_to_mirrors(text: str) -> Dict[str, List[str]]:
    result: Dict[str, List[str]] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"第 {number} 行缺少“=”：{line}")
        domain, urls = line.split("=", 1)
        urls_list = [u.strip().rstrip("/") for u in urls.split(",") if u.strip()]
        for url in urls_list:
            if not url.startswith(("http://", "https://")):
                raise ValueError(f"第 {number} 行的地址需以 https:// 开头：{url}")
        result[domain.strip().lower()] = urls_list
    return result


class SettingsDialog(QDialog):
    def __init__(self, config: Config, parent=None):
        super().__init__(parent)
        self.setWindowTitle("设置")
        self.setMinimumWidth(560)
        self._config = copy.deepcopy(config)
        self._domains = dict(config.domains)

        tabs = QTabWidget()
        tabs.addTab(self._download_tab(), "下载")
        tabs.addTab(self._content_tab(), "内容与命名")
        tabs.addTab(self._site_tab(), "站点与服务器")

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("保存")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(tabs)
        layout.addWidget(buttons)

    # ------------------------------------------------------------ tabs
    def _download_tab(self) -> QWidget:
        c = self._config
        page = QWidget()
        form = QFormLayout(page)

        self.root_edit = QLineEdit(c.download_root)
        self.root_edit.setPlaceholderText(f"留空 = 项目里的 downloads 文件夹（{DEFAULT_DOWNLOAD_DIR}）")
        browse = QPushButton("浏览……")
        browse.clicked.connect(self._browse_root)
        row = QHBoxLayout()
        row.addWidget(self.root_edit, 1)
        row.addWidget(browse)
        form.addRow("下载目录", row)

        self.workers_spin = QSpinBox()
        self.workers_spin.setRange(1, MAX_WORKERS)
        self.workers_spin.setValue(c.max_workers)
        form.addRow("同时下载文件数", self.workers_spin)

        self.retries_spin = QSpinBox()
        self.retries_spin.setRange(1, 10)
        self.retries_spin.setValue(c.max_retries)
        form.addRow("每个服务器重试次数", self.retries_spin)

        self.timeout_spin = QSpinBox()
        self.timeout_spin.setRange(5, 600)
        self.timeout_spin.setSuffix(" 秒")
        self.timeout_spin.setValue(c.timeout)
        form.addRow("网络超时", self.timeout_spin)

        self.verify_check = QCheckBox("已存在的文件先向服务器核对大小（推荐，可发现上次没下完的文件）")
        self.verify_check.setChecked(c.verify_existing)
        form.addRow(self.verify_check)

        self.resume_check = QCheckBox("启动时自动继续上次未完成的下载")
        self.resume_check.setChecked(c.auto_resume)
        form.addRow(self.resume_check)
        return page

    def _content_tab(self) -> QWidget:
        c = self._config
        page = QWidget()
        form = QFormLayout(page)

        self.folder_combo = QComboBox()
        self.folder_combo.setEditable(True)
        self.folder_combo.addItems(FOLDER_PRESETS)
        self.folder_combo.setCurrentText(c.folder_template)
        self.folder_combo.currentTextChanged.connect(self._update_preview)
        form.addRow("帖子文件夹命名", self.folder_combo)

        self.file_combo = QComboBox()
        self.file_combo.setEditable(True)
        self.file_combo.addItems(FILE_PRESETS)
        self.file_combo.setCurrentText(c.file_template)
        self.file_combo.currentTextChanged.connect(self._update_preview)
        form.addRow("文件命名", self.file_combo)

        fields_hint = QLabel(
            "可用字段：{date} 发布日期　{title} 标题　{service} 平台名　{id} 帖子ID　"
            "{artist} 作者　（文件命名另有 {index} 序号　{name} 原文件名）")
        fields_hint.setObjectName("hint")
        fields_hint.setWordWrap(True)
        form.addRow(fields_hint)
        self.preview_label = QLabel()
        self.preview_label.setWordWrap(True)
        self.preview_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form.addRow("示例", self.preview_label)
        self._update_preview()

        self.oldest_check = QCheckBox("先下载较早的帖子")
        self.oldest_check.setChecked(c.process_from_oldest)
        form.addRow(self.oldest_check)

        self.info_check = QCheckBox("为每个帖子保存信息文件（标题、正文、链接）")
        self.info_check.setChecked(c.save_info)
        form.addRow(self.info_check)

        self.info_combo = QComboBox()
        self.info_combo.addItem("Markdown (.md)", "md")
        self.info_combo.addItem("纯文本 (.txt)", "txt")
        self.info_combo.setCurrentIndex(0 if c.post_info == "md" else 1)
        form.addRow("信息文件格式", self.info_combo)

        self.quick_check = QCheckBox("快速解析：帖子列表已包含完整数据时，不再逐帖请求详情")
        self.quick_check.setChecked(c.quick_resolve)
        form.addRow(self.quick_check)

        self.delay_spin = QDoubleSpinBox()
        self.delay_spin.setRange(1, 10)
        self.delay_spin.setSingleStep(0.5)
        self.delay_spin.setSuffix(" 秒")
        self.delay_spin.setValue(float(c.api_delay))
        form.addRow("逐帖请求间隔", self.delay_spin)
        note = QLabel("修改命名后，重新添加已下载过的帖子时，会自动把旧文件夹和文件改成新名字，不会重复下载。")
        note.setObjectName("hint")
        note.setWordWrap(True)
        form.addRow(note)
        return page

    def _site_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        domains_box = QGroupBox("站点域名（网站换域名时在这里改）")
        form = QFormLayout(domains_box)
        self.kemono_edit = QLineEdit(self._domains.get("kemono", ""))
        self.coomer_edit = QLineEdit(self._domains.get("coomer", ""))
        form.addRow("Kemono 类站点", self.kemono_edit)
        form.addRow("Coomer 类站点", self.coomer_edit)

        mirrors_box = QGroupBox("备用文件服务器")
        mirrors_layout = QVBoxLayout(mirrors_box)
        hint = QLabel(
            "文件下载失败（404 或连不上）时，依次换下面的服务器重试同一路径。\n"
            "格式：域名 = 服务器1, 服务器2（第一个服务器同时作为默认文件服务器）"
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        self.mirrors_edit = QPlainTextEdit(mirrors_to_text(self._config.file_mirrors))
        restore = QPushButton("恢复默认")
        restore.clicked.connect(
            lambda: self.mirrors_edit.setPlainText(mirrors_to_text(default_file_mirrors())))
        mirrors_layout.addWidget(hint)
        mirrors_layout.addWidget(self.mirrors_edit)
        mirrors_layout.addWidget(restore)

        self.adult_check = QCheckBox("我已满 18 岁（BOOTH 打开成人商品页时的年龄确认）")
        self.adult_check.setChecked(self._config.booth_adult)

        layout.addWidget(domains_box)
        layout.addWidget(self.adult_check)
        layout.addWidget(mirrors_box, 1)
        return page

    # --------------------------------------------------------- actions
    def _update_preview(self) -> None:
        values = naming_values("1234567", "示例帖子标题", "2026-01-31T12:00:00",
                               "fanbox", "artist")
        folder = post_folder_name(values, self.folder_combo.currentText().strip()
                                  or DEFAULT_FOLDER_TEMPLATE)
        file_name = file_name_for(values, self.file_combo.currentText().strip()
                                  or DEFAULT_FILE_TEMPLATE, 1, "image01.jpeg")
        self.preview_label.setText(f"文件夹：{folder}\n文件：{file_name}")

    def _browse_root(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择下载目录",
                                                self.root_edit.text() or DEFAULT_DOWNLOAD_DIR)
        if path:
            self.root_edit.setText(path)

    def _accept(self) -> None:
        try:
            mirrors = text_to_mirrors(self.mirrors_edit.toPlainText())
        except ValueError as error:
            QMessageBox.warning(self, "备用服务器格式有误", str(error))
            return
        kemono = self.kemono_edit.text().strip().lower()
        coomer = self.coomer_edit.text().strip().lower()
        if not kemono or not coomer:
            QMessageBox.warning(self, "域名不能为空", "请填写两个站点的域名。")
            return
        c = self._config
        c.download_root = self.root_edit.text().strip()
        c.max_workers = self.workers_spin.value()
        c.max_retries = self.retries_spin.value()
        c.timeout = self.timeout_spin.value()
        c.verify_existing = self.verify_check.isChecked()
        c.auto_resume = self.resume_check.isChecked()
        c.folder_template = self.folder_combo.currentText().strip() or DEFAULT_FOLDER_TEMPLATE
        c.file_template = self.file_combo.currentText().strip() or DEFAULT_FILE_TEMPLATE
        c.process_from_oldest = self.oldest_check.isChecked()
        c.save_info = self.info_check.isChecked()
        c.post_info = self.info_combo.currentData()
        c.quick_resolve = self.quick_check.isChecked()
        c.api_delay = self.delay_spin.value()
        c.booth_adult = self.adult_check.isChecked()
        c.file_mirrors = mirrors
        c.domains = {**self._domains, "kemono": kemono, "coomer": coomer}
        self.accept()

    def result_values(self) -> Config:
        return self._config
