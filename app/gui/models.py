"""Table model, filter proxy and progress-bar delegate for the download list."""
import os
from typing import Dict, Iterable, List, Optional, Set, Tuple

from PySide6.QtCore import (
    QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt,
)
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication, QStyle, QStyledItemDelegate, QStyleOptionProgressBar,
)

from core.task_store import (
    DONE, DOWNLOADING, FAILED, MISSING, PAUSED, QUEUED, STATUS_LABELS, Task,
)

COLUMNS = ["状态", "文件名", "进度", "大小", "速度", "说明", "帖子", "作者", "保存位置"]
COL_STATUS, COL_NAME, COL_PROGRESS, COL_SIZE, COL_SPEED, COL_NOTE, COL_POST, COL_ARTIST, COL_PATH = range(9)

STATUS_COLORS = {
    QUEUED: QColor("#6b7280"),
    DOWNLOADING: QColor("#2563eb"),
    PAUSED: QColor("#b45309"),
    DONE: QColor("#15803d"),
    FAILED: QColor("#dc2626"),
    MISSING: QColor("#9a3412"),
}

TaskRole = Qt.UserRole + 1
ProgressRole = Qt.UserRole + 2


def human_size(value: float) -> str:
    if value <= 0:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return ""


class TaskTableModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: List[Task] = []
        self._index: Dict[int, int] = {}
        self._live: Dict[int, Tuple[int, int, float]] = {}

    # ---------------------------------------------------------- Qt API
    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return COLUMNS[section]
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        task = self._rows[index.row()]
        col = index.column()
        if role == TaskRole:
            return task
        if role == ProgressRole:
            return self.progress(task)
        if role == Qt.DisplayRole:
            return self._display(task, col)
        if role == Qt.ForegroundRole and col == COL_STATUS:
            return STATUS_COLORS.get(task.status)
        if role == Qt.ToolTipRole:
            if col == COL_NOTE and task.error:
                return task.error
            if col == COL_POST:
                return f"{task.post_id}  {task.post_title}"
            if col in (COL_NAME, COL_PATH):
                return task.path
        if role == Qt.TextAlignmentRole and col in (COL_SIZE, COL_SPEED):
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.UserRole:  # sort key
            if col == COL_SIZE:
                return task.size
            if col == COL_PROGRESS:
                return self.progress(task)
            if col == COL_SPEED:
                return self._live.get(task.id, (0, 0, 0.0))[2]
            return self._display(task, col) or ""
        return None

    # --------------------------------------------------------- helpers
    def progress(self, task: Task) -> int:
        if task.status == DONE:
            return 100
        live = self._live.get(task.id)
        done, total = (live[0], live[1]) if live else (task.downloaded, task.size)
        if not total:
            return 0
        return max(0, min(100, int(done * 100 / total)))

    def _display(self, task: Task, col: int) -> Optional[str]:
        if col == COL_STATUS:
            return STATUS_LABELS.get(task.status, task.status)
        if col == COL_NAME:
            return task.name
        if col == COL_POST:
            title = task.post_title or ""
            return f"{task.post_id} {title}".strip()
        if col == COL_ARTIST:
            return task.artist or task.user_id
        if col == COL_SIZE:
            live = self._live.get(task.id)
            total = live[1] if live and live[1] else task.size
            if live and live[1]:
                return f"{human_size(live[0])} / {human_size(total)}"
            return human_size(total)
        if col == COL_SPEED:
            live = self._live.get(task.id)
            return f"{human_size(live[2])}/s" if live and live[2] > 0 else ""
        if col == COL_NOTE:
            return task.error
        if col == COL_PATH:
            return os.path.dirname(task.path)
        return None

    def task_at(self, row: int) -> Task:
        return self._rows[row]

    def tasks(self) -> List[Task]:
        return self._rows

    def set_tasks(self, tasks: Iterable[Task]) -> None:
        self.beginResetModel()
        self._rows = list(tasks)
        self._index = {t.id: i for i, t in enumerate(self._rows)}
        self._live.clear()
        self.endResetModel()

    def add_tasks(self, tasks: List[Task]) -> None:
        tasks = [t for t in tasks if t.id not in self._index]
        if not tasks:
            return
        start = len(self._rows)
        self.beginInsertRows(QModelIndex(), start, start + len(tasks) - 1)
        for task in tasks:
            self._index[task.id] = len(self._rows)
            self._rows.append(task)
        self.endInsertRows()

    def update_tasks(self, tasks: List[Task]) -> None:
        for task in tasks:
            row = self._index.get(task.id)
            if row is None:
                continue
            self._rows[row] = task
            if task.status != DOWNLOADING:
                self._live.pop(task.id, None)
            self.dataChanged.emit(self.index(row, 0), self.index(row, len(COLUMNS) - 1))

    def remove_ids(self, ids: Set[int]) -> None:
        if not ids:
            return
        self.beginResetModel()
        self._rows = [t for t in self._rows if t.id not in ids]
        self._index = {t.id: i for i, t in enumerate(self._rows)}
        for task_id in ids:
            self._live.pop(task_id, None)
        self.endResetModel()

    def set_live(self, live: Dict[int, Tuple[int, int, float]]) -> float:
        """Apply live progress; returns the total speed."""
        touched = set(live) | set(self._live)
        self._live = {k: v for k, v in live.items() if k in self._index}
        for task_id in touched:
            row = self._index.get(task_id)
            if row is not None:
                self.dataChanged.emit(self.index(row, COL_PROGRESS), self.index(row, COL_SPEED))
        return sum(v[2] for v in self._live.values())


class TaskFilterProxy(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._statuses: Optional[Set[str]] = None
        self._text = ""
        self.setSortRole(Qt.UserRole)

    def set_statuses(self, statuses: Optional[Iterable[str]]) -> None:
        self._statuses = set(statuses) if statuses else None
        self.invalidateFilter()

    def set_text(self, text: str) -> None:
        self._text = text.strip().lower()
        self.invalidateFilter()

    def filterAcceptsRow(self, source_row, source_parent):
        task: Task = self.sourceModel().task_at(source_row)
        if self._statuses is not None and task.status not in self._statuses:
            return False
        if self._text:
            haystack = f"{task.name} {task.post_id} {task.post_title} {task.artist} {task.error}".lower()
            return self._text in haystack
        return True

    def lessThan(self, left, right):
        a = left.data(Qt.UserRole)
        b = right.data(Qt.UserRole)
        try:
            return a < b
        except TypeError:
            return str(a) < str(b)


class ProgressDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        value = index.data(ProgressRole) or 0
        opt = QStyleOptionProgressBar()
        opt.rect = option.rect.adjusted(3, 4, -3, -4)
        opt.minimum, opt.maximum, opt.progress = 0, 100, value
        opt.text = f"{value}%"
        opt.textVisible = True
        if option.state & QStyle.State_Selected:
            painter.fillRect(option.rect, option.palette.highlight())
        QApplication.style().drawControl(QStyle.CE_ProgressBar, opt, painter)
