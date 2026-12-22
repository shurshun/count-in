"""Personal library fields, reusable filters and portable song versions."""
from bisect import bisect_right
from datetime import datetime
import json
import re
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from zipfile import ZipFile, BadZipFile
import shutil
import time

from PySide6.QtWidgets import (QCheckBox, QComboBox, QFormLayout, QLineEdit, QLabel,
                               QInputDialog, QFileDialog, QMessageBox, QPushButton, QListWidget)
from . import studio
from .core import songs
from .i18n import _


def matches(data, query):
    for key in ("folder", "tuning", "key", "tags"):
        needle = query.get(key, "").strip().casefold()
        actual = str(data.get(key, "")).casefold()
        if key == "tags":
            wanted = {s.strip() for s in needle.split(",") if s.strip()}
            if not wanted.issubset(s.strip() for s in actual.split(",")):
                return False
        elif needle and needle != actual:
            return False
    if query.get("duplicates") and not data.get("copies"):
        return False
    low, high = query.get("low", 0), query.get("high", 0)
    if not (low or high):
        return True
    try:
        return low <= float(data.get("bpm") or -1) <= (high or 999)
    except (TypeError, ValueError):
        return False


def fields(layout, values, extra):
    form = QFormLayout()
    layout.addLayout(form)
    boxes = {}
    for key, label in [("folder", _("Папка коллекции")), ("tags", _("Метки через запятую")),
                       ("tuning", _("Строй")), *extra]:
        boxes[key] = QLineEdit(values.get(key, ""), maxLength=2048)
        form.addRow(label, boxes[key])
    return boxes


def organize(view, paths):
    if not paths:
        return
    d, layout = studio.panel(view, _("Организация песен"))
    values = view.data(paths[0]) if len(paths) == 1 else {}
    if len(paths) > 1:
        layout.addWidget(QLabel(_("Пустые поля останутся без изменений.")))
    boxes = fields(layout, values, [("note", _("Заметка"))])
    if values.get("copies"):
        layout.addWidget(QLabel("\n".join(values["copies"]), wordWrap=True))
    if studio.buttons(d, layout):
        db = studio.stored("library", {})
        updates = {k: b.text().strip() for k, b in boxes.items() if len(paths) == 1 or b.text().strip()}
        for p in paths:
            db.setdefault(p, {}).update(updates)
            view.db.setdefault(p, {}).update(updates)
        studio.save("library", db)
        view.refresh()
    d.deleteLater()


def filters(view):
    d, layout = studio.panel(view, _("Фильтры и умные списки"))
    playlists = studio.stored("smart", {})
    pick = QComboBox()
    pick.addItem(_("Текущий фильтр"))
    pick.addItems(sorted(playlists))
    layout.addWidget(pick)
    boxes = fields(layout, view.query, [("key", _("Тональность"))])
    low, high = (studio.spin(0, 0, 999, "") for i in range(2))
    for box in (low, high):
        box.setSpecialValueText("—")
    studio.row(layout, QLabel("BPM"), low, QLabel("–"), high)
    copies = QCheckBox(_("Только дубликаты"))
    layout.addWidget(copies)
    name = QLineEdit(placeholderText=_("Имя для сохранения умного списка"))
    clear = QPushButton(_("Сбросить"))
    delete = QPushButton(_("Удалить список"))
    studio.row(layout, name, delete, clear)

    def load(query):
        for key, box in boxes.items():
            box.setText(query.get(key, ""))
        low.setValue(query.get("low", 0))
        high.setValue(query.get("high", 0))
        copies.setChecked(query.get("duplicates", False))
        name.clear()

    def drop():
        if pick.currentIndex() > 0:
            playlists.pop(pick.currentText(), None)
            pick.removeItem(pick.currentIndex())
            pick.setCurrentIndex(0)
    delete.clicked.connect(drop)
    clear.clicked.connect(lambda: (pick.setCurrentIndex(0), load({})))
    pick.currentIndexChanged.connect(lambda i: load(playlists[pick.currentText()] if i > 0 else view.query))
    load(view.query)
    if studio.buttons(d, layout):
        query = {k: b.text().strip() for k, b in boxes.items()}
        query.update(low=low.value(), high=high.value(), duplicates=copies.isChecked())
        view.query = {k: v for k, v in query.items() if v}
        if name.text().strip():
            playlists[name.text().strip()] = view.query
        studio.save("smart", playlists)
        view.filter_b.setChecked(bool(view.query))
        view.refresh()
    view.filter_b.setChecked(bool(view.query))
    d.deleteLater()


def archive(key, state, label="", *, automatic=False):
    if not state:
        return
    folder = songs.folder() / "versions" / key
    stamp = time.time_ns()
    kind = "auto" if automatic else "saved"
    if automatic:
        old = sorted(folder.glob("auto-*.json"), reverse=True)
        if old and stamp - int(old[0].stem[5:]) < 300*10**9:
            return
    songs._write(folder / f"{kind}-{stamp}.json",
                 {"label": label, "state": state, "created": stamp/1e9})
    if automatic:
        for path in old[19:]:
            path.unlink(missing_ok=True)


def pack(path, track, fields):
    if path.resolve() == track.path.resolve() or path.suffix.lower() != ".countin":
        raise ValueError(_("Выберите отдельный файл .countin"))
    data = dict(version=1, digest=track.key, source=track.path.name,
                state=songs.load(track.key) or {}, fields=fields)
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
    try:
        with ZipFile(temp, "w") as z:
            z.write(track.path, "audio")
            z.writestr("project.json", json.dumps(data, ensure_ascii=False))
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def unpack(path, folder, extensions):
    """Only publish a verified audio file, never extract user-supplied paths."""
    with ZipFile(path) as z, TemporaryDirectory(dir=folder) as scratch:
        if z.getinfo("project.json").file_size > 8_000_000 or z.getinfo("audio").file_size > 4*1024**3:
            raise ValueError("Project too large")
        data = json.loads(z.read("project.json"))
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("state"), dict):
            raise ValueError("Invalid project")
        name = str(data["source"])
        if Path(name).name != name or Path(name).suffix.lower() not in extensions or any(c in name for c in "/\\:"):
            raise ValueError("Invalid audio filename")
        dest = folder / name
        temp = Path(scratch) / "source"
        with z.open("audio") as src, temp.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        key = songs.key(temp)
        if data["digest"] != key:
            raise ValueError("Audio mismatch")
        if dest.exists():
            if songs.key(dest) != key:
                raise FileExistsError(str(dest))
        else:
            dest.hardlink_to(temp)
        archive(key, data["state"], path.stem)
        return dest, data.get("fields", {})


def import_project(w):
    from .gui import AUDIO_EXT
    path = QFileDialog.getOpenFileName(w, "Count-In", "", "*.countin")[0]
    if not path or not (folder := QFileDialog.getExistingDirectory(w, _("Папка для аудио"))):
        return
    try:
        dest, fields = unpack(Path(path), Path(folder), AUDIO_EXT)
        db = studio.stored("library", {})
        if isinstance(fields, dict):
            for k in ("folder", "tags", "tuning", "note", "bar_notes"):
                if isinstance(fields.get(k), dict if k == "bar_notes" else str):
                    db.setdefault(str(dest), {}).setdefault(k, fields[k])
        studio.save("library", db)
        w.open_files([dest])
        QMessageBox.information(w, "Count-In", _("Настройки добавлены в «Версии песни». Выберите версию для применения."))
    except (OSError, ValueError, KeyError, RuntimeError, TypeError, BadZipFile) as err:
        QMessageBox.warning(w, "Count-In", str(err))


def exchange(key, folder, state=None):
    """Publish immutable settings snapshots. A peer version never replaces the active song."""
    import hashlib
    def revision(value):
        return hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()
    if not re.fullmatch("[0-9a-f]{32}",key):
        raise ValueError("Invalid song")
    location = folder/key
    if location.is_symlink():
        raise ValueError("Invalid shared folder")
    if state:
        dest = location/(revision(state)+".json")
        if not dest.exists():
            songs._write(dest,state)
    local = songs.folder()/"versions"/key
    count = 0
    for src in location.glob("*.json"):
        if src.is_symlink() or src.stat().st_size>8_000_000 or not re.fullmatch("[0-9a-f]{64}",src.stem):
            continue
        try:
            data = json.loads(src.read_text("utf8"))
            if (not isinstance(data,dict) or not {"bpm","t0"} <= data.keys() or revision(data)!=src.stem
                    or data==state or data==songs.load(key)):
                continue
        except (OSError, ValueError, RecursionError):
            continue
        target = local/("peer-"+src.stem+".json")
        if not target.exists():
            songs._write(target, {"state":data, "created":src.stat().st_mtime, "label":"Group · "+src.stem[:8]})
            count += 1
    return count


def versions(w):
    t = w.current
    if not t.key or w.job or (w.take_panel and w.take_panel.busy()):
        return
    w._flush_song()
    d, layout = studio.panel(w, _("Версии песни"), 630)
    db = studio.stored("library", {})
    info = db.setdefault(str(t.path), {})
    notes = info.setdefault("bar_notes", {})
    bar = studio.spin(max(1, bisect_right([b.start for b in t.bars], w.wave.play_t or 0)), 1, max(1, len(t.bars)), "")
    note = QLineEdit()
    jump = QPushButton(_("К такту"), enabled=bool(t.bars))
    jump.clicked.connect(lambda: w._go_to(t.bars[bar.value()-1].start))
    save_note = QPushButton(_("Сохранить заметку"))
    studio.row(layout, bar, note, jump, save_note)
    annotated = QComboBox()
    layout.addWidget(annotated)
    def refresh_notes():
        annotated.clear()
        annotated.addItem(_("Заметки по тактам"))
        for k in sorted((k for k in notes if k.isdecimal() and len(k)<7 and 1<=int(k)<=len(t.bars)), key=int):
            annotated.addItem(f"{k} · {notes[k]}", int(k))
        note.setText(str(notes.get(str(bar.value()), "")))
    def store():
        k = str(bar.value())
        if note.text().strip():
            notes[k] = note.text().strip()
        else:
            notes.pop(k, None)
        library = studio.stored("library", {})
        library.setdefault(str(t.path), {})["bar_notes"] = notes
        studio.save("library", library)
        refresh_notes()
    refresh_notes()
    bar.valueChanged.connect(lambda n: note.setText(str(notes.get(str(n), ""))))
    annotated.activated.connect(lambda i: bar.setValue(annotated.itemData(i)) if i else None)
    save_note.clicked.connect(store)
    versions = QListWidget()
    layout.addWidget(versions)
    items = []
    def refresh():
        versions.clear()
        items.clear()
        for p in sorted((songs.folder()/"versions"/t.key).glob("*.json"), key=lambda x:x.stem.split("-")[-1], reverse=True):
            try:
                data = json.loads(p.read_text("utf8"))
                if not isinstance(data["state"], dict):
                    continue
                date = datetime.fromtimestamp(data["created"]).strftime("%d.%m.%Y %H:%M:%S")
                versions.addItem(f"{date}   ·   {data['label'] or _('Авто')}")
                items.append(data["state"])
            except (KeyError, OSError, TypeError, ValueError, OverflowError):
                continue

    def action(func):
        try:
            func()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(d, "Count-In", str(exc))
    def snapshot():
        text, ok = QInputDialog.getText(d, d.windowTitle(), _("Название версии"))
        if ok and text.strip():
            w._save_song()
            archive(t.key, songs.load(t.key), text.strip())
            refresh()
    def export():
        path = QFileDialog.getSaveFileName(d, "Count-In", t.path.stem+".countin", "*.countin")[0]
        if path:
            w._save_song()
            pack(Path(path), t, {k:info[k] for k in ("folder", "tags", "tuning", "note", "bar_notes") if k in info})
    def restore():
        if versions.currentRow() < 0 or w.current is not t or w.job:
            return
        state = items[versions.currentRow()]
        if not {"bpm", "t0"} <= state.keys():
            raise ValueError("Invalid song settings")
        w._flush_song()
        archive(t.key, songs.load(t.key), _("До восстановления"))
        songs.save(t.key, state)
        d.accept()
        w.open_files([t.path])
    def sync(send):
        folder = QFileDialog.getExistingDirectory(d, _("Общая папка группы"))
        if not folder:
            return
        if send:
            w._save_song()
        n = exchange(t.key, Path(folder), songs.load(t.key) if send else None)
        refresh()
        notice.setText(_("Новых версий: {n}", n=n))
    refresh()
    notice = QLabel(_("Обмен настройками через общую папку без передачи звука."), wordWrap=True)
    layout.addWidget(notice)
    studio.row(layout, QPushButton(_("Получить версии"), clicked=lambda:action(lambda:sync(False))),
               QPushButton(_("Поделиться и получить"), clicked=lambda:action(lambda:sync(True))))
    studio.row(layout, QPushButton(_("Сохранить версию"), clicked=lambda: action(snapshot)),
               QPushButton(_("Экспорт проекта…"), clicked=lambda: action(export)),
               QPushButton(_("Восстановить"), clicked=lambda: action(restore)), studio.close_button(d))
    d.exec()
    d.deleteLater()
