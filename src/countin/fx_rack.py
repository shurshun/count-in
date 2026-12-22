"""Print external effects to an in-memory performance layer, outside the audio engine."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

import numpy as np

from .core import songs
from .core.assets import data_dir
from .i18n import _


def call(action, chain=None, audio=None, sr=0, check=lambda: None):
    root = data_dir().parent/"PluginHost-1"
    py = root/("Scripts/python.exe" if os.name == "nt" else "bin/python")
    base = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[2]/"packaging"
    if not py.is_file():
        raise OSError(_("Не установлен отдельный обработчик плагинов."))
    with TemporaryDirectory() as directory:
        folder = Path(directory)
        if audio is not None:
            np.save(folder/"audio.npy", audio, allow_pickle=False)
        (folder/"request.json").write_text(json.dumps(dict(action=action, chain=chain, sr=sr)), "utf8")
        env = {k:v for k,v in os.environ.items() if not k.startswith(("PYTHON", "DYLD_", "_PYI_", "QT_"))}
        p = subprocess.Popen([str(py), "-I", str(base/"fx_worker.py")], env=env, cwd=directory,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        deadline = time.monotonic() + (30 if action == "scan" else 600)
        try:
            while p.poll() is None:
                check()
                if time.monotonic() > deadline:
                    raise RuntimeError(_("Плагин не отвечает"))
                time.sleep(.05)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        if p.returncode or not (folder/"response.json").is_file():
            raise RuntimeError(_("Обработчик остановлен. Исходный звук сохранён."))
        result = json.loads((folder/"response.json").read_text("utf8"))
        if "error" in result:
            raise ValueError(result["error"])
        return result["result"], np.load(folder/"result.npy", allow_pickle=False) if audio is not None else None


def render(job, t, pcm, sr, stems, banks, selected):
    base, parts = pcm, {}
    for key, effects in banks[selected].items():
        if key == "Master" or not any(not fx.get("off") for fx in effects):
            continue
        if key not in stems:
            raise ValueError(_("Сначала подготовьте дорожки в микшере."))
        job.report("FX · "+key)
        chain, signal = call("audio", effects, stems[key], sr, job.check_cancel)
        banks[selected][key] = chain
        base = base + (signal - stems[key])
        parts[key] = signal
    master = banks[selected].get("Master", [])
    if any(not fx.get("off") for fx in master):
        job.report("FX · Master")
        banks[selected]["Master"], base = call("audio", master, base, sr, job.check_cancel)
    return t, (base, parts) if base is not pcm else None, banks, selected


def edit(w):
    from PySide6.QtWidgets import (QComboBox, QPushButton, QListWidget, QInputDialog, QLabel,
                                   QMessageBox, QListWidgetItem)
    from PySide6.QtCore import Qt, QTimer
    from .studio import panel, row, buttons
    t = w.current
    if not t or not t.key or w.job or (w.take_panel and w.take_panel.busy()):
        return
    path = songs.folder().parent/"plugin-racks"/(t.key+".json")
    try:
        data = json.loads(path.read_text("utf8"))
        banks, selected = data["banks"], data["selected"]
    except (OSError, KeyError, TypeError, ValueError):
        banks, selected = {"A": {}, "B": {}}, "A"
    stems = w._full_stems() or {}
    d, layout = panel(w, "FX · VST3 / AU", 640)
    bank, lane = QComboBox(), QComboBox()
    bank.addItems(["A","B"])
    bank.setCurrentText(selected)
    lane.addItems(["Master", *sorted(stems)])
    copy = QPushButton(_("Копировать в соседний банк"))
    row(layout, bank, lane, copy)
    listing = QListWidget()
    layout.addWidget(listing)
    layout.addWidget(QLabel(_("Эффекты применяются перед фейдерами. После изменения пересобери звук. Снятая галочка отключает эффект."), wordWrap=True))

    def chain():
        return banks[bank.currentText()].setdefault(lane.currentText(), [])

    def refresh(pos=0):
        listing.blockSignals(True)
        listing.clear()
        for fx in chain():
            item = QListWidgetItem(f"{Path(fx['path']).name}    ·    {fx.get('latency', 0)} samples")
            item.setCheckState(Qt.Unchecked if fx.get("off") else Qt.Checked)
            listing.addItem(item)
        listing.setCurrentRow(pos)
        listing.blockSignals(False)

    def act(mode):
        current, i = chain(), listing.currentRow()
        try:
            if mode == "add":
                plugins, _unused = call("scan")
                if not plugins:
                    raise ValueError(_("Нет доступных плагинов"))
                names = [Path(p).name for p in plugins]
                name, ok = QInputDialog.getItem(d, "VST3 / AU", _("Эффект"), names, 0, False)
                if ok:
                    current.append({"path":plugins[names.index(name)]})
                    i = len(current)-1
            elif mode == "copy":
                banks["B" if bank.currentText()=="A" else "A"] = deepcopy(banks[bank.currentText()])
            elif i >= 0:
                if mode == "edit":
                    current[i] = call("editor",[current[i]])[0][0]
                elif mode == "remove":
                    current.pop(i)
                elif 0 <= i+mode < len(current):
                    current.insert(i+mode,current.pop(i))
                    i += mode
            refresh(i)
        except (ValueError, RuntimeError, OSError) as exc:
            QMessageBox.warning(d, "FX", str(exc))

    bank.currentIndexChanged.connect(lambda: refresh())
    lane.currentIndexChanged.connect(lambda: refresh())
    listing.itemChanged.connect(lambda item: chain()[listing.row(item)].update(off=item.checkState()!=Qt.Checked))
    copy.clicked.connect(lambda: act("copy"))
    row(layout, *[QPushButton(label, clicked=lambda checked=False, m=mode: act(m)) for label, mode in
                  [("+ VST3 / AU","add"),(_("Настроить эффект"),"edit"),("↑",-1),("↓",1),("−","remove")]])
    bypass = QPushButton(_("Отключить все эффекты"))
    layout.addWidget(bypass)
    bypass.clicked.connect(lambda: d.done(2))
    refresh()

    def apply(layer, key=""):
        w._stop()
        w._cancel_preview()
        w.preview_audio = {}
        w.ready_preview = w.pending_buffer = None
        t.fx = layer
        w.status.setText("FX · "+(key if layer else "Bypass"))

    def ready(result):
        w._finish()
        if w.current is not t:
            return
        _track, layer, saved, key = result
        try:
            songs._write(path, dict(banks=saved, selected=key))
        except OSError as exc:
            QMessageBox.warning(w, "FX", str(exc))
        apply(layer, key)

    if buttons(d, layout, _("Применить эффекты")):
        w._stop()
        w._run(render, t, w.pcm, w.sr, stems, banks, bank.currentText(),
               on_done=lambda result: QTimer.singleShot(0, w, lambda: ready(result)))
    elif d.result() == 2:
        apply(None)
    d.deleteLater()
