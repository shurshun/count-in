"""Local song library, including imports that have never been opened."""
import json
from collections import Counter
import re
import time
from pathlib import Path

from PySide6.QtCore import Qt, QRect, QSize, QSettings, QSignalBlocker, QThreadPool, QUrl
from PySide6.QtGui import QDesktopServices, QIcon, QPainter, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QComboBox, QDialog, QHBoxLayout, QInputDialog,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QStyle,
    QSizePolicy, QStackedWidget, QStyledItemDelegate, QVBoxLayout,
)

from . import studio
from .core import io, songs, stemcache
from .export import source_revision
from .i18n import _
from .jobs import Job
from .session import Track


def metadata(info):
    return dict(title=info.tags.get("title"), artist=info.tags.get("artist", ""),
                album=info.tags.get("album", ""), duration=info.duration,
                codec=info.codec, bits=info.bits, bitrate=info.bitrate, sr=info.sr,
                channels=info.channels)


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


def scan(job, paths, directory):
    from .gui import AUDIO_EXT, _album_art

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
                data["digest"] = songs.key(path, check_cancel=job.check_cancel)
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
        if not data.get("codec"):
            pending.append((path, revision, data.get("digest")))
    # Show the collection before starting any ffprobe processes.
    job.signals.decoded.emit((files, imported))
    batch, last = {}, time.monotonic()
    for path, revision, digest in pending:
        job.check_cancel()
        try:
            info = io.probe(path, check_cancel=job.check_cancel)
            image = _album_art(Track(path, info=info), job.check_cancel)
            if source_revision(path) != revision:
                continue
            if image is not None:
                studio.remember_cover(path, image)
            data = dict(metadata(info), digest=digest)
            cache_metadata(path, revision, data)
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


class SongCard(QStyledItemDelegate):
    """Keep labels aligned even when a song has no cover or a very long title."""

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        selected = option.state & QStyle.State_Selected
        box = option.rect.adjusted(3, 3, -3, -3)
        palette = option.palette
        accent = palette.color(QPalette.Highlight)
        fill = palette.color(QPalette.Window)
        if selected or option.state & QStyle.State_MouseOver:
            fill = palette.color(QPalette.Highlight)
            fill.setAlpha(52 if selected else 24)
        painter.setBrush(fill)
        painter.setPen(accent if selected else Qt.NoPen)
        painter.drawRoundedRect(box, 11, 11)
        art = QRect(box.center().x()-53, box.top()+9, 106, 106)
        icon = index.data(Qt.DecorationRole)
        if icon and not icon.isNull():
            icon.paint(painter, art)
        else:
            painter.setPen(Qt.NoPen)
            painter.setBrush(palette.color(QPalette.AlternateBase))
            painter.drawRoundedRect(art, 8, 8)
            font = option.font
            font.setPixelSize(40)
            painter.setFont(font)
            painter.setPen(accent)
            painter.drawText(art, Qt.AlignCenter, "♫")
        for n, line in enumerate(index.data().split("\n")):
            font = option.font
            font.setPixelSize((14, 13, 12)[n])
            font.setBold(n == 0)
            painter.setFont(font)
            painter.setPen(palette.color(QPalette.WindowText))
            painter.setOpacity(1 if n == 0 else .78)
            area = QRect(box.left()+6, art.bottom()+5+19*n, box.width()-12, 19)
            painter.drawText(area, Qt.AlignCenter, painter.fontMetrics().elidedText(line, Qt.ElideRight, area.width()))
        painter.restore()


class LibraryDialog(QDialog):
    def __init__(self, window):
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
        self.modes = QButtonGroup(self)
        tabs = QHBoxLayout()
        tabs.setSpacing(5)
        layout.addLayout(tabs)
        for group, text in enumerate([_("Все песни"), _("Избранное"), _("Разучиваю"), _("Выучено"),
                                      _("Недавние"), _("Скачанные")]):
            self.modes.addButton(QPushButton(text, checkable=True), group)
        for group in (0, 4, 5, 1, 2, 3):
            tabs.addWidget(self.modes.button(group))
        self.modes.button(0).setChecked(True)
        self.grid = QListWidget(viewMode=QListWidget.IconMode, movement=QListWidget.Static,
                                resizeMode=QListWidget.Adjust, gridSize=QSize(199, 191), minimumHeight=200)
        self.grid.setItemDelegate(SongCard(self.grid))
        self.grid.setUniformItemSizes(True)
        self.grid.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.grid.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.grid.setMouseTracking(True)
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
        studio.row(layout, self.details, None, self.count).setStretch(0, 1)
        self.star = QPushButton("★", toolTip=_("Избранное"))
        self.study = QPushButton(_("Разучиваю"))
        self.done_b = QPushButton(_("Выучено"))
        self.create = QPushButton(_("Создать сет-лист"))
        self.folder = QPushButton(_("Открыть папку"))
        self.resume = QPushButton(_("Продолжить"))
        self.load = QPushButton(_("Открыть"), objectName="go", default=True)
        studio.row(layout, self.star, self.study, self.done_b, self.create, None, self.folder, self.resume, self.load)
        for b in self.findChildren(QPushButton):
            b.setAutoDefault(False)
        self.star.clicked.connect(lambda: self.save_selection(1))
        self.study.clicked.connect(lambda: self.save_selection(2))
        self.done_b.clicked.connect(lambda: self.save_selection(3))
        self.create.clicked.connect(self.make_set)
        self.folder.clicked.connect(self.show_folder)
        self.load.clicked.connect(lambda: self.choose(False))
        self.resume.clicked.connect(lambda: self.choose(True))
        self.search.textChanged.connect(self.refresh)
        self.sort.currentIndexChanged.connect(self.refresh)
        self.modes.idClicked.connect(self.refresh)
        self.grid.itemSelectionChanged.connect(self.describe)
        self.grid.itemDoubleClicked.connect(lambda *_: self.choose(False))
        area = self.screen().availableGeometry()
        self.resize(min(880, area.width()-40), min(620, area.height()-70))
        self.describe()
        # Prefer the most recently opened file when several paths hold identical audio.
        known = sorted(self.db, key=lambda p: (self.recent.get(p, len(self.recent)), -self.db[p].get("opened", 0)))
        self.job = Job(scan, known, self.directory)
        self.job.signals.decoded.connect(self.updated)
        self.job.signals.done.connect(self.updated)
        self.job.signals.failed.connect(self.failed)
        self.finished.connect(self.stop_scan)
        QThreadPool.globalInstance().start(self.job)

    def stop_scan(self):
        self.job.cancelled.set()

    def updated(self, result):
        batch, imported = result
        if imported is not None:
            self.files, self.imported = batch, imported
        elif batch:
            for p, data in batch.items():
                self.files[p].update(data)
                self.icons.pop(p, None)
        else:
            return
        self.refresh()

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
        self.details.setText(self.details.fontMetrics().elidedText(line, Qt.ElideRight, self.width()-155) + "\n" + tech)
        self.details.setToolTip(f"{line}\n{tech}\n{p}")

    def refresh(self):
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
            if needle not in " ".join(str(data.get(k, "")) for k in ("title", "artist", "album", "bpm", "key")).casefold():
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

        with QSignalBlocker(self.grid):
            self.grid.clear()
            for p in sorted(entries, key=order):
                data = entries[p]
                title = ("★ " if data.get("star") else "") + data["title"]
                artist = data.get("artist") or "—"
                text = "\n".join(" ".join(s.splitlines()) for s in (title, artist, audio_text(data, p)))
                if p not in self.icons:
                    cover = studio.artwork(p)
                    self.icons[p] = QIcon(str(cover)) if cover.is_file() else QIcon()
                item = QListWidgetItem(self.icons[p], text, self.grid)
                item.setSizeHint(self.grid.gridSize())
                item.setToolTip(f"{text}\n{p}")
                item.setData(Qt.UserRole, p)
                item.setSelected(p in selected)
            if entries and not self.grid.selectedItems():
                self.grid.setCurrentRow(0)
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
