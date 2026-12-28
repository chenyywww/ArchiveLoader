"""Pixiv login: the user signs in on Pixiv's own page; only the session is kept."""
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QVBoxLayout,
)

from core.pixiv import is_session

LOGIN_URL = "https://accounts.pixiv.net/login?return_to=https%3A%2F%2Fwww.pixiv.net%2F&lang=zh"


class PixivLoginDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.session = ""
        self._page = None
        self.setWindowTitle("登录 Pixiv")
        self.resize(560, 760)
        layout = QVBoxLayout(self)
        hint = QLabel("下面是 Pixiv 官方登录页，程序不读取也不保存密码，只保存登录状态"
                      "（由 Windows 加密，只存在本机）。登录成功后窗口会自动关闭。")
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        try:
            # Large and only needed here, so loaded here.
            from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
            from PySide6.QtWebEngineWidgets import QWebEngineView
            self._profile = QWebEngineProfile(self)  # in memory only
            self._page = QWebEnginePage(self._profile, self._profile)
            self._view = QWebEngineView(self)
            self._view.setPage(self._page)
            self._profile.cookieStore().cookieAdded.connect(self._on_cookie)
            self._page.load(QUrl(LOGIN_URL))
            layout.addWidget(self._view, 1)
        except ImportError:
            layout.addWidget(QLabel("这台电脑缺少内置网页组件，请用下面的方法。"), 1)

        manual = QLabel("登录页打不开时：在浏览器登录 Pixiv，把名为 PHPSESSID 的 Cookie 值粘贴到这里。"
                        "它等同于登录状态，不要发给别人。")
        manual.setObjectName("hint")
        manual.setWordWrap(True)
        self._edit = QLineEdit()
        self._edit.setEchoMode(QLineEdit.Password)
        self._edit.setPlaceholderText("PHPSESSID")
        use = QPushButton("使用")
        use.setAutoDefault(False)
        use.clicked.connect(self._use_typed)
        row = QHBoxLayout()
        row.addWidget(self._edit, 1)
        row.addWidget(use)
        layout.addWidget(manual)
        layout.addLayout(row)

    def _on_cookie(self, cookie) -> None:
        if bytes(cookie.name()) != b"PHPSESSID" or \
                not cookie.domain().lstrip(".").endswith("pixiv.net"):
            return
        value = bytes(cookie.value()).decode("ascii", "ignore")
        if is_session(value) and not self.session:
            self.session = value
            self.accept()

    def _use_typed(self) -> None:
        value = self._edit.text().strip()
        if not is_session(value):
            QMessageBox.warning(self, "格式不对", "登录后的 PHPSESSID 形如“数字_字母数字”。")
            return
        self.session = value
        self.accept()
