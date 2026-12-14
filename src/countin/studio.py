"""Local practice tools. Song positions and saved routines use source seconds."""
import json
import time
from datetime import datetime
from pathlib import Path

import numpy as np
from PySide6.QtCore import Qt, QSettings, QStandardPaths, QSize, QSignalBlocker
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QHBoxLayout,
    QInputDialog, QLabel, QLineEdit, QListWidget, QMessageBox, QPushButton,
    QSpinBox, QVBoxLayout, QAbstractItemView, QSlider, QGridLayout, QButtonGroup,
    QApplication, QFrame, QListWidgetItem, QProgressBar, QSizePolicy, QStyle, QWidget,
)

from .core import stemcache, tone, analyze
from .i18n import _


def decorate(dialog, width=600, *, reusable=False):
    from .theme import is_dark
    dark = is_dark(QApplication.instance())
    bg, inset, edge, ink, muted, accent, on = (
        ("#222a34", "#161e28", "#394654", "#edf3fa", "#acbdd0", "#54acff", "#0b2035")
        if dark else ("#ffffff", "#eef3f9", "#d5dee9", "#192637", "#526681", "#0769cf", "white"))
    dialog.setObjectName("practicePanel")
    if not reusable:
        dialog.finished.connect(dialog.deleteLater)
    dialog.setStyleSheet(f"""
        QDialog#practicePanel {{ background:{bg}; }}
        QLabel {{ color:{ink}; background:transparent; }}
        QLabel#secondary {{ color:{muted}; font-size:12px; }}
        QLabel#headline {{ color:{ink}; font-size:17px; font-weight:650; }}
        QLabel#reading {{ color:{accent}; font-size:16px; font-weight:600; }}
        QFrame#well, QListWidget {{ background:{inset}; border:1px solid {edge}; border-radius:12px; }}
        QListWidget {{ padding:5px; outline:none; }}
        QListWidget::item {{ padding:6px; border-radius:8px; color:{ink}; }}
        QListWidget::item:selected {{ background:{accent}; color:{on}; }}
        QPushButton {{ color:{ink}; background:{inset}; border:1px solid {edge};
                       border-radius:14px; padding:6px 13px; min-height:18px; font-weight:550; }}
        QPushButton:hover {{ border-color:{accent}; }}
        QPushButton#go, QPushButton:checked {{ background:{accent}; color:{on}; border-color:{accent}; }}
        QPushButton#record {{ background:#c73749; color:white; }}
        QPushButton:disabled {{ color:{muted}; border-color:transparent; background:transparent; }}
        QLineEdit, QSpinBox, QKeySequenceEdit {{ min-height:24px; border:1px solid {edge}; border-radius:7px;
                                              padding:3px 6px; background:{inset}; color:{ink}; }}
        QProgressBar {{ background:{inset}; border:0; border-radius:3px; }}
        QProgressBar::chunk {{ background:{accent}; border-radius:3px; }}
        QSlider::groove:vertical {{ width:6px; border-radius:3px; background:{edge}; }}
        QSlider::handle:vertical {{ height:15px; margin:0 -5px; border-radius:7px; background:{accent}; }}
        QSlider::add-page:vertical {{ background:{accent}; border-radius:3px; }}
    """)
    dialog.resize(width, 100)


def panel(owner, title, width=600):
    dialog = QDialog(owner, windowTitle=title)
    decorate(dialog, width)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(18, 15, 18, 15)
    layout.setSpacing(12)
    layout.addWidget(QLabel(title, objectName="headline"))
    return dialog, layout


def buttons(dialog, layout, label=None):
    box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    box.button(QDialogButtonBox.Cancel).setText(_("Отмена"))
    ok = box.button(QDialogButtonBox.Ok)
    ok.setObjectName("go")
    ok.setText(label or _("Применить"))
    box.accepted.connect(dialog.accept)
    box.rejected.connect(dialog.reject)
    layout.addWidget(box)
    return dialog.exec() == QDialog.Accepted


def spin(value, low=50, high=150, suffix="%"):
    return QSpinBox(minimum=low, maximum=high, value=value, suffix=suffix)


def row(layout, *widgets):
    line = QHBoxLayout()
    line.setSpacing(8)
    for widget in widgets:
        if widget is None:
            line.addStretch()
        else:
            line.addWidget(widget)
    layout.addLayout(line)
    return line


def clock(sec):
    n = round(sec*10)
    return f"{n//600}:{n//10%60:02d}.{n%10}"


def meter(height=7):
    return QProgressBar(textVisible=False, minimum=0, maximum=100, value=0, minimumHeight=height, maximumHeight=height)


def fader(layout, title, low=-12, high=12, scale=1):
    col = QVBoxLayout()
    col.setSpacing(9)
    out = QLabel(alignment=Qt.AlignCenter, objectName="reading")
    slider = QSlider(Qt.Vertical, minimum=low, maximum=high, tickPosition=QSlider.TicksBothSides,
                     tickInterval=max(1, (high-low)//4), minimumHeight=134, accessibleName=title)
    col.addWidget(out)
    col.addWidget(slider, 1, Qt.AlignHCenter)
    caption = QLabel(title, alignment=Qt.AlignCenter)
    col.addWidget(caption)
    layout.addLayout(col, 1)

    def read(n):
        out.setText(f"{n/scale:+g}" if n else "0")
    slider.valueChanged.connect(read)
    read(0)
    return slider, caption


def equalizer(w):
    d, layout = panel(w, _("Эквалайзер дорожек"))
    names = [k for k in w.parts if k != "click"]
    if not names:
        d.deleteLater()
        return
    eq = dict(w.player.eq)
    from .separation import PARTS
    titles = {k: name for k,name,*rest in PARTS}
    tabs = QButtonGroup(d)
    strip = QHBoxLayout()
    for i, name in enumerate(names):
        button = QPushButton(_(titles.get(name,name.title())), checkable=True)
        tabs.addButton(button, i)
        strip.addWidget(button)
    layout.addLayout(strip)
    presets = QComboBox()
    presets.addItems([_("Вручную"), _("Ровно"), _("Убрать низ"), _("Атака"),
                      _("Место для гитары"), _("Мягче")])
    enabled = QCheckBox("EQ")
    row(layout, QLabel(_("Низ · Середина · Верх   /   240 Гц · 3,2 кГц")), None, enabled)
    sliders = QHBoxLayout()
    layout.addLayout(sliders)
    values = [fader(sliders, s)[0] for s in (_("Низ"), _("Середина"), _("Верх"))]
    row(layout, QLabel(_("Пресет")), presets, None, QLabel("±12 dB", objectName="secondary"))
    presets_db = [(0,0,0),(-5,0,0),(0,1,3),(0,-3,0),(0,0,-4)]
    bypassed = set()
    loading = False

    def select(i):
        nonlocal loading
        loading = True
        name = names[i]
        for slider, gain in zip(values, eq.get(name, (0,0,0))):
            slider.setValue(gain)
        loading = False
        presets.setCurrentIndex(0)
        enabled.setChecked(name not in bypassed)

    def edit():
        if loading:
            return
        eq[names[tabs.checkedId()]] = tuple(x.value() for x in values)
        presets.setCurrentIndex(0)

    def bypass(on):
        name = names[tabs.checkedId()]
        (bypassed.discard if on else bypassed.add)(name)
        for x in (*values, presets):
            x.setEnabled(on)

    def preset(index):
        if index:
            for x, val in zip(values, presets_db[index-1]):
                x.setValue(val)
            presets.setCurrentIndex(index)

    for slider in values:
        slider.valueChanged.connect(edit)
    tabs.idClicked.connect(select)
    enabled.toggled.connect(bypass)
    presets.activated.connect(preset)
    tabs.button(0).setChecked(True)
    select(0)
    if buttons(d, layout):
        w.player.eq = {k:v for k,v in eq.items() if k in names and k not in bypassed and any(v)}
        for gains in w.player.eq.values():
            tone.kernel(w.sr, gains)
        w._song_changed()
        if w.player.eq and not w._activate_mix() and w._full_stems() is None:
            w._request_parts()


def columns(layout, labels):
    panel = QFrame(objectName="well")
    bars = QHBoxLayout(panel)
    bars.setSpacing(6)
    cells = []
    for label in labels:
        col = QVBoxLayout()
        text = QLabel(alignment=Qt.AlignCenter)
        bar = meter(78)
        bar.setOrientation(Qt.Vertical)
        bar.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        col.addWidget(text)
        col.addWidget(bar)
        col.addWidget(QLabel(label, objectName="secondary", alignment=Qt.AlignCenter))
        bars.addLayout(col, 1)
        cells.append((text, bar))
    layout.addWidget(panel)
    return cells


def trainer(w):
    track = w.current
    if w.job or w.pcm is None or not (track and track.analysis):
        w.status.setText(_("Сначала откройте песню"))
        return
    d, layout = panel(w, _("Тренажёр скорости"))
    span = w.wave.sel or w.loop or (0., track.duration)
    active = w.trainer_a.isChecked() and w.loop_on and w.loop is not None
    start = spin(w._loop_speed_pct(track, span))
    target = spin(w.train_limit)
    step = spin(w.train_step, 1, 30)
    laps = spin(w.train_laps, 1, 100, "")
    rest = spin(w.train_rest, 0, 30, " s")
    count = QCheckBox(_("Отсчёт перед каждым кругом"), checked=w.loop_count_a.isChecked())
    total = QLabel(objectName="reading")
    summary = row(layout, QLabel(f"{clock(span[0])} — {clock(span[1])}"), None, total)
    stop_training = 2  # distinct from Accepted and Rejected
    if active:
        stop = QPushButton(_("Остановить тренировку"), autoDefault=False)
        stop.clicked.connect(lambda: d.done(stop_training))
        summary.addWidget(stop)
    bars = columns(layout, [""]*6)
    fields = QGridLayout()
    layout.addLayout(fields)
    for i,(label,x) in enumerate([(_("Начало"), start), (_("Цель"), target), (_("Шаг"), step),
                                  (_("Кругов на скорости"), laps)]):
        fields.addWidget(QLabel(label, objectName="secondary"),0,i)
        fields.addWidget(x,1,i)
    row(layout, count, None, QLabel(_("Перерыв")), rest)

    def update():
        target.setMinimum(start.value())
        speeds = [*range(start.value(), target.value(), step.value()), target.value()]
        total.setText(_("Кругов: {n}", n=len(speeds)*laps.value()))
        for i,(label,bar) in enumerate(bars):
            visible = i < len(speeds)
            label.setVisible(visible)
            bar.setVisible(visible)
            if visible:
                n = speeds[-1] if i == 5 else speeds[i]
                label.setText(("… " if i == 5 and len(speeds)>6 else "") + f"{n}%")
                bar.setValue(30 + round(70*(n-start.value())/max(1,target.value()-start.value())))
    for x in (start, target, step, laps):
        x.valueChanged.connect(update)
    update()
    accepted = buttons(d, layout, _("Применить") if active else _("Начать"))
    if w.current is not track or w.job:
        return
    if d.result() == stop_training:
        w._stop()
        if w.loop_on:
            w._toggle_loop()
        w.trainer_a.setChecked(False)
    elif accepted:
        w._stop()
        w.train_limit, w.train_step, w.train_laps, w.train_rest = target.value(), step.value(), laps.value(), rest.value()
        w.loop_count_a.setChecked(count.isChecked())
        w.trainer_a.setChecked(True)
        w._activate_loop(span, start.value()/100)


def stored(name, default):
    try:
        x = json.loads(QSettings().value("studio/"+name, "null"))
        return x if isinstance(x, type(default)) else default
    except (TypeError, ValueError):
        return default


def save(name, value):
    QSettings().setValue("studio/"+name, json.dumps(value, ensure_ascii=False))


def artwork(path):
    from hashlib import sha256
    cache = QStandardPaths.writableLocation(QStandardPaths.CacheLocation)
    return Path(cache)/"library"/(sha256(str(path).encode()).hexdigest()+".jpg")


def remember_cover(path, image):
    target = artwork(path)
    try:
        target.parent.mkdir(parents=True,exist_ok=True)
        image.scaled(240,240,Qt.KeepAspectRatio,Qt.SmoothTransformation).save(str(target),"JPEG")
    except OSError:
        pass


def history(w):
    t = w.current
    if not t or not t.key or not t.analysis:
        return
    path = str(t.path)
    db = stored("library", {})
    row = db.setdefault(path, {})
    tags = t.info.tags if t.info else {}
    row.update(title=tags.get("title") or t.path.stem, artist=tags.get("artist",""), bpm=round(t.bpm,1),
               key=analyze.key_name(*t.tonal[:2]) if t.tonal else "", gp=bool(t.guitar_import or t.legacy_guitar_import),
               stems=list(set(t.stem_keys.values())), opened=int(time.time()))
    row["duration"] = t.duration
    if w.started_at is not None:
        elapsed = time.monotonic()-w.started_at
        w.started_at = None
        if elapsed >= 1:
            row["seconds"] = row.get("seconds", 0) + round(elapsed)
            clock = w.ready_preview
            at = w.player.source_position(clock) if clock else 0.
            rate = clock.clock.rate_at(at) if clock and clock.clock else w.speed/100
            row.update(position=max(0., min(t.duration,at)), played=int(time.time()))
            event = [row["played"], round(elapsed), w.loop if w.loop_on else None, w.started_rate, round(rate*100)]
            row["history"] = (row.get("history", [])+[event])[-100:]
    save("library", db)


def open_queue(w, dialog, paths, start, position=None):
    path = Path(start)
    if not path.is_file():
        QMessageBox.warning(dialog, "Count-In", _("Файл недоступен"))
        return
    if w.job:
        return
    dialog.accept()
    w.setlist = [Path(p) for p in paths]
    w.resume_library = (path, position) if position is not None else None
    w.open_files([path])


def collection(w):
    history(w)
    if w.play_start is not None:
        w.started_at = time.monotonic()
    db = stored("library", {})
    for p in QSettings().value("recent/files", []) or []:
        if isinstance(p, str):
            db.setdefault(p, {})
    return db


def song_title(p, data):
    return data.get("title") or Path(p).stem


def library(w):
    db = collection(w)
    d, layout = panel(w, _("Библиотека"), 780)
    search = QLineEdit(placeholderText=_("Песня, исполнитель, BPM, тональность"))
    layout.addWidget(search)
    status = [_("Все песни"), _("Избранное"), _("Разучиваю"), _("Выучено")]
    modes = QButtonGroup(d)
    tabs = QHBoxLayout()
    layout.addLayout(tabs)
    for i, name in enumerate(status):
        b = QPushButton(name, checkable=True)
        modes.addButton(b, i)
        tabs.addWidget(b)
    modes.button(0).setChecked(True)
    grid = QListWidget(viewMode=QListWidget.IconMode, movement=QListWidget.Static,
                       resizeMode=QListWidget.Adjust, iconSize=QSize(115,115),
                       gridSize=QSize(177,176), wordWrap=False, minimumHeight=208)
    grid.setSelectionMode(QAbstractItemView.ExtendedSelection)
    layout.addWidget(grid, 1)
    d.resize(780, 585)
    details = QLabel(wordWrap=True, textFormat=Qt.PlainText)
    layout.addWidget(details)
    resume = QPushButton(_("Продолжить"))
    load = QPushButton(_("Открыть"), objectName="go")
    star = QPushButton("★", toolTip=status[1])
    study, done = QPushButton(status[2]), QPushButton(status[3])
    create = QPushButton(_("Создать сет-лист"))
    row(layout, star, study, done, create, None, resume, load)

    def paths():
        return [x.data(Qt.UserRole) for x in sorted(grid.selectedItems(), key=grid.row)]

    def describe():
        selected = paths()
        for b in (star, study, done, create, load):
            b.setEnabled(bool(selected))
        resume.setEnabled(len(selected)==1 and "position" in db[selected[0]])
        if not selected:
            details.setText(_("Выберите песню"))
            return
        p = selected[0]
        data = db[p]
        meta = [song_title(p,data), data.get("artist"), data.get("key")]
        if data.get("bpm"):
            meta.append(f"{data['bpm']} BPM")
        if data.get("gp"):
            meta.append("Guitar Pro")
        if any((stemcache.folder()/k).is_dir() for k in data.get("stems", [])):
            meta.append(_("Дорожки"))
        if "position" in data:
            meta.append(clock(data["position"]))
        details.setText("  ·  ".join(filter(None, meta)))

    def refresh():
        group = modes.checkedId()
        needle = search.text().casefold().strip()
        selected = set(paths())
        with QSignalBlocker(grid):
            grid.clear()
            for p in sorted(db, key=lambda p: db[p].get("opened", 0), reverse=True):
                data = db[p]
                if group == 1 and not data.get("star") or group in (2,3) and group != data.get("status"):
                    continue
                title = song_title(p, data)
                artist = data.get("artist", "")
                if needle not in f"{title} {artist} {data.get('bpm','')} {data.get('key','')}".casefold():
                    continue
                cover = artwork(p)
                icon = QIcon(str(cover)) if cover.is_file() else d.style().standardIcon(QStyle.SP_MediaPlay)
                item = QListWidgetItem(icon, ("★ " if data.get("star") else "")+title+"\n"+artist, grid)
                item.setToolTip(f"{title} · {artist}\n{p}")
                item.setData(Qt.UserRole, p)
                item.setSelected(p in selected)
            if grid.count() and not grid.selectedItems():
                grid.setCurrentRow(0)
        describe()

    def mark(idx):
        db.update(stored("library", {}))
        for p in paths():
            data = db[p]
            if idx == 1:
                data["star"] = not data.get("star")
            else:
                data["status"] = idx
        save("library", db)
        refresh()

    def make_set():
        selected = paths()
        sets = stored("sets", {})
        name, ok = QInputDialog.getText(d, _("Сет-лист"), _("Название"))
        if ok and selected and name.strip():
            if name.strip() in sets:
                QMessageBox.warning(d, "Count-In", _("Такое имя уже есть"))
                return
            sets[name.strip()] = selected
            save("sets", sets)
            setlists(w, name.strip(), d)

    def choose(again=False):
        selected = paths()
        if selected:
            first = selected[0]
            open_queue(w, d, selected, first, db[first].get("position") if again else None)

    star.clicked.connect(lambda: mark(1))
    study.clicked.connect(lambda: mark(2))
    done.clicked.connect(lambda: mark(3))
    create.clicked.connect(make_set)
    load.clicked.connect(lambda: choose())
    resume.clicked.connect(lambda: choose(True))
    search.textChanged.connect(refresh)
    modes.idClicked.connect(refresh)
    grid.itemSelectionChanged.connect(describe)
    grid.itemDoubleClicked.connect(lambda *_: choose())
    refresh()
    d.exec()


def setlists(w, name=None, owner=None):
    db = collection(w)
    sets = stored("sets", {})
    d, layout = panel(owner or w, _("Сет-листы"), 650)
    names = QComboBox()
    names.addItems(list(sets))
    if name:
        names.setCurrentText(name)
    total = QLabel(objectName="secondary")
    row(layout, names, None, total)
    listing = QListWidget(iconSize=QSize(42,42), minimumHeight=230)
    listing.setDragDropMode(QAbstractItemView.InternalMove)
    layout.addWidget(listing)
    add = QPushButton(_("Добавить"))
    remove = QPushButton(_("Удалить"))
    start = QPushButton(_("Начать сет"), objectName="go")
    row(layout, add, remove, None, start)

    def order():
        return [listing.item(i).data(Qt.UserRole) for i in range(listing.count())]

    def persist():
        if names.currentIndex() >= 0:
            sets[names.currentText()] = order()
            save("sets", sets)

    def refresh():
        listing.clear()
        paths = sets.get(names.currentText(), [])
        for p in paths:
            data = db.get(p, {})
            title = song_title(p, data)
            duration = clock(data["duration"]) if data.get("duration") else ""
            item = QListWidgetItem(QIcon(str(artwork(p))), f"{title}   {duration}\n{data.get('artist','')}", listing)
            item.setData(Qt.UserRole, p)
            item.setToolTip(p)
        duration = sum(db.get(p, {}).get("duration",0) for p in paths)
        total.setText(_("Песен: {n}", n=len(paths)) + (" · "+clock(duration) if paths and all(db.get(p,{}).get("duration") for p in paths) else ""))
        listing.setCurrentRow(0)
        remove.setEnabled(bool(paths))
        start.setEnabled(bool(paths))
        add.setEnabled(bool(db.keys() - set(paths)))
        if not sets:
            total.setText(_("Создайте сет-лист в библиотеке"))
            add.setEnabled(False)

    def append():
        present = set(order())
        paths = [p for p in db if p not in present]
        labels = [f"{i+1}. "+song_title(p,db[p]) for i,p in enumerate(paths)]
        if labels:
            label, ok = QInputDialog.getItem(d, _("Добавить"), _("Песня"), labels, 0, False)
            if ok:
                sets[names.currentText()].append(paths[labels.index(label)])
                save("sets", sets)
                refresh()
                listing.setCurrentRow(listing.count()-1)

    def drop():
        if listing.currentRow()>=0:
            listing.takeItem(listing.currentRow())
            persist()
            refresh()

    def launch():
        if listing.currentItem():
            open_queue(w, d, order(), listing.currentItem().data(Qt.UserRole))
            if owner and d.result():
                owner.accept()

    add.clicked.connect(append)
    remove.clicked.connect(drop)
    start.clicked.connect(launch)
    listing.itemDoubleClicked.connect(lambda *_: launch())
    listing.model().rowsMoved.connect(persist)
    names.currentIndexChanged.connect(refresh)
    refresh()
    d.exec()


def journal(w):
    from datetime import timedelta
    db = collection(w)
    d, layout = panel(w, _("История занятий"), 650)
    now = datetime.now().date()
    events = sorted(((event[0],p,event) for p,data in db.items() for event in data.get("history",[])),
                    key=lambda x:x[0], reverse=True)
    previous, following = QPushButton("‹"), QPushButton("›")
    heading = QLabel()
    total = QLabel(objectName="reading")
    row(layout, previous, heading, following, None, total)
    bars = columns(layout, [_("Пн"),_("Вт"),_("Ср"),_("Чт"),_("Пт"),_("Сб"),_("Вс")])
    listing = QListWidget(minimumHeight=150)
    layout.addWidget(listing)
    resume = QPushButton(_("Продолжить"), objectName="go")
    row(layout, None, resume)
    monday = now-timedelta(days=now.weekday())

    def show_week(offset=0):
        nonlocal monday
        monday += timedelta(days=7*offset)
        following.setEnabled((now-monday).days >= 7)
        previous.setEnabled(any(datetime.fromtimestamp(e[0]).date()<monday for e in events))
        heading.setText(f"{monday:%d.%m} — {monday+timedelta(days=6):%d.%m.%Y}")
        seconds = [0]*7
        listing.clear()
        for when, path, event in events:
            stamp = datetime.fromtimestamp(when)
            day = (stamp.date()-monday).days
            if 0 <= day < 7:
                _when, length, span, start, stop = event
                seconds[day] += length
                part = f"{clock(span[0])}–{clock(span[1])} · " if span else ""
                item = QListWidgetItem(f"{stamp:%d.%m  %H:%M}     {song_title(path,db[path])}     ·     {length//60}:{length%60:02d}\n{part}{start}% → {stop}%",listing)
                item.setData(Qt.UserRole, path)
        total.setText(f"{sum(seconds)//60}:{sum(seconds)%60:02d}  "+_("мин"))
        for (label, bar), n in zip(bars, seconds):
            label.setText(f"{n//60}:{n%60:02d}")
            bar.setValue(round(n*100/max(1,max(seconds))))
        listing.setCurrentRow(0)
        resume.setEnabled(bool(listing.count()))

    def play():
        if listing.currentItem():
            path = listing.currentItem().data(Qt.UserRole)
            open_queue(w, d, [path], path, db[path].get("position"))
    previous.clicked.connect(lambda: show_week(-1))
    following.clicked.connect(lambda: show_week(1))
    resume.clicked.connect(play)
    listing.itemDoubleClicked.connect(lambda *_: play())
    show_week()
    d.exec()


def routine(w):
    d, layout = panel(w, _("Сценарий репетиции"))
    t = w.current
    key = "routine/"+t.key
    items = stored(key, [])
    spans = QComboBox()
    if w.wave.sel:
        spans.addItem(_("Выделение"), w.wave.sel)
    for loop in t.saved_loops:
        spans.addItem(loop.name, (loop.start, loop.end))
    for i, (a, name) in enumerate(t.markers):
        spans.addItem(name, (a,t.markers[i+1][0] if i+1<len(t.markers) else t.duration))
    spans.addItem(_("Вся песня"), (0., t.duration))
    layout.addWidget(spans)
    row = QHBoxLayout()
    layout.addLayout(row)
    start, end, repeats = spin(85), spin(100), spin(4,1,99,"")
    for label, control in [(_("Начало"), start),(_("Цель"), end),(_("Повторы"), repeats)]:
        row.addWidget(QLabel(label))
        row.addWidget(control)
    listing = QListWidget(minimumHeight=190)
    listing.setDragDropMode(QAbstractItemView.InternalMove)
    layout.addWidget(listing)
    total = QLabel(objectName="secondary")
    layout.addWidget(total)

    def reordered():
        items[:] = [listing.item(i).data(Qt.UserRole) for i in range(listing.count())]

    listing.model().rowsMoved.connect(reordered)

    def refresh():
        listing.clear()
        for item in items:
            label,a,b,x,y,n = item
            line = QListWidgetItem(f"⠿    {label}    ·    {clock(a)} – {clock(b)}     {x} → {y}%      ×{n}", listing)
            line.setData(Qt.UserRole,item)
        total.setText(_("Кругов: {n}", n=sum(item[-1] for item in items)))

    def add():
        a,b = spans.currentData()
        if b-a >= .02:
            items.append([spans.currentText(),a,b,start.value(),end.value(),repeats.value()])
            refresh()

    def remove():
        if listing.currentRow() >= 0:
            items.pop(listing.currentRow())
            refresh()

    refresh()
    buttons_row = QHBoxLayout()
    layout.addLayout(buttons_row)
    buttons_row.addWidget(QPushButton(_("Добавить"), clicked=add))
    buttons_row.addWidget(QPushButton(_("Удалить"), clicked=remove))
    buttons_row.addWidget(QPushButton(_("Сохранить"), clicked=lambda: d.done(2)))
    buttons_row.addWidget(QPushButton(_("Запустить"), clicked=d.accept))
    result = d.exec()
    if result:
        save(key,items)
    if result == 1 and items and w.current is t:
        w._stop()
        w.routine_saved = (*w._stored_loop(), w.trainer_a.isChecked())
        w.trainer_a.setChecked(False)
        w.routine = [(a,b,int(v)) for _,a,b,x,y,n in items for v in np.rint(np.linspace(x,y,n))]
        w._routine_step()


def sound_metrics(w, owner):
    from .diagnostics import metrics
    from PySide6.QtCore import QTimer
    d, layout = panel(owner, _("Диагностика звука"), 510)
    state = QLabel(objectName="reading")
    row(layout, state, None, QLabel(f"{w.sr} Hz" if w.pcm is not None else "—"))
    fields = []
    for key in (_("Процессор"), _("Пик памяти"), _("Кадр интерфейса · p95"), _("Пропуски звука")):
        value = QLabel()
        row(layout, QLabel(key), None, value)
        fields.append(value)
    layout.addWidget(QLabel(_("CPU · 100% на одно ядро"), objectName="secondary"))
    copy = QPushButton(_("Копировать отчёт"), objectName="go")
    row(layout, None, copy)

    def dry():
        return w.player.dry if w.play_start is not None else 0

    def refresh():
        elapsed,cpu,peak,drops,p95 = metrics.readings(dry())
        state.setText(_("Есть пропуски звука") if drops else
                      _("Звук без пропусков") if metrics.frames else _("Ожидание воспроизведения"))
        for label, text in zip(fields,(f"{cpu:.0f}%",f"{peak} MiB", f"{p95:.1f} ms", str(drops))):
            label.setText(text)

    copy.clicked.connect(lambda: QApplication.clipboard().setText(metrics.report(dry())))
    timer = QTimer(d, interval=1000, timeout=refresh)
    refresh()
    timer.start()
    d.exec()


def menu(w, file, play):
    file.addAction(_("Библиотека"), lambda: library(w))
    file.addAction(_("Сет-листы"), lambda: setlists(w))
    from .controls import Controls, mini
    w.controls = Controls(w)
    tools = w.menuBar().addMenu(_("Репетиция"))
    tools.addAction(_("Мини-плеер"), lambda: mini(w))
    tools.addAction(_("История занятий"), lambda: journal(w))
    tools.addAction(_("Гитара в миксе"), lambda: invoke(lambda window: window._pedal_eq()))
    tools.addAction(_("Клавиши и MIDI-педаль"), w.controls.edit)
    tools.addSeparator()

    def invoke(action):
        if w.pcm is None or w.job or not (w.current and w.current.analysis):
            w.status.setText(_("Сначала откройте песню"))
        else:
            action(w)

    def record(window):
        from .takes import record_dialog
        record_dialog(window)

    for title, action in [(_("Настроить тренажёр…"), trainer),
                          (_("Сценарий репетиции…"), routine),
                          (_("Эквалайзер дорожек…"), equalizer),
                          (_("Варианты микса…"), mixes),
                          (_("Запись дублей…"), record)]:
        # macOS otherwise merges "Configure trainer" into the app's Settings action.
        item = QAction(title, tools)
        item.setMenuRole(QAction.NoRole)
        item.triggered.connect(lambda checked=False, fn=action: invoke(fn))
        tools.addAction(item)


def snapshot(w):
    return dict(levels={k:v.value() for k,v in w.parts.items()},
                before_mute=[m.level for m in w.mutes],
                pans={k:v.value() for k,v in w.pans.items()},
                solos=[k for k,v in w.solo_b.items() if v.isChecked()],
                eq=w.player.eq.copy(), lead=w.suppress_lead.isChecked())


def apply_mix(w, data):
    w.ab.setChecked(False)
    w.player.eq = {k:tuple(v) for k,v in data.get("eq",{}).items() if k in w.parts}
    for values in w.player.eq.values():
        tone.kernel(w.sr,values)
    for k, slider in w.parts.items():
        slider.setValue(data["levels"].get(k,0))
        w.pans[k].setValue(data["pans"].get(k,0))
        w.solo_b[k].setChecked(k in data["solos"])
    for m, level in zip(w.mutes,data.get("before_mute",[])):
        m.level = level
    w.suppress_lead.setChecked(data.get("lead",False))
    w._sync_channels()
    w._song_changed()
    if w._needs_parts(w.settings()) and w._full_stems() is None:
        w._request_parts()


def mixes(w):
    key = "mix/"+w.current.key
    bank = stored(key,{})
    d, layout = panel(w,_("Варианты микса"))
    names = QListWidget(viewMode=QListWidget.IconMode, movement=QListWidget.Static,
                        resizeMode=QListWidget.Adjust, gridSize=QSize(256,162), minimumHeight=182)
    d.resize(584, 505)
    layout.addWidget(names, 1)
    label = QLineEdit(placeholderText=_("Название нового микса"))
    add_b = QPushButton(_("Сохранить"))
    remove_b = QPushButton(_("Удалить"))
    apply_b = QPushButton(_("Применить"), objectName="go")
    row(layout, label, add_b)
    row(layout, remove_b, None, apply_b)

    def tile(name):
        data = bank[name]
        item = QListWidgetItem(names)
        item.setData(Qt.UserRole, name)
        item.setSizeHint(QSize(246,154))
        body = QWidget()
        body.setAttribute(Qt.WA_TransparentForMouseEvents)
        grid = QGridLayout(body)
        grid.setSpacing(4)
        title = QLabel(textFormat=Qt.PlainText)
        title.setText(title.fontMetrics().elidedText(name, Qt.ElideRight, 204))
        grid.addWidget(title,0,0,1,3)
        from .separation import PARTS
        labels = {k: name for k,name,*rest in PARTS}
        for i,(channel,slider) in enumerate(w.parts.items(), 1):
            value = data["levels"].get(channel, 0)
            bar = meter(5)
            bar.setRange(slider.minimum(),slider.maximum())
            bar.setValue(value)
            grid.addWidget(QLabel(_(labels.get(channel,"Клик")), objectName="secondary"), i, 0)
            grid.addWidget(bar, i, 1)
            grid.addWidget(QLabel("M" if value==slider.minimum() else f"{value:+} dB",
                                  objectName="secondary"), i, 2)
        grid.setColumnStretch(1,1)
        names.setItemWidget(item,body)
        item.setToolTip(name)

    def add():
        name = label.text().strip()
        if name and name not in bank:
            bank[name] = snapshot(w)
            save(key,bank)
            tile(name)
            names.setCurrentRow(names.count()-1)
            label.clear()

    def remove():
        i = names.currentRow()
        if i >= 0:
            del bank[names.takeItem(i).data(Qt.UserRole)]
            save(key,bank)

    def recall():
        if names.currentItem():
            apply_mix(w, bank[names.currentItem().data(Qt.UserRole)])
            d.accept()

    def enable():
        apply_b.setEnabled(names.currentRow() >= 0)
        remove_b.setEnabled(names.currentRow() >= 0)
        add_b.setEnabled(bool(label.text().strip()) and label.text().strip() not in bank)

    for name in bank:
        tile(name)
    names.setStyleSheet("QListWidget::item {border:1px solid palette(mid); border-radius:10px; padding:0;}"
                        "QListWidget::item:selected {background:rgba(60,150,240,0.17);border:2px solid palette(highlight)}")
    names.setCurrentRow(0)
    enable()
    add_b.clicked.connect(add)
    remove_b.clicked.connect(remove)
    apply_b.clicked.connect(recall)
    label.textChanged.connect(enable)
    names.currentRowChanged.connect(enable)
    names.itemDoubleClicked.connect(lambda *_: recall())
    d.exec()


def changes(w):
    if not w.current or not w.current.analysis or w.job or w.routine:
        return
    w._snap_undo()
    d, layout = panel(w, _("История правок"))
    items = QListWidget()
    layout.addWidget(items)
    past = list(w.undo_stack)
    steps = past+[w.undo_base]+list(reversed(w.redo_stack))
    items.addItem(_("Начало истории"))
    groups = [(_("Темп"),(0,1,2,6)),(_("Паузы"),(3,4)),(_("Метки"),(5,)),
              (_("Монтаж"),(7,8)),(_("Петля"),(9,11,12,13)),("Guitar Pro",(10,14))]
    for i, (a,b) in enumerate(zip(steps,steps[1:]),1):
        what = " · ".join(name for name,keys in groups if any(a[j]!=b[j] for j in keys))
        details = []
        if a[0] != b[0]:
            details.append(f"{a[0]:.2f} → {b[0]:.2f} BPM")
        if a[2] != b[2]:
            details.append(f"{clock(a[2])} → {clock(b[2])}")
        for j in (3,5,6,7,9):
            if a[j]!=b[j]:
                details.append(f"{len(a[j])} → {len(b[j])}")
        items.addItem(f"{i:02d}    {what}     {'  ·  '.join(details)}")
    items.setMinimumHeight(230)
    items.setCurrentRow(len(past))
    items.currentItem().setText("●  "+items.currentItem().text()+"    ·    "+_("Сейчас"))
    back = QPushButton(_("Отменить"))
    ahead = QPushButton(_("Вернуть"))
    row(layout, back, ahead, None)
    back.clicked.connect(lambda: items.setCurrentRow(max(0,items.currentRow()-1)))
    ahead.clicked.connect(lambda: items.setCurrentRow(min(len(steps)-1,items.currentRow()+1)))
    if buttons(d,layout, _("Восстановить")) and items.currentRow() >= 0:
        offset = items.currentRow()-len(past)
        for i in range(abs(offset)):
            w._undo(redo=offset>0)
