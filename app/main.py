"""Desktop app entry point (start.bat runs:  python app\\main.py)"""
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

STYLE = """
QWidget { font-size: 10pt; }
QLabel#stepTitle { font-size: 12pt; font-weight: 600; padding: 4px 0; }
QLabel#hint { color: #6b7280; }
QLabel#error { color: #dc2626; }
QPushButton { padding: 5px 14px; border-radius: 4px; border: 1px solid #c7ccd4;
              background: #ffffff; }
QPushButton:hover { background: #f1f5f9; }
QPushButton:disabled { color: #9ca3af; }
QPushButton#primary { background: #2563eb; color: white; border-color: #2563eb; font-weight: 600; }
QPushButton#primary:hover { background: #1d4ed8; }
QPushButton#primary:disabled { background: #93c5fd; border-color: #93c5fd; }
QPushButton#small { padding: 3px 9px; }
QFrame#jobFrame { background: #eff6ff; border: 1px solid #bfdbfe; border-radius: 6px; }
QToolBar { spacing: 4px; padding: 4px; border-bottom: 1px solid #e5e7eb; }
QToolBar QToolButton { padding: 4px 10px; border-radius: 4px; }
QToolBar QToolButton:hover { background: #e5e7eb; }
QTableView { gridline-color: #eef0f3; selection-background-color: #dbeafe;
             selection-color: #111827; }
QHeaderView::section { padding: 4px 6px; border: none; border-right: 1px solid #e5e7eb;
                       border-bottom: 1px solid #e5e7eb; background: #f8fafc; }
QPlainTextEdit { font-family: Consolas, "Microsoft YaHei UI"; }
"""


def main() -> int:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QFont, QFontDatabase
    from PySide6.QtWidgets import QApplication

    from gui.main_window import MainWindow
    from core.config import TASKS_DB_PATH, load_config
    from core.migrate import migrate, needs_migration
    from core.task_store import TaskStore

    moves = []
    if needs_migration():  # files from the original downloader's layout
        _log, moves = migrate()

    QApplication.setAttribute(Qt.AA_ShareOpenGLContexts)  # for the Pixiv login page
    app = QApplication(sys.argv)
    app.setApplicationName("ArchiveLoader")
    app.setStyle("Fusion")
    families = set(QFontDatabase.families())
    for family in ("Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC"):
        if family in families:
            app.setFont(QFont(family, 10))
            break
    app.setStyleSheet(STYLE)

    store = TaskStore(TASKS_DB_PATH)
    if moves:
        store.apply_renames(moves)
    window = MainWindow(load_config(), store)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
