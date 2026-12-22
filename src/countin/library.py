"""Local song library, including imports that have never been opened."""
import json
from collections import Counter
import re
import time
from pathlib import Path

from PySide6.QtCore import (
    Qt, QPointF, QRect, QSize, QSettings, QSignalBlocker, QThreadPool, QUrl, QObject, Signal, QTimer, QItemSelectionModel,
)
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QImageReader, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QComboBox, QDialog, QHBoxLayout, QInputDialog,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton, QSlider, QStyle,
    QSizePolicy, QStackedWidget, QStyledItemDelegate, QVBoxLayout, QWidget,
)

from . import studio, projects
from .core import cloud, io, songs, stemcache
from .export import source_revision
from .i18n import _
from .jobs import Job
from .session import Track

# Old JPEGs may be upscaled from 120 px. The limit records the rendering
# policy, not the dimensions of an original that was already smaller.
COVER_LIMIT = 512


def metadata(info):
    return dict(title=info.tags.get("title"), artist=info.tags.get("artist", ""),
                album=info.tags.get("album", ""), duration=info.duration,
                codec=info.codec, bits=info.bits, bitrate=info.bitrate, sr=info.sr,
                channels=info.channels, has_cover=info.cover_stream is not None)


def cache_metadata(path, revision, data):
    # Keep disposable metadata beside the cover, separate from practice history.
    target = studio.artwork(path).with_suffix(".json")
    try:
        songs._write(target, [revision, data])
    except OSError:
        pass


def cached_metadata(path, revision):
    try:
        saved, data = json.loads(studio.artwork(path).with_suffix(".json").read_text(encoding="utf-8"))
        if saved == list(revision) and isinstance(data, dict):
            if not data.get("codec") or all(k in data for k in ("sr", "channels", "bits", "bitrate")):
                return data
    except (OSError, ValueError, TypeError):
        pass
    return None


def read_card(track, revision, digest, check_cancel):
    from .gui import _album_art

    data = dict(metadata(track.info), digest=digest)
    cached = cached_metadata(track.path, revision)
    image = None
    if data["has_cover"]:
        if cached and cached.get("cover_limit") == COVER_LIMIT:
            thumbnail = QImageReader(str(studio.artwork(track.path))).read()
            if not thumbnail.isNull():
                image = thumbnail
                data["cover_limit"] = COVER_LIMIT
        if image is None:
            image = _album_art(track, check_cancel)
            if source_revision(track.path) != revision:
                return None, None
            if image is not None and studio.remember_cover(track.path, image):
                data["cover_limit"] = COVER_LIMIT
    if cached != data:
        cache_metadata(track.path, revision, data)
    return data, image


def scan(job, paths, directory, removed=frozenset()):
    from .gui import AUDIO_EXT

    def yield_to_audio():
        job.check_cancel()
        while (work := job.work) is not None and work.lock.locked():
            job.cancelled.wait(.15)
            job.check_cancel()

    try:
        downloads = sorted((p for p in directory.iterdir() if p.suffix.lower() in AUDIO_EXT and p.is_file()),
                           key=lambda p: p.name.casefold())
    except OSError:
        # The history is still useful if the imports directory is temporarily inaccessible.
        downloads = []
    files, imported, pending = {}, set(), []
    revisions = {}
    for path in dict.fromkeys([*map(Path, paths), *downloads]):
        job.check_cancel()
        if str(path) in removed:
            continue
        try:
            revisions[path] = source_revision(path)
        except OSError:
            if path.parent != directory:
                files[str(path)] = {"missing": True}
    sizes = Counter(r[3] for r in revisions.values())
    seen = {}
    for path, revision in revisions.items():
        job.check_cancel()
        data = cached_metadata(path, revision) or {}
        # Only read whole files for size collisions. Reuse the song editor's content key.
        if sizes[revision[3]] > 1 and not data.get("digest"):
            try:
                data["digest"] = songs.key(path, check_cancel=yield_to_audio)
                cache_metadata(path, revision, data)
            except OSError:
                pass
        name = str(path)
        first = seen.setdefault(data.get("digest") or name, name)
        if path.parent == directory:
            imported.add(first)
        if first != name:
            files[first].setdefault("copies", []).append(name)
            files[first]["modified"] = max(files[first]["modified"], revision[2] / 1e9)
            continue
        files[name] = dict(data, modified=revision[2] / 1e9)
        has_art = data.get("has_cover", True)
        readable = has_art and QImageReader(str(studio.artwork(path))).canRead()
        if not data.get("codec") or (has_art and (not readable or data.get("cover_limit") != COVER_LIMIT)):
            # Keep the previous thumbnail visible during the one-time upgrade.
            files[name]["has_cover"] = bool(data.get("codec") and readable)
            pending.append((path, revision, data.get("digest")))
    # Show the collection before starting any ffprobe processes.
    job.signals.decoded.emit((files, imported))
    batch, last = {}, time.monotonic()
    for path, revision, digest in pending:
        yield_to_audio()
        try:
            info = io.probe(path, check_cancel=job.check_cancel)
            data, _ = read_card(Track(path, info=info), revision, digest, job.check_cancel)
            if data is not None:
                batch[str(path)] = data
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            batch[str(path)] = {"unreadable": True}
        if time.monotonic() - last >= .35:
            job.signals.decoded.emit((batch, None))
            batch, last = {}, time.monotonic()
    return batch, None


def audio_text(data, path):
    if not data.get("codec"):
        return Path(path).suffix[1:].upper()
    info = io.AudioInfo(**{k: data[k] for k in ("sr", "channels", "codec", "bits", "bitrate")})
    return " · ".join(io.describe(info).split(" · ")[:3])


def quality(data):
    return (data.get("bits", 0), data.get("sr", 0) if data.get("bits") else 0,
            data.get("bitrate", 0), data.get("sr", 0))


def paint_cover(painter, rect, icon):
    # A file-backed QIcon keeps its first decode as the source for every
    # screen. Prime it at thumbnail resolution before requesting display pixels.
    sizes = icon.availableSizes()
    if sizes:
        icon.pixmap(sizes[0], 1.)
    pix = icon.pixmap(rect.size(), painter.device().devicePixelRatioF())
    if pix.isNull():
        return
    target = QRect(rect.topLeft(), pix.size().scaled(rect.size(), Qt.KeepAspectRatio))
    target.moveCenter(rect.center())
    painter.drawPixmap(target, pix)


class SongCard(QStyledItemDelegate):
    """Keep labels aligned even when a song has no cover or a very long title."""

    def sizeHint(self, option, index):
        return self.parent().gridSize()

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        selected = option.state & QStyle.State_Selected
        box = option.rect.adjusted(3, 3, -3, -3)
        from .theme import is_dark
        dark = is_dark(QApplication.instance())
        ink = QColor("#edf3fa" if dark else "#192637")
        accent = QColor("#54acff" if dark else "#0769cf")
        fill = QColor("#222a34" if dark else "#ffffff")
        library = isinstance(self.parent(), LibraryGrid)
        hovered = option.state & QStyle.State_MouseOver
        if selected or (hovered and not library):
            fill = QColor(accent)
            fill.setAlpha(52 if selected else 24)
        painter.setBrush(fill)
        painter.setPen(accent if selected else Qt.NoPen)
        painter.drawRoundedRect(box, 11, 11)
        if library and (selected or hovered):
            # Draw a single round indicator on every platform, independent of the native checkbox style.
            center = QPointF(self.parent().check_rect(option.rect).center())
            if selected:
                painter.setPen(Qt.NoPen)
                painter.setBrush(accent)
                painter.drawEllipse(center, 10, 10)
                tick = QColor("#09283e" if dark else "#ffffff")
                painter.setPen(QPen(tick, 2.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                painter.drawPolyline([center + QPointF(-4.5, 0), center + QPointF(-1, 3.5), center + QPointF(5, -3.5)])
            else:
                painter.setPen(QPen(accent, 1.5))
                painter.setBrush(Qt.NoBrush)
                painter.drawEllipse(center, 9.25, 9.25)
        size = box.height()-79
        art = QRect(box.center().x()-size//2, box.top()+9, size, size)
        icon = index.data(Qt.DecorationRole)
        if icon and not icon.isNull():
            paint_cover(painter, art, icon)
        else:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#2b3949" if dark else "#f8fafc"))
            painter.drawRoundedRect(art, 8, 8)
            font = option.font
            font.setPixelSize(40)
            painter.setFont(font)
            painter.setPen(accent)
            painter.drawText(art, Qt.AlignCenter, "♫")
        caption = index.data(Qt.UserRole + 1)
        if caption:
            state = index.data(Qt.UserRole + 2)
            colors = {"local": "#007958", "cloud": "#0769cf", "error": "#b32a40", "pending": "#80540a"}
            font = option.font
            font.setPixelSize(12)
            font.setBold(True)
            painter.setFont(font)
            width = min(box.width()-10, painter.fontMetrics().horizontalAdvance(caption)+18)
            badge = QRect(box.center().x()-width//2, art.bottom()-20, width, 22)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(colors.get(state, "#475768")))
            painter.drawRoundedRect(badge, 9, 9)
            painter.setPen(Qt.white)
            painter.drawText(badge, Qt.AlignCenter, caption)
        for n, line in enumerate(index.data().split("\n")):
            font = option.font
            font.setPixelSize((14, 13, 12)[n])
            font.setBold(n == 0)
            painter.setFont(font)
            painter.setPen(ink)
            painter.setOpacity(1 if n == 0 else .78)
            area = QRect(box.left()+6, art.bottom()+5+19*n, box.width()-12, 19)
            painter.drawText(area, Qt.AlignCenter, painter.fontMetrics().elidedText(line, Qt.ElideRight, area.width()))
        painter.restore()


class LibraryIndex(QObject):
    """One scan per window. Closing a view does not discard pending artwork."""
    changed = Signal(object)
    failed = Signal(str)

    def __init__(self, window):
        super().__init__(window)
        self.job = self.batch = None
        self.batch_status = ""
        self.batch_context = None
        self.files = {}
        self.imported = set()

    batch_changed = Signal()

    def start_batch(self, paths, mode="local"):
        from .separation import library_cache, prepare_library
        if self.batch or not paths:
            return
        self.batch_context = self._cache_context()
        args = (prepare_library, paths) if mode == "local" else (library_cache, paths, mode == "download")
        owner = self.parent()
        job = self.batch = Job(*args, priority=4, work=owner.audio_work if owner.conserve_resources else None)
        job.signals.decoded.connect(self._availability)
        job.signals.progress.connect(self._batch_progress)
        job.signals.done.connect(self._batch_done if mode == "local" else self._batch_finish)
        job.signals.failed.connect(self._batch_finish)
        job.signals.cancelled.connect(self._batch_cancelled)
        self._batch_progress(_("Проверяю кэш…"), 0, 0)
        QThreadPool.globalInstance().start(job, -1)

    def _availability(self, result):
        p, state = result
        if p in self.files:
            self.files[p]["availability"] = state
            self.changed.emit([p])

    def cancel_batch(self):
        if self.batch:
            self.batch.cancelled.set()
            self.batch_changed.emit()

    def _batch_progress(self, text, n, total):
        self.batch_status = text + (f" · {n * 100 // total}%" if total else "")
        self.batch_changed.emit()

    def _batch_done(self, result):
        ready, created, failed, evicted = result
        status = _("В кэше: {n} · новых: {m}", n=ready, m=created)
        if failed:
            status += _(" · ошибок: {n}", n=len(failed)) + " — " + ", ".join(failed)
        if evicted:
            status += _(" · увеличьте лимит кэша")
        self._batch_finish(status)

    def _batch_cancelled(self):
        self._batch_finish(_("Остановлено. Готовые дорожки сохранены."))

    def _batch_finish(self, status):
        self.batch = None
        self.batch_status = status
        self.batch_changed.emit()

    def start(self, *, foreground=False):
        db = studio.stored("library", {})
        recent = QSettings().value("recent/files", []) or []
        # Choose the most recently opened copy as the representative.
        paths = tuple(dict.fromkeys([p for p in recent if isinstance(p, str)]
                                    + sorted(db, key=lambda p: -db[p].get("opened", 0))))
        args = (paths, songs.imports_dir(), frozenset(studio.stored("library_removed", [])))
        if self.job and self.job.args == args:
            if foreground:
                self.job.work = None
            return True
        self.stop()
        owner = self.parent()
        work = owner.audio_work if not foreground and owner.conserve_resources else None
        self.job = Job(scan, *args, work=work)
        self.job.signals.decoded.connect(self.update_batch)
        self.job.signals.done.connect(self.complete)
        self.job.signals.failed.connect(self.error)
        QThreadPool.globalInstance().start(self.job, -1)
        return False

    def background(self):
        owner = self.parent()
        if self.job and owner.conserve_resources:
            self.job.work = owner.audio_work

    def stop(self):
        if self.job:
            self.job.cancelled.set()
            self.job = None

    @staticmethod
    def _cache_context():
        from .separation import CLOUD_KEY, cloud_overlap, pref_bool
        return stemcache.PRECISION, cloud.AVAILABLE and pref_bool(CLOUD_KEY, False), cloud_overlap()

    def update_batch(self, result):
        if not self.job or self.sender() is not self.job.signals:
            return
        batch, imported = result
        if imported is not None:
            if self.batch_context != self._cache_context():
                self.batch_status = ""
                self.batch_context = None
            for p, data in batch.items():
                old = self.files.get(p, {}) if self.batch_context else {}
                if "availability" in old and old.get("modified") == data.get("modified"):
                    data["availability"] = old["availability"]
            self.files, self.imported = batch, imported
            self.changed.emit(None)
        elif batch:
            for p, data in batch.items():
                if p in self.files:
                    self.files[p].update(data)
            self.changed.emit(batch)

    def complete(self, result):
        if self.job and self.sender() is self.job.signals:
            self.update_batch(result)
            self.job = None

    def error(self, error):
        if self.job and self.sender() is self.job.signals:
            self.job = None
            self.failed.emit(error)


class LibraryGrid(QListWidget):
    """Clicking the indicator toggles the same selection as Cmd/Ctrl-click."""

    @staticmethod
    def check_rect(rect):
        return QRect(rect.right()-36, rect.top()+9, 28, 28)

    def check_at(self, event):
        pos = event.position().toPoint()
        item = self.itemAt(pos)
        if item and event.button() == Qt.LeftButton and self.check_rect(self.visualItemRect(item)).contains(pos):
            return item

    def mousePressEvent(self, event):
        item = self.check_at(event)
        if item is None:
            return super().mousePressEvent(event)
        item.setSelected(not item.isSelected())
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if self.check_at(event) is None:
            return super().mouseDoubleClickEvent(event)
        event.accept()


def card_grid(kind=QListWidget):
    grid = kind(viewMode=QListWidget.IconMode, movement=QListWidget.Static,
                       resizeMode=QListWidget.Adjust, gridSize=QSize(199, 191))
    grid.setItemDelegate(SongCard(grid))
    grid.setUniformItemSizes(True)
    grid.setMouseTracking(True)
    return grid


def add_card(grid, p, data, icons, item=None):
    title = data.get("title") or re.sub(r" - [0-9a-f]{8}$", "", Path(p).stem)
    if data.get("star"):
        title = "★ " + title
    text = "\n".join(" ".join(s.splitlines()) for s in (title, data.get("artist") or "—", audio_text(data, p)))
    if p not in icons:
        cover = studio.artwork(p)
        icons[p] = QIcon(str(cover)) if data.get("has_cover", True) and cover.is_file() else QIcon()
    if item is None:
        item = QListWidgetItem(icons[p], text, grid)
    else:
        item.setIcon(icons[p])
        item.setText(text)

    state = data.get("availability")
    caption = {"local": _("На диске"), "cloud": _("В облаке"), "missing": _("Нужно разделить"),
               "pending": _("В очереди"), "unknown": _("Нет на диске"), "error": _("Ошибка проверки")}.get(state)
    item.setData(Qt.UserRole + 1, caption)
    item.setData(Qt.UserRole + 2, state)
    item.setToolTip(f"{text}\n{p}" + (f"\n{caption}" if caption else ""))
    item.setData(Qt.UserRole, p)
    return item


class RecentRow(QWidget):
    def __init__(self, window):
        super().__init__()
        self.owner = window
        self.paths = []
        self.grid = card_grid()
        self.grid.setWrapping(False)
        self.grid.setFrameShape(QListWidget.NoFrame)
        self.grid.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.grid.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.grid.setCursor(Qt.PointingHandCursor)
        self.grid.setStyleSheet("QListWidget {background: transparent; border: none; padding: 0}")
        self.grid.itemClicked.connect(self.open_song)
        self.grid.itemActivated.connect(self.open_song)
        self.more = QPushButton("…", objectName="recentMore", cursor=Qt.PointingHandCursor)
        self.more.setFixedSize(44, 44)
        self.more.setAccessibleName(_("Открыть недавние"))
        self.more.setToolTip(_("Открыть недавние"))
        self.more.clicked.connect(lambda: studio.library(window, recent=True))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 10, 0, 0)
        layout.addWidget(QLabel(_("Недавние"), objectName="field"))
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self.grid, 1)
        row.addWidget(self.more)
        row.addStretch()
        layout.addLayout(row)
        self.grid.setFixedHeight(self.grid.gridSize().height())
        window.library_index.changed.connect(self.refresh)

    def open_song(self, item):
        if self.isVisible():
            self.owner.open_files([Path(item.data(Qt.UserRole))])

    def refresh(self, changed=None):
        if changed is not None and not any(p in changed for p in self.paths):
            return
        index = self.owner.library_index
        db = studio.stored("library", {})
        self.grid.clear()
        copies = {c for p in self.paths for c in index.files.get(p, {}).get("copies", [])}
        for p in self.paths:
            if p not in copies:
                add_card(self.grid, p, {**db.get(p, {}), **index.files.get(p, {})}, {})
        self.fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit()

    def fit(self):
        width = self.grid.gridSize().width()
        overflow = self.grid.count() * width > self.width()
        available = self.width() - (self.more.width() + 8 if overflow else 0)
        limit = min(self.grid.count(), max(0, available // width))
        self.more.setVisible(overflow)
        self.grid.setMaximumWidth(limit * width)
        for i in range(self.grid.count()):
            self.grid.item(i).setHidden(i >= limit)


class LibraryDialog(QDialog):
    def __init__(self, window, *, recent=False):
        super().__init__(window, windowTitle=_("Библиотека"))
        studio.decorate(self, 880)
        self.owner = window
        self.db = studio.collection(window)
        self.recent = {p: i for i, p in enumerate(QSettings().value("recent/files", []) or []) if isinstance(p, str)}
        self.imported = set()
        self.files = {}
        self.icons = {}
        self.directory = songs.imports_dir()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(11)
        self.search = QLineEdit(placeholderText=_("Песня, исполнитель, альбом, BPM, тональность"))
        self.search.setClearButtonEnabled(True)
        self.sort = QComboBox()
        self.sort.addItems([_("Сначала новые"), _("По исполнителю"), _("По названию"), _("По качеству")])
        self.sort.setMinimumHeight(31)
        self.sort.setAccessibleName(_("Сортировка"))
        head = studio.row(layout, QLabel(self.windowTitle(), objectName="headline"), self.search, self.sort)
        head.setStretch(1, 1)
        self.query = {}
        self.filter_b = QPushButton(_("Фильтры"), checkable=True, clicked=lambda: projects.filters(self))
        head.addWidget(self.filter_b)
        self.modes = QButtonGroup(self)
        tabs = QHBoxLayout()
        tabs.setSpacing(5)
        layout.addLayout(tabs)
        for group, text in enumerate([_("Все песни"), _("Избранное"), _("Разучиваю"), _("Выучено"),
                                      _("Недавние"), _("Скачанные")]):
            self.modes.addButton(QPushButton(text, checkable=True), group)
        for group in (0, 4, 5, 1, 2, 3):
            tabs.addWidget(self.modes.button(group))
        self.modes.button(4 if recent else 0).setChecked(True)
        self.grid = card_grid(LibraryGrid)
        self.grid.setMinimumHeight(200)
        self.cover_size = QSlider(Qt.Horizontal, minimum=64, maximum=200, accessibleName=_("Размер обложек"))
        self.cover_size.setFixedWidth(126)
        self.cover_size.setValue(QSettings().value("library/coverSize", 106, type=int))
        # Coalesce slider drag events. Keyboard changes and release stay immediate.
        self.cover_timer = QTimer(self, singleShot=True, interval=16)
        self.cover_timer.timeout.connect(self._apply_cover_size)
        self.cover_size.valueChanged.connect(self._queue_cover_size)
        self.cover_size.sliderReleased.connect(self._apply_cover_size)
        self.resize_cards(self.cover_size.value())
        self.grid.setContextMenuPolicy(Qt.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self.card_menu)
        self.grid.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.grid.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.pages = QStackedWidget()
        self.pages.addWidget(self.grid)
        layout.addWidget(self.pages, 1)
        self.empty = QLabel(_("Читаю библиотеку…"), alignment=Qt.AlignCenter, minimumHeight=200)
        self.pages.addWidget(self.empty)
        self.pages.setCurrentWidget(self.empty)
        self.details = QLabel(textFormat=Qt.PlainText, minimumWidth=0)
        self.details.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.details.setFixedHeight(44)
        self.count = QLabel(objectName="secondary")
        studio.row(layout, self.details, self.count, QLabel(_("Обложки")), self.cover_size).setStretch(0, 1)
        self.prepare = QPushButton(_("Разделить все локально"), clicked=lambda: self._batch_click("local"))
        self.prepare.setMinimumWidth(self.prepare.sizeHint().width())
        self.inspect_cache = QPushButton(_("Проверить дорожки"), clicked=lambda: self._batch_click("check"))
        self.download = QPushButton(_("Скачать все готовые дорожки"), clicked=lambda: self._batch_click("download"))
        self.download.setToolTip(_("Только из общего кэша. Без разделения и списания лимита."))
        self.batch_label = QLabel(objectName="secondary", textFormat=Qt.PlainText)
        self.batch_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        studio.row(layout, self.inspect_cache, self.download, None, self.prepare)
        self.download.setVisible(cloud.AVAILABLE)
        layout.addWidget(self.batch_label)
        window.library_index.batch_changed.connect(self._batch_state)
        self._batch_state()
        self.star = QPushButton("★", toolTip=_("Избранное"))
        self.study = QPushButton(_("Разучиваю"))
        self.done_b = QPushButton(_("Выучено"))
        self.create = QPushButton(_("Создать сет-лист"))
        self.folder = QPushButton(_("Открыть папку"))
        self.resume = QPushButton(_("Продолжить"))
        self.load = QPushButton(_("Открыть"), objectName="go", default=True)
        studio.row(layout, studio.close_button(self), self.star, self.study, self.done_b, self.create,
                   None, self.folder, self.resume, self.load)
        for b in self.findChildren(QPushButton):
            b.setAutoDefault(False)
        self.star.clicked.connect(lambda: self.save_selection(1))
        self.study.clicked.connect(lambda: self.save_selection(2))
        self.done_b.clicked.connect(lambda: self.save_selection(3))
        self.create.clicked.connect(self.make_set)
        self.folder.clicked.connect(self.show_folder)
        self.load.clicked.connect(lambda: self.choose(False))
        self.resume.clicked.connect(lambda: self.choose(True))
        self._order, self._rows = [], {}
        self._search_timer = QTimer(self, singleShot=True, interval=100, timeout=self.refresh)
        self.search.textChanged.connect(lambda: self._search_timer.start() if len(self.files) > 500 else self.refresh())
        self.sort.currentIndexChanged.connect(self.refresh)
        self.modes.idClicked.connect(self.refresh)
        self.grid.itemSelectionChanged.connect(self.describe)
        self.grid.itemDoubleClicked.connect(self.open_card)
        area = self.screen().availableGeometry()
        self.resize(min(880, area.width()-40), min(620, area.height()-70))
        self.describe()
        index = window.library_index
        index.changed.connect(self.updated)
        index.failed.connect(self.failed)
        self.finished.connect(index.background)
        if index.start(foreground=True) and index.files:
            self.updated(None)

    def _queue_cover_size(self, _size):
        if self.cover_size.isSliderDown():
            if not self.cover_timer.isActive():
                self.cover_timer.start()
        else:
            self._apply_cover_size()

    def _apply_cover_size(self):
        self.cover_timer.stop()
        size = self.cover_size.value()
        if self.grid.gridSize().width() != size + 93:
            self.resize_cards(size)
        if not self.cover_size.isSliderDown():
            QSettings().setValue("library/coverSize", size)

    def resize_cards(self, size):
        dimensions = QSize(size+93, size+85)
        self.grid.setGridSize(dimensions)
        # One layout pass for the whole grid, even for thousands of songs.
        self.grid.doItemsLayout()
        if self.grid.currentItem():
            self.grid.scrollToItem(self.grid.currentItem())


    def open_card(self, item):
        path = item.data(Qt.UserRole)
        studio.open_queue(self.owner, self, [path], path)

    def card_menu(self, pos):
        item = self.grid.itemAt(pos)
        if item is None:
            return
        if not item.isSelected():
            self.grid.setCurrentItem(item, QItemSelectionModel.ClearAndSelect)
        paths = self.paths()
        menu = QMenu(self)
        menu.setAttribute(Qt.WA_DeleteOnClose)
        remove = menu.addAction(_("Убрать из библиотеки"))
        menu.addAction(_("Организация песен"), lambda: projects.organize(self, paths))
        remove.setEnabled(not self.owner.library_index.batch)
        remove.triggered.connect(lambda: self.remove_selected(paths))
        menu.popup(self.grid.viewport().mapToGlobal(pos))

    def remove_selected(self, paths):
        if not paths or self.owner.library_index.batch:
            return
        message = _("Убрать выбранные песни из библиотеки и недавних? Выбрано: {n}.", n=len(paths))
        message += "\n" + _("Файлы, дубли и настройки песен останутся на диске.")
        message += "\n" + _("Чтобы вернуть песню, откройте её файл снова.")
        if QMessageBox.question(self, _("Убрать из библиотеки"), message,
                                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        # Imports are discovered on every scan, including aliases of a single card.
        removed = set(studio.stored("library_removed", []))
        for p in paths:
            removed.add(p)
            removed.update(self.files.get(p, {}).get("copies", []))
        studio.save("library_removed", sorted(removed))
        self.recent = {p: i for p, i in self.recent.items() if p not in removed}
        QSettings().setValue("recent/files", list(self.recent))
        self.owner._show_recent()
        index = self.owner.library_index
        index.stop()
        index.files = {p: data for p, data in index.files.items() if p not in removed}
        index.imported = index.imported - removed
        index.batch_status = ""
        index.changed.emit(None)
        index.start(foreground=True)

    def _batch_click(self, mode):
        from .gui import ensure_assets
        index = self.owner.library_index
        if index.batch:
            index.cancel_batch()
            return
        paths = tuple(Path(p) for p, meta in self.files.items() if not meta.get("missing"))
        if mode in ("check", "download"):
            index.start_batch(paths, mode)
        elif paths and ensure_assets(self, "separator"):
            index.start_batch(paths)

    def _batch_state(self):
        index = self.owner.library_index
        job = index.batch
        self.prepare.setText(_("Остановить") if job else _("Разделить все локально"))
        self.prepare.setEnabled(not job.cancelled.is_set() if job else
                                any(not meta.get("missing") for meta in self.files.values()))
        self.inspect_cache.setEnabled(not job and self.prepare.isEnabled())
        self.download.setEnabled(self.inspect_cache.isEnabled())
        self.batch_label.setText(index.batch_status)
        self.batch_label.setToolTip(index.batch_status)

    def updated(self, changed):
        index = self.owner.library_index
        self.files, self.imported = index.files, index.imported
        self._batch_state()
        if changed is None:
            self.icons.clear()
        else:
            for p in changed:
                self.icons.pop(p, None)
        self.refresh(changed=changed)

    def failed(self, error):
        self.empty.setText(_("Не удалось прочитать библиотеку"))
        self.empty.setToolTip(error)

    def paths(self):
        return [x.data(Qt.UserRole) for x in sorted(self.grid.selectedItems(), key=self.grid.row)]

    def data(self, p):
        data = {**self.db.get(p, {}), **self.files[p]}
        for other in data.get("copies", []):
            old = self.db.get(other, {})
            for k in ("star", "status", "position", "bpm", "key", "gp", "stems"):
                if k in old:
                    data.setdefault(k, old[k])
        if not data.get("title"):
            title = Path(p).stem
            if p in self.imported:
                title = re.sub(r" - [0-9a-f]{8}$", "", title)
            data["title"] = title
        return data

    def describe(self):
        selected = self.paths()
        for b in (self.star, self.study, self.done_b, self.create, self.load):
            b.setEnabled(bool(selected))
        self.folder.setEnabled(bool(selected) or self.modes.checkedId() == 5)
        self.count.setText(_("Выбрано: {n} из {total}", n=len(selected), total=self.grid.count())
                           if len(selected) > 1 else _("Песен: {n}", n=self.grid.count()))
        data = self.data(selected[0]) if selected else {}
        self.resume.setEnabled(len(selected) == 1 and "position" in data)
        if not selected:
            self.details.setToolTip("")
            self.details.setText(_("Выберите песню"))
            return
        p = selected[0]
        meta = [data["title"], data.get("artist"), data.get("album"), data.get("key")]
        if data.get("bpm"):
            meta.append(f"{data['bpm']} BPM")
        if data.get("gp"):
            meta.append("Guitar Pro")
        if any((stemcache.folder() / k).is_dir() for k in data.get("stems", [])):
            meta.append(_("Дорожки"))
        if "position" in data:
            meta.append(studio.clock(data["position"]))
        technical = [audio_text(data, p)]
        if data.get("bits") and data.get("bitrate"):
            technical.append(f"{round(data['bitrate']/1000)} kbps")
        if data.get("duration"):
            seconds = round(data["duration"])
            technical.append(f"{seconds//60}:{seconds%60:02}")
        if data.get("copies"):
            technical.append(_("Копий: {n}", n=len(data["copies"])+1))
        if data.get("missing"):
            technical.append(_("Файл недоступен"))
        elif data.get("unreadable"):
            technical.append(_("Не удалось прочитать файл"))
        line = "  ·  ".join(filter(None, meta))
        tech = "  ·  ".join(technical)
        self.details.setText(self.details.fontMetrics().elidedText(line, Qt.ElideRight, max(100, self.details.width())) + "\n" + tech)
        self.details.setToolTip(f"{line}\n{tech}\n{p}")

    def refresh(self, *, changed=None):
        self._search_timer.stop()
        group = self.modes.checkedId()
        needle = self.search.text().casefold().strip()
        selected = set(self.paths())
        scroll = self.grid.verticalScrollBar()
        offset = scroll.value()
        entries = {}
        for p in self.files:
            data = self.data(p)
            if (group == 1 and not data.get("star") or group in (2, 3) and group != data.get("status")
                    or group == 4 and p not in self.recent or group == 5 and p not in self.imported):
                continue
            if self.query and not projects.matches(data, self.query):
                continue
            if needle not in " ".join(str(data.get(k, "")) for k in (
                    "title", "artist", "album", "bpm", "key", "tags", "folder", "note", "tuning", "bar_notes")).casefold():
                continue
            entries[p] = data
        mode = self.sort.currentIndex()

        def order(p):
            data = entries[p]
            title = data["title"].casefold()
            if mode == 1:
                artist = data.get("artist", "").casefold()
                return not artist, artist, title
            if mode == 2:
                return title
            if mode == 3:
                return (*(-n for n in quality(data)), title)
            if group == 4:
                return self.recent[p]
            when = data.get("modified", 0) if group == 5 else data.get("opened") or data.get("modified", 0)
            return -when, title

        paths = sorted(entries, key=order)
        with QSignalBlocker(self.grid):
            if self._order == paths and changed is not None:
                for p in changed:
                    if p in self._rows:
                        add_card(self.grid, p, entries[p], self.icons, self.grid.item(self._rows[p]))
            else:
                self.grid.clear()
                self._order = paths
                self._rows = {p: i for i, p in enumerate(paths)}
                for p in paths:
                    item = add_card(self.grid, p, entries[p], self.icons)
                    item.setSelected(p in selected)
        self.pages.setCurrentWidget(self.grid if entries else self.empty)
        self.empty.setText(_("Нет подходящих песен") if needle or group != 5 else _("Скачанных песен пока нет."))
        self.count.setText(_("Песен: {n}", n=len(entries)))
        scroll.setValue(offset)
        self.describe()

    def save_selection(self, idx=None):
        db = studio.stored("library", {})
        for p in self.paths():
            data = db.setdefault(p, {})
            track = self.data(p)
            # A downloaded track may be added to a set before its first playback.
            for key in ("title", "artist", "album", "duration"):
                if track.get(key):
                    data[key] = track[key]
            if idx is not None:
                mark = {"star": not track.get("star")} if idx == 1 else {"status": idx}
                data.update(mark)
                for copy in track.get("copies", ()):
                    db.setdefault(copy, {}).update(mark)
        studio.save("library", db)
        self.db.update(db)
        self.refresh()

    def show_folder(self):
        paths = self.paths()
        folder = self.directory if self.modes.checkedId() == 5 or not paths else Path(paths[0]).parent
        try:
            if folder == self.directory:
                folder.mkdir(parents=True, exist_ok=True)
            if folder.is_dir() and QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                return
        except OSError:
            pass
        QMessageBox.warning(self, self.windowTitle(), _("Не удалось открыть папку."))

    def make_set(self):
        selected = self.paths()
        sets = studio.stored("sets", {})
        name, ok = QInputDialog.getText(self, _("Сет-лист"), _("Название"))
        if ok and selected and name.strip():
            if name.strip() in sets:
                QMessageBox.warning(self, "Count-In", _("Такое имя уже есть"))
                return
            self.save_selection()
            sets[name.strip()] = selected
            studio.save("sets", sets)
            studio.setlists(self.owner, name.strip(), self)

    def choose(self, again):
        selected = self.paths()
        if selected:
            first = selected[0]
            studio.open_queue(self.owner, self, selected, first, self.data(first).get("position") if again else None)
