"""Read-only search result previews. All file I/O runs off the UI thread."""

import html
import threading
from pathlib import Path

from PySide6.QtCore import (
    QObject,
    QRunnable,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from haydar.config import IMAGE_EXTENSIONS, HaydarConfig, redirected
from haydar.search.hybrid import SearchResult
from haydar.search.preview import image_thumbnail, load_text_preview
from haydar.ui.theme import ThemeColors


def _load(path: Path, cancel=None) -> tuple[str, str | QImage]:
    if path.suffix.lower() in IMAGE_EXTENSIONS:
        image = QImage.fromData(image_thumbnail(path, cancel), "PNG")
        if image.isNull():
            raise ValueError("Unreadable image")
        return "Image preview", image

    return load_text_preview(path, cancel)


class _Signals(QObject):
    loaded = Signal(int, str, object, bool)


class _LoadPreview(QRunnable):
    def __init__(self, path: Path, request: int, config: HaydarConfig | None):
        super().__init__()
        self.config = config
        self.request = request
        self.path = path
        self.signals = _Signals()
        self.cancelled = threading.Event()

    def run(self):
        if self.cancelled.is_set():
            return
        try:
            if self.config is not None:
                self.config.refresh_scope()
                if not self.config.allows(self.path, available=False) or redirected(self.path):
                    raise PermissionError
            status, body = _load(self.path, self.cancelled)
        except FileNotFoundError:
            self.signals.loaded.emit(self.request, "File no longer found.", "", False)
        except PermissionError:
            self.signals.loaded.emit(self.request, "Access denied.", "", False)
        except Exception:
            self.signals.loaded.emit(self.request, "Preview unavailable.", "", True)
        else:
            if not self.cancelled.is_set():
                self.signals.loaded.emit(self.request, status, body, True)


class PreviewPane(QWidget):
    close_requested = Signal()
    open_requested = Signal(str)

    def __init__(self, config: HaydarConfig | None = None):
        super().__init__()
        self.config = config
        self.setAccessibleName("File preview")
        self.setMinimumWidth(260)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._request = 0
        self._cancel_load: threading.Event | None = None
        self._image = QPixmap()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._start_load)
        self.setStyleSheet(
            f"QLabel, QLineEdit, QPlainTextEdit, QPushButton {{ color: {ThemeColors.TEXT_PRIMARY}; }}"
            f"QLineEdit {{ background: transparent; border: none; color: {ThemeColors.TEXT_MUTED}; font-size: 12px; }}"
            f"QPlainTextEdit, QPushButton {{ background: {ThemeColors.BG_INPUT};"
            f" border: 1px solid {ThemeColors.HAIRLINE_QSS}; border-radius: 6px; padding: 7px; }}"
            f"QPushButton:hover {{ background: {ThemeColors.BG_HOVER}; }}"
            f"QPushButton#openFile:enabled {{ background: {ThemeColors.ACCENT}; color: white; }}"
            f"QPushButton:disabled {{ color: {ThemeColors.TEXT_MUTED}; }}"
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 16, 12)
        layout.setSpacing(6)
        header = QHBoxLayout()
        self.title = QLabel()
        self.title.setTextFormat(Qt.PlainText)
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.title.setStyleSheet("font-size: 15px; font-weight: 600;")
        header.addWidget(self.title, 1)
        close = QPushButton("×")
        close.setAccessibleName("Close preview")
        close.setToolTip("Close preview (Esc)")
        close.setFixedSize(28, 28)
        close.setStyleSheet("font-size: 18px; padding: 0;")
        close.clicked.connect(self.close_requested)
        header.addWidget(close)
        layout.addLayout(header)
        self.path = QLineEdit()
        self.path.setReadOnly(True)
        self.path.setAccessibleName("File path")
        layout.addWidget(self.path)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setAccessibleName("File contents")
        layout.addWidget(self.text, 1)
        self.image = QLabel()
        self.image.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.image.setAlignment(Qt.AlignCenter)
        self.image.hide()
        layout.addWidget(self.image, 1)

        footer = QHBoxLayout()
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.status.setStyleSheet(f"color: {ThemeColors.TEXT_MUTED}; font-size: 12px;")
        footer.addWidget(self.status, 1)
        self.open_button = QPushButton("Open file")
        self.open_button.setObjectName("openFile")
        self.open_button.clicked.connect(lambda: self.open_requested.emit(self.path.text()))
        footer.addWidget(self.open_button)
        layout.addLayout(footer)

    def busy(self) -> bool:
        return self._pool.activeThreadCount() > 0

    def clear(self):
        self._timer.stop()
        self._pool.clear()
        if self._cancel_load:
            self._cancel_load.set()
            self._cancel_load = None
        self._request += 1
        self.open_button.setEnabled(False)
        self.path.clear()
        self.path.setToolTip("")
        self.title.clear()
        self.title.setToolTip("")
        self.status.clear()
        self.query = self.snippet = self.passage = ""
        self.match_start = None
        self.text.clear()
        self.image.clear()
        self._image = QPixmap()
        self.image.hide()
        self.text.show()

    def preview(self, result: SearchResult, query: str):
        self.clear()
        self.title.setText(result.filename)
        self.title.setToolTip(html.escape(result.filename))
        self.path.setText(result.file_path)
        self.path.setToolTip(html.escape(result.file_path))
        self.status.setText("Loading preview…")
        self.match_start = result.match_start
        self.passage = result.passage
        self.query = query.strip()
        self.snippet = result.snippet.strip(". ")
        # Skip intermediate rows while the user holds an arrow key.
        self._timer.start(90)

    def _start_load(self):
        job = _LoadPreview(Path(self.path.text()), self._request, self.config)
        self._cancel_load = job.cancelled
        job.signals.loaded.connect(self._display)
        self._pool.start(job)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._fit_image()

    def _fit_image(self):
        if not self._image.isNull():
            size = self.image.size().boundedTo(self._image.size())
            self.image.setPixmap(self._image.scaled(size, Qt.KeepAspectRatio, Qt.SmoothTransformation))

    @Slot(int, str, object, bool)
    def _display(self, request: int, status: str, body: str | QImage, can_open: bool) -> None:
        if request != self._request:
            return
        if self.config is not None:
            self.config.refresh_scope()
            if not self.config.allows(Path(self.path.text()), available=False):
                self.clear()
                return
        self.status.setText(status)
        self.setAccessibleDescription(f"{self.title.text()}. {status}")
        self.open_button.setEnabled(can_open)
        if isinstance(body, QImage):
            self.text.hide()
            self._image = QPixmap.fromImage(body)
            self.image.show()
            self.layout().activate()
            self._fit_image()
        elif body:
            start = self.match_start
            if start is not None and self.passage and body.startswith(self.passage, start):
                # Use decoded offsets only when the indexed passage still agrees.
                body = body[max(0, start - 512):]
                if start > 512:
                    self.status.setText("Excerpt near indexed passage")
            elif status.startswith("Partial") and self.snippet and (
                (start is not None and start >= len(body)) or self.snippet not in body
            ):
                self.status.setText("Match outside preview or file changed")
                body = f"Search result excerpt\n\n{self.snippet}\n\nBeginning of file\n\n{body}"
            self.text.setPlainText(body)
            for term in (self.snippet, self.query, *self.query.split()[:8]):
                if term and self.text.find(term):
                    self.text.centerCursor()
                    break
        elif can_open and self.snippet:
            self.text.setPlainText(f"Search result excerpt\n\n{self.snippet}")
