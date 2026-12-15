"""Step-by-step recording search. Only the final action starts an audio transfer."""
from PySide6.QtCore import Qt, QRect, QSize, QThreadPool, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QApplication, QDialog, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QProgressBar, QPushButton,
                               QStyle, QStyledItemDelegate, QVBoxLayout, QWidget)

from . import i18n, music, theme

COLUMN = 96
END_GAP = 42
MAX_PROBES = 5


def duration(row):
    seconds = (row.get("duration_ms") or 0) // 1000
    return f"{seconds // 60}:{seconds % 60:02d}"


def recording(row):
    return " · ".join(filter(None, (row.get("album"), row.get("year"), duration(row))))


def quality_text(info, ru):
    fmt = info.get("format") or next(iter(info.get("formats", [])), "—")
    seeds = info.get("seeders")
    label = "Сиды" if ru else "Seeds"
    return f"{fmt}    {label}  {seeds if seeds is not None else '—'}"


class Result(QListWidgetItem):
    def __init__(self, row):
        super().__init__()
        self.row = row
        self.info = row if "has_sources" in row else None
        self.partial = None
        self.stage = ""
        self.error = ""
        self.setText(row.get("title") or row.get("name"))
        self.setToolTip(self.text() + (" · " + recording(row) if "title" in row else ""))

    def __lt__(self, other):
        def rank(item):
            count = (item.info or item.partial or {}).get("seeders")
            if count is None:
                return float("inf")
            return count if self.listWidget().ascending else -count
        return rank(self) < rank(other)


class ResultCard(QStyledItemDelegate):
    """Paint just the visible rows, keeping long catalog titles out of the metadata column."""
    def sizeHint(self, option, index):
        return QSize(1, max(66, 2 * option.fontMetrics.height() + 26))

    def paint(self, painter, option, index):
        dialog = self.parent()
        item = dialog.results.item(index.row())
        row = item.row
        selected = bool(option.state & QStyle.State_Selected)
        dark = dialog.dark
        painter.save()
        painter.setRenderHint(painter.RenderHint.Antialiasing)
        rect = option.rect.adjusted(1, 3, -2, -3)
        def color(night, day):
            return QColor(night if dark else day)
        ink = color("#f1f5fb", "#18273a")
        muted = color("#b0bdd0", "#52677f")
        accent = color("#84bcff", "#065cca")
        painter.setPen(accent if selected else Qt.NoPen)
        painter.setBrush(color("#1c3454", "#e1efff") if selected else color("#2b323c", "#ffffff"))
        painter.drawRoundedRect(rect, 11, 11)
        center = rect.center().y()
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(("#30517d", "#5f4574", "#30635f", "#7b5039")[row["id"] % 4]))
        badge = QRect(14, center - 20, 40, 40)
        painter.drawRoundedRect(badge, 9, 9)
        font = option.font
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("white"))
        painter.drawText(badge, Qt.AlignCenter, (row.get("artist") or item.text())[:2].upper())
        right = rect.right() - END_GAP
        if "title" in row:
            right -= 2 * COLUMN
            box = QRect(right, rect.top(), COLUMN, rect.height())
            info = item.info or item.partial or {}
            if info.get("has_sources"):
                fmt = info.get("format") or next(iter(info.get("formats", [])), "—")
                count = info.get("seeders")
                painter.setPen(ink)
                painter.drawText(box, Qt.AlignCenter, fmt)
                painter.setPen(color("#6be2bc", "#087859") if count is not None else muted)
                painter.drawText(box.translated(COLUMN, 0), Qt.AlignCenter, str(count) if count is not None else "—")
            else:
                painter.setPen(muted)
                label = dialog.tr_text("Error", "Ошибка") if item.error else (
                    dialog.tr_text("None", "Нет") if item.info else "…")
                painter.drawText(box, Qt.AlignCenter, label)
                painter.drawText(box.translated(COLUMN, 0), Qt.AlignCenter, "—")
        subtitle = recording(row) if "title" in row else row.get("genre", "")
        line = painter.fontMetrics().height() + 2
        for title, y, bold in ((item.text(), center - line if subtitle else center - line // 2, True),
                               (subtitle, center, False)):
            font.setBold(bold)
            painter.setFont(font)
            painter.setPen(ink if bold else muted)
            box = QRect(66, y, max(1, right - 66), line)
            painter.drawText(box, Qt.AlignVCenter, painter.fontMetrics().elidedText(title, Qt.ElideRight, box.width()))
        painter.setPen(accent if selected else muted)
        painter.setBrush(QColor("#0866df") if selected else Qt.NoBrush)
        circle = QRect(rect.right() - 29, center - 9, 18, 18)
        painter.drawEllipse(circle)
        if selected:
            painter.setPen(QColor("white"))
            painter.drawText(circle, Qt.AlignCenter, "✓")
        painter.restore()


class MusicDialog(QDialog):
    def __init__(self, parent, token, job_class):
        super().__init__(parent)
        self.token, self.job_class = token, job_class
        self.job = self.path = None
        self.probes = {}
        self.artist = self.track = self.retry_action = None
        self.resume = {}
        self.prefer_quality = False
        self.step = 0
        self.queries = ["", ""]
        self.rows = [[], []]
        self.choices = [None, None]
        self.ru = i18n.language() == "ru"
        self.dark = theme.is_dark(QApplication.instance())
        tr = self.tr_text
        self.setWindowTitle(tr("Music search", "Поиск музыки"))
        self.setMinimumSize(580, 445)
        self.resize(712, 535)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(11)
        steps = QHBoxLayout()
        self.labels = []
        for _ in range(4):
            label = QLabel(alignment=Qt.AlignCenter)
            label.setMinimumHeight(35)
            self.labels.append(label)
            steps.addWidget(label, 1)
        layout.addLayout(steps)

        def button(text, callback, primary=False):
            btn = QPushButton(text, autoDefault=False)
            btn.setMinimumHeight(36)
            if primary:
                btn.setObjectName("primary")
            btn.clicked.connect(callback)
            return btn

        self.close_button = button("", self.reject)
        self.close_button.setObjectName("closeSearch")
        self.close_button.setFixedSize(36, 36)
        self.close_button.setIconSize(QSize(20, 20))
        self.close_button.setAccessibleName(tr("Close music search", "Закрыть поиск музыки"))
        self.close_button.setToolTip(tr("Close music search (Esc)", "Закрыть поиск музыки (Esc)"))
        steps.addWidget(self.close_button)

        header = QHBoxLayout()
        self.heading = QLabel(objectName="heading")
        header.addWidget(self.heading, 1)
        self.change = button(tr("Change artist", "Сменить исполнителя"), self.back)
        header.addWidget(self.change)
        layout.addLayout(header)
        self.context = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        layout.addWidget(self.context)
        search = QHBoxLayout()
        self.query = QLineEdit(clearButtonEnabled=True, maxLength=100)
        self.query.setMinimumHeight(38)
        self.query.returnPressed.connect(self.search)
        self.query.textChanged.connect(self.edited)
        self.find = button(tr("Search", "Найти"), self.search)
        search.addWidget(self.query, 1)
        search.addWidget(self.find)
        layout.addLayout(search)
        self.columns = QWidget()
        columns = QHBoxLayout(self.columns)
        columns.setContentsMargins(12, 0, END_GAP + 3, 0)
        columns.addWidget(QLabel(tr("Recording", "Запись")), 1)
        columns.setSpacing(0)
        fmt = QLabel(tr("Format", "Формат"), alignment=Qt.AlignCenter)
        fmt.setFixedWidth(COLUMN)
        columns.addWidget(fmt)
        self.sort_button = button("", self.toggle_sort)
        self.sort_button.setFixedSize(COLUMN, 32)
        self.sort_button.setObjectName("sort")
        self.sort_button.setToolTip(tr("Sort by seed count", "Сортировать по числу сидов"))
        columns.addWidget(self.sort_button)
        layout.addWidget(self.columns)
        self.results = QListWidget()
        self.results.ascending = False
        self.set_sort_label()
        self.results.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.results.setItemDelegate(ResultCard(self))
        self.results.setUniformItemSizes(True)
        self.results.currentItemChanged.connect(self.selected)
        self.results.itemDoubleClicked.connect(self.advance)
        self.results.verticalScrollBar().valueChanged.connect(self.schedule)
        layout.addWidget(self.results, 1)
        self.summary = QLabel(wordWrap=True, textFormat=Qt.PlainText, objectName="summary",
                              alignment=Qt.AlignCenter)
        layout.addWidget(self.summary, 1)
        self.progress = QProgressBar(textVisible=False)
        self.progress.setFixedHeight(5)
        policy = self.progress.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.progress.setSizePolicy(policy)
        self.progress.hide()
        layout.addWidget(self.progress)
        self.status = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        layout.addWidget(self.status)
        footer = QHBoxLayout()
        self.previous = button(tr("←  Back", "←  Назад"), self.back)
        self.cancel = button("", self.reject)
        self.retry = button(tr("Retry", "Повторить"), self.retry_step)
        self.best = button(tr("Download best quality", "Скачать в лучшем качестве"), self.download_best)
        self.best.setToolTip(tr("Try FLAC or WAV first, then M4A, MP3 and OGG. Open the first successful file.",
                                "Сначала FLAC или WAV, затем M4A, MP3 и OGG. Первая успешная загрузка откроется в редакторе."))
        self.next = button("", self.advance, True)
        footer.addWidget(self.previous)
        footer.addWidget(self.cancel)
        footer.addStretch()
        footer.addWidget(self.retry)
        footer.addWidget(self.best)
        footer.addWidget(self.next)
        layout.addLayout(footer)
        self.timer = QTimer(self, singleShot=True, interval=120)
        self.timer.timeout.connect(self.probe_next)
        self.apply_style()
        self.show_step(0)

    def tr_text(self, en, ru):
        return ru if self.ru else en

    def apply_style(self):
        from .gui import glyph

        bg, card, ink, border, muted = (
            ("#20252e", "#2b333e", "#f1f5fb", "#414c5e", "#aebacc") if self.dark else
            ("#f4f6fa", "#ffffff", "#18273a", "#c9d4e2", "#53677d"))
        self.close_button.setIcon(glyph("close", QColor(ink), 20))
        self.setStyleSheet(f"""
            QDialog {{ background:{bg} }}
            QLabel, QLineEdit, QPushButton {{ color:{ink}; font-size:14px }}
            QLabel#heading {{ font-size:20px; font-weight:600 }}
            QLabel#summary {{ background:{card}; border-radius:14px; padding:16px; font-size:16px }}
            QListWidget {{ background:transparent; border:none; outline:none; font-size:14px }}
            QLineEdit, QPushButton {{ background:{card}; border:1px solid {border}; border-radius:12px; padding:0 14px }}
            QPushButton {{ border-radius:18px; font-weight:600 }}
            QPushButton#closeSearch {{ padding:0; border-radius:18px }}
            QPushButton#closeSearch:hover {{ border:1px solid #5297fa }}
            QPushButton#sort {{ border-radius:15px; padding:0 7px }}
            QPushButton#primary {{ background:#0862da; color:white; border:none; padding:0 18px;
                min-height:36px; border-radius:18px }}
            QPushButton:hover, QLineEdit:focus {{ border:1px solid #5297fa }}
            QPushButton:disabled, QPushButton#primary:disabled {{ background:{card}; color:{muted}; border:none }}
            QProgressBar {{ background:{border}; border:none }}
            QProgressBar::chunk {{ background:#3689ff }}
        """)

    def show_step(self, step):
        if step in (0, 3):
            self.stop_probes()
        self.step = step
        self.retry_action = None
        self.status.clear()
        tr = self.tr_text
        for i, title in enumerate(tr(("Artist", "Song", "Format", "Download"),
                                     ("Исполнитель", "Песня", "Формат", "Загрузка"))):
            label = self.labels[i]
            label.setText(("✓" if i < step else str(i + 1)) + "   " + title)
            active = "background:#1c3658;color:#91c5ff" if self.dark else "background:#dbeaff;color:#005bab"
            color = ("#66dcb6" if self.dark else "#097959") if i < step else ("#a5b1c3" if self.dark else "#54657c")
            label.setStyleSheet("border-radius:17px;" + (active if i == step else f"color:{color}"))
        self.heading.setText(tr(("Find an artist", "Choose a recording", "Check the recording", "Download"),
                                ("Найди исполнителя", "Выбери запись", "Проверь запись", "Загрузка"))[step])
        self.change.setVisible(step == 1)
        self.columns.setVisible(step == 1)
        for widget in (self.query, self.find, self.results):
            widget.setVisible(step < 2)
        self.summary.setVisible(step >= 2)
        self.next.setVisible(step < 3)
        self.next.setText(tr(("Choose song  →", "View formats  →", "Download and open", ""),
                             ("Выбрать песню  →", "К форматам  →", "Скачать и открыть", ""))[step])
        if step < 2:
            self.context.setText(self.artist["name"] if step else tr("Enter at least two characters.", "Введи хотя бы два символа."))
            self.query.setPlaceholderText(tr("Song title", "Название песни") if step else tr("Artist", "Исполнитель"))
            self.query.blockSignals(True)
            self.query.setText(self.queries[step])
            self.query.blockSignals(False)
            self.populate()
            self.query.setFocus()
        else:
            self.context.setText(self.track.row["artist"])
            self.show_summary()
        self.buttons()
        self.schedule()

    def set_sort_label(self):
        arrow = " ↑" if self.results.ascending else " ↓"
        self.sort_button.setText(self.tr_text("Seeds", "Сиды") + arrow)

    def toggle_sort(self):
        self.results.ascending = not self.results.ascending
        self.set_sort_label()
        self.results.sortItems()
        self.schedule()

    def populate(self):
        self.stop_probes()
        self.results.blockSignals(True)
        self.results.clear()
        for row in self.rows[self.step]:
            item = Result(row)
            self.results.addItem(item)
            if row["id"] == self.choices[self.step]:
                self.results.setCurrentItem(item)
        self.results.blockSignals(False)
        if self.step == 1 and self.rows[1]:
            self.results.sortItems()

    def edited(self):
        if self.step < 2 and self.query.text() != self.queries[self.step]:
            self.stop_probes()
            self.queries[self.step] = self.query.text()
            self.rows[self.step] = []
            self.choices[self.step] = None
            self.results.clear()
            self.status.clear()
            self.retry_action = None
            self.buttons()

    def search(self):
        if self.step >= 2 or not self.find.isEnabled():
            return
        query = self.query.text().strip()
        self.stop_probes()
        self.results.clear()
        self.rows[self.step] = []
        self.choices[self.step] = None
        if not self.step:
            self.run_job(music.artists, query)
        else:
            self.run_job(music.tracks, self.artist["id"], query)

    def selected(self, item, _old):
        if self.step < 2:
            self.choices[self.step] = item.row["id"] if item else None
            self.buttons()
            self.schedule()

    def advance(self, *_):
        if self.job or self.step == 3 or not self.next.isEnabled():
            return
        item = self.results.currentItem()
        if self.step == 0:
            if self.artist != item.row:
                self.rows[1], self.choices[1] = [], None
            self.artist = item.row
            self.show_step(1)
        elif self.step == 1:
            if item.error:
                item.error = ""
                self.buttons()
                self.schedule()
                self.results.viewport().update()
                return
            self.track = item
            self.show_step(2)
        else:
            self.begin_download(False)

    def download_best(self):
        if self.job or self.step not in (1, 2) or not self.best.isEnabled():
            return
        self.track = self.results.currentItem()
        self.begin_download(True)

    def begin_download(self, best):
        self.prefer_quality = best
        self.show_step(3)
        self.restart_download()

    def back(self):
        if self.step and self.job is None:
            self.show_step(self.step - 1)

    def buttons(self):
        idle = self.job is None
        self.change.setEnabled(idle)
        self.previous.setVisible(idle and self.step > 0)
        self.cancel.setVisible(not idle or self.step == 0)
        self.cancel.setText(self.tr_text("Close", "Закрыть") if idle else self.tr_text("Cancel", "Отмена"))
        self.find.setEnabled(idle and len(self.query.text().strip()) >= 2)
        self.query.setEnabled(idle)
        self.results.setEnabled(idle)
        if self.step == 1:
            item = self.results.currentItem()
            if item and item.error:
                self.next.setText(self.tr_text("Retry check", "Повторить проверку"))
                self.status.setText(item.error)
            else:
                self.next.setText(self.tr_text("View formats  →", "К форматам  →"))
                if self.results.count() and idle:
                    self.probe_progress()
        self.next.setEnabled(idle and (self.results.currentItem() is not None if self.step < 2
                                       else bool((self.track.info or {}).get("has_sources"))))
        self.retry.setVisible(idle and self.retry_action is not None)
        current = self.results.currentItem()
        available = current is not None and (current.info is None or current.info["has_sources"])
        self.best.setVisible(self.step in (1, 2) and self.retry_action is None)
        self.best.setEnabled(idle and available)

    def row_status(self, item):
        if item.error:
            return self.tr_text("Check failed", "Ошибка проверки")
        info = item.info or item.partial
        if info is None:
            return "—"
        if not info["has_sources"]:
            return self.tr_text("Unavailable", "Нет источников")
        return quality_text(info, self.ru)

    def show_summary(self):
        row = self.track.row
        info = self.track.info or self.track.partial
        details = self.row_status(self.track)
        if info and info["has_sources"]:
            counts = info.get("seeders_by_format", {})
            if counts:
                details = "\n".join(quality_text({"format": fmt, "seeders": count}, self.ru)
                                    for fmt, count in counts.items())
            elif info.get("formats") and info.get("seeders") is None:
                details = ", ".join(info["formats"])
        self.summary.setText(f'{row["title"]}\n{recording(row)}\n\n{details}')
        if self.step == 2:
            if self.track.error or (info and not info["has_sources"]):
                self.retry_action = self.retry_quality
                self.status.setText(self.track.error or self.tr_text("No matching file found.", "Подходящего файла нет."))
            elif self.track.info:
                self.status.setText(self.tr_text("Best quality tries FLAC/WAV first. Download and open uses the fastest source.",
                                                 "В лучшем качестве сначала проверим FLAC и WAV. «Скачать и открыть» выберет самый быстрый источник."))
            else:
                self.probe_progress()

    def stop_probes(self):
        self.timer.stop()
        for job, _item in self.probes.values():
            job.cancelled.set()
        self.probes.clear()
        self.progress.hide()

    def probe_progress(self):
        current = self.results.currentItem()
        if self.step == 2 and current and (current.info or current.error):
            self.progress.hide()
            return
        if not self.probes:
            self.progress.hide()
            if self.step == 1:
                self.status.setText(self.tr_text("Seed counts reported by trackers.",
                                                 "Число сидов указано по данным трекеров."))
            else:
                self.status.setText(self.tr_text("Checking sources…", "Проверяем источники…"))
            return
        self.progress.setRange(0, 0)
        self.progress.show()
        count = len(self.probes)
        stage = current.stage if current and not current.info else ""
        if not stage:
            stage = next((item.stage for _, item in self.probes.values() if item.stage), "")
        label = stage or self.tr_text("Finding sources…", "Ищем источники…")
        if self.step == 1:
            label += self.tr_text(f"   ·   {count} in progress", f"   ·   Проверяем записей — {count}")
        self.status.setText(label)

    def schedule(self, *_):
        if self.step in (1, 2) and not self.job and len(self.probes) < MAX_PROBES:
            if not self.timer.isActive():
                self.timer.start()

    def probe_next(self):
        if self.step not in (1, 2) or self.job:
            return
        items = [self.results.currentItem()]
        if self.step == 1:
            first = max(0, self.results.indexAt(self.results.viewport().rect().topLeft()).row())
            limit = max(MAX_PROBES, self.results.viewport().height() // max(1, self.results.sizeHintForRow(0)) + 1)
            items.extend(self.results.item(i) for i in range(first, min(self.results.count(), first + limit)))
        for item in items:
            if len(self.probes) >= MAX_PROBES:
                break
            if not item or item.info or item.error or any(other is item for _, other in self.probes.values()):
                continue
            job = self.job_class(music.quality, self.token, item.row["id"])
            self.probes[job.signals] = (job, item)
            job.signals.done.connect(self.probed)
            job.signals.failed.connect(self.probe_failed)
            job.signals.progress.connect(self.probe_status)
            job.signals.decoded.connect(self.probe_partial)
            QThreadPool.globalInstance().start(job)
        if self.probes:
            self.buttons()
            if self.step == 2:
                self.show_summary()

    def probe_status(self, text, _done, _total):
        entry = self.probes.get(self.sender())
        if entry:
            entry[1].stage = text
            if self.step == 1:
                self.buttons()
            elif self.track is entry[1]:
                self.probe_progress()

    def probe_partial(self, info):
        entry = self.probes.get(self.sender())
        if entry and entry[1].partial != info:
            item = entry[1]
            item.partial = info
            self.refresh_row(item)

    def probe_failed(self, message):
        self.probed(None, self.friendly(message))

    def probed(self, info, error=""):
        entry = self.probes.pop(self.sender(), None)
        if not entry:
            return
        item = entry[1]
        item.info, item.error, item.stage = info, error, ""
        item.partial = None
        if info:
            item.row.update(info)
        self.refresh_row(item)
        self.schedule()

    def refresh_row(self, item):
        if self.step == 1:
            self.results.sortItems()
            self.results.viewport().update()
            if not self.probes:
                self.progress.hide()
        elif item is self.track:
            self.show_summary()
            if item.info or item.error:
                self.progress.hide()
        self.buttons()

    def retry_quality(self):
        for key in ("has_sources", "formats", "format", "seeders", "seeders_by_format"):
            self.track.row.pop(key, None)
        self.track.info, self.track.error = None, ""
        self.show_summary()
        self.buttons()
        self.schedule()

    def run_job(self, action, *args):
        self.retry_action = None
        self.status.setText(self.tr_text("Searching…", "Ищем…") if self.step < 2 else self.tr_text("Connecting…", "Подключаемся…"))
        self.progress.setRange(0, 0)
        self.progress.show()
        self.job = self.job_class(action, self.token, *args)
        self.job.signals.done.connect(self.completed)
        self.job.signals.failed.connect(self.failed)
        self.job.signals.progress.connect(self.report)
        QThreadPool.globalInstance().start(self.job)
        self.buttons()

    def report(self, text, done, total):
        if self.job is None:
            return
        self.status.setText(text)
        self.progress.setRange(0, total)
        self.progress.setValue(done)

    def completed(self, result):
        if not self.job:
            return
        self.job = None
        self.progress.hide()
        if self.step == 3:
            self.path = result
            self.accept()
            return
        self.rows[self.step] = result
        self.show_step(self.step)
        if not result:
            self.status.setText(self.tr_text("No results. Try a different spelling.", "Ничего не найдено. Попробуй другое написание."))
        elif self.step == 0:
            self.status.setText(self.tr_text("Choose an artist.", "Выбери исполнителя."))

    def friendly(self, message):
        if "502" in message:
            return self.tr_text("Sources are temporarily unavailable. Try again.",
                                "Источники временно недоступны. Попробуй ещё раз.")
        if "504" in message:
            return self.tr_text("The server did not respond in time (504). Try again.",
                                "Сервер не успел ответить (504). Попробуй ещё раз.")
        if "timed out" in message.lower():
            return self.tr_text("Time limit reached. Try again.", "Время ожидания истекло. Попробуй ещё раз.")
        if "429" in message:
            return self.tr_text("The service is busy. Try again shortly.", "Сервис занят. Повтори чуть позже.")
        return message

    def failed(self, message):
        if self.job is None:
            return
        self.job = None
        self.progress.hide()
        self.status.setText(self.friendly(message))
        self.retry_action = self.search if self.step < 2 else self.restart_download
        self.buttons()

    def restart_download(self):
        row = self.track.row
        resume = self.resume.setdefault((row["id"], self.prefer_quality), {})
        self.run_job(music.import_track, row, resume, self.prefer_quality)

    def retry_step(self):
        action, self.retry_action = self.retry_action, None
        if action:
            action()

    def reject(self):
        self.stop_probes()
        if self.job:
            self.job.cancelled.set()
        self.job = None
        super().reject()
