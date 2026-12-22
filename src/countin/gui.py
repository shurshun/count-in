"""Count-In desktop app."""

import logging
import math
import os
import subprocess
import sys
import threading
import random
import time
from collections import deque
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from html import escape
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

import numpy as np
from PySide6.QtCore import QSignalBlocker, QByteArray, QDataStream, QEvent, QLineF, QLocale, QObject, QSettings, QStandardPaths, QUrl, QPoint, QPointF, QRect, QRectF, QRunnable, QSize, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QAction, QCursor, QDesktopServices, QFont, QFontDatabase, QIcon, QImage, QImageReader, QKeySequence, QColor, QPainter, QPainterPath, QPen, QPalette, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QAbstractButton, QToolButton, QStyle, QSizePolicy, QAbstractSpinBox, QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QFrame,
    QGridLayout, QHBoxLayout, QInputDialog, QLabel, QLayout, QLineEdit, QMenu, QPlainTextEdit, QMainWindow, QMessageBox, QProgressBar, QPushButton, QRadioButton, QScrollArea,
    QGraphicsDropShadowEffect, QSlider, QSpinBox, QSplitter, QStackedWidget, QWidgetAction, QTextBrowser, QVBoxLayout, QWidget,
)

from .export import (
    backing_levels, export_audio, export_job, export_zones, find_zones, multitrack_dir, save_job, source_revision,
    target_path,
)
from .jobs import AudioWork, Cancelled, Job
from .loop_audio import (
    audible_edits, clicks_for, count_clicks, count_pattern, edit_clock, edited_clicks,
    edited_count, edited_downbeat, entry_beat, pause_count, song_clicks_for, song_grid_beats,
)
from .player import Player, stereo_peak
from .preview import (
    PREVIEW_AFTER, PREVIEW_FROM, PreviewState, STARTER_CACHE_LIMIT, STARTER_SECONDS, _thin_lead,
    cache_playback_job, full_render_seconds, prepare_lead_job, preview_job, render_live_clicks, stretch_preview,
    tap_audio_job,
)
from .separation import (
    CLOUD_KEY, CLOUD_OVERLAP, PARTS, _covers, _stems, cloud_key, cloud_on, cloud_overlap, pref_bool,
    separate_job, backing_mix,
)
from .session import (
    COUNT_VOICE_DEFAULT, GuitarProImport, METRONOME_VOICE_DEFAULT, Settings, Track, preview_settings,
)
from .theme import GREEN, MINT, ORANGE, ChoiceDelegate, accent_color, contrast, is_dark, luminance, on_accent, window_color
from .waveform import Overview, PlayheadLayer, Wave, peaks_per_ms
from . import changes, i18n, update
from .diagnostics import metrics
from .editor_controls import EditLane, GainSlider, GainLabel, GainEdit, Meter, Choice, Fader, channel_strip
from .i18n import _
from .help import HELP, TIPS
from .tempo_lane import TempoLane
from . import library, practice_view, studio
from .core import practice
from . import audio_devices
from .core.stems import balanced
from .core import analyze as an
from .core import io
from .core import render as rd
from .core import cloud, guitar_pro, songs, tempo, timeline, tone
from .core import zones as zn
from .core import assets
from .core.io import resource

log = logging.getLogger("countin")

AUDIO_EXT = {".mp3", ".flac", ".m4a", ".wav", ".aif", ".aiff", ".ogg"}
SPECULATIVE_DELAY_MS = 1200
SPEED_PRESETS = (75, 80, 85, 90, 95, 100)
MUTE = -41  # level slider bottom means "remove"
# Parts the backing-track card can turn down: (stem name in the model, label, icon, mute tooltip)
# Why each job runs, shown under its progress title
JOB_WHY = {
    "zones_job": "Раскладываю песню на дорожки, чтобы найти паузы без убранных инструментов. Это делается один раз на трек.",
    "save_job": "Сохраняю трек с отсчётом и выбранным уровнем дорожек.",
    "export_job": "Сохраняю мультитрек. Дорожки, клик и темп начинаются с первого такта.",
}

# Lines that turn up while a job runs
PHRASES = (
    "Барабанщик уже считает: раз, два, три, четыре…",
    "Гитарист подкручивает колки",
    "Басист где-то рядом, его просто не слышно",
    "Звукорежиссёр просит ещё немного вокала в мониторе",
    "Метроном не устаёт, в отличие от барабанщика",
    "Первая доля — самая важная, мы её не пропустим",
    "Кто-то за кулисами ищет медиатор",
    "Хай-хэт уже на подставке",
    "В репетиционной пахнет кофе и проводами",
    "Вокалист распевается: ми-ми-ми",
    "Каждая нейросеть мечтает стать барабанщиком",
    "Темп держим, даже когда очень хочется ускориться",
)
FORMAT_NAMES = {None: "Как у исходника", "mp3": "MP3", "flac": "FLAC", "alac": "ALAC", "wav": "WAV"}

# What the centred progress card says under its title
BUSY_WHY = {
    "analysis": "Читаю аудио и готовлю сетку темпа.",
    "separation": "Раскладываю песню на гитару, вокал, бас, барабаны и пианино. Трек уже можно слушать и править.",
}


STYLE = """
QMainWindow, QStackedWidget > QWidget, #header { background: @WINDOW@; }
QFrame#footer { background: @SIDEBAR@; border: 1px solid @BORDER@; border-radius: 11px; }
QFrame#footer QStackedWidget > QWidget, QFrame#footer QLabel { background: transparent; color: @FIELD@; }
QFrame#footer QLabel#version { background: @CARD@; border-radius: 7px; padding: 3px 8px; font-weight: 600; }
QFrame#footer QPushButton#small, QFrame#footer QPushButton#cancelBacking {
    color: @INK@; border: 1px solid @BORDER@; border-radius: 8px; padding: 3px 10px; background: @CARD@;
}
QFrame#footer QPushButton#small:hover, QFrame#footer QPushButton#cancelBacking:hover { background: @HOVER@; }
/* Use the list delegate on macOS too. The native menu delegate ignores the popup text color. */
QComboBox { combobox-popup:0; background:@CARD@; color:@INK@; border:1px solid @BORDER@;
            border-radius:7px; padding:3px 30px 3px 9px; }
QComboBox:disabled {color:@FIELD@;}
QComboBox QAbstractItemView {background:@CARD@; color:@INK@; border:1px solid @BORDER@;
    outline:0; padding:3px; selection-background-color:@CHOICE@; selection-color:@CHOICE_INK@;}
QComboBox QAbstractItemView::item {padding:5px 9px; border-radius:5px;}
QComboBox QAbstractItemView::item:disabled {color:@FIELD@;}
QComboBox QAbstractItemView::item:hover {background:@HOVER@;}
QComboBox QAbstractItemView::item:selected {background:@CHOICE@; color:@CHOICE_INK@;}
QComboBox QAbstractItemView QScrollBar:vertical {background:@CARD@; width:10px; margin:0;}
QComboBox QAbstractItemView QScrollBar::handle:vertical {background:@FIELD@; border-radius:4px; min-height:20px;}
QComboBox QAbstractItemView QScrollBar::add-line:vertical,
QComboBox QAbstractItemView QScrollBar::sub-line:vertical {height:0;}
QComboBox QAbstractItemView QScrollBar::add-page:vertical,
QComboBox QAbstractItemView QScrollBar::sub-page:vertical {background:transparent;}
QComboBox:hover:enabled, QComboBox:focus { border-color:@LINK@; }
QComboBox::drop-down { subcontrol-origin:padding; subcontrol-position:center right;
                      width:30px; border:none; background:transparent; }
QComboBox::down-arrow { image:url("@CHEVRON@"); width:12px; height:8px; }
QPushButton#update { background: #0a84ff; color: white; border: none; border-radius: 10px; font-weight: 700;
                     min-height: 22px; padding: 2px 12px; }
QPushButton#update:hover { background: #409cff; }
#title { font-size: 24px; font-weight: 600; }
#keyBig { font-size: 30px; font-weight: 600; }
#headerLabel { font-size: 15px; color: @FIELD@; }
QPushButton#iconButton { border: 1px solid @BORDER@; border-radius: 14px; background: rgba(127,127,127,0.12); padding: 0; }
QPushButton#iconButton:hover { background: rgba(127,127,127,0.24); }
#progOverlay { background: transparent; }
#sepWait { color: @WARN@; font-weight: 600; }
#progTitle { font-size: 26px; font-weight: 700; }
#progWhy, #progEta { font-size: 15px; color: @FIELD@; }
#progPhrase { font-size: 15px; font-style: italic; color: @FIELD@; }
#subtitle { color: @FIELD@; }
#warning { color: @WARN@; }
QPushButton#beatNote { color:@WARN@; background:rgba(235,155,30,.14); border:none;
                       border-radius:12px; padding:0 9px; font-size:12px; font-weight:600; }
QPushButton#beatNote:hover { background:rgba(235,155,30,.24); }
QPushButton#beatNote::menu-indicator { width:0; }
#drop { border: 2px dashed @BORDER@; border-radius: 18px; color: @FIELD@; font-size: 18px; }
QPushButton#recentMore { border: 1px solid @BORDER@; border-radius: 22px; font-size: 22px;
                        font-weight: 600; padding: 0 0 9px; color: @ACCENT@; }
QPushButton#recentMore:hover { background: rgba(64,133,245,.18); }
QFrame#card { background: @CARD@; border: 1px solid @BORDER@; border-radius: 12px; }
#cardTitle { font-weight: 600; font-size: 16px; }
QFrame#saveRail { background: rgba(127,127,127,.08); border-radius:12px; }
QPushButton#saveMode { background:transparent; border:0; border-radius:9px; text-align:left;
                       min-height:28px; padding:6px 10px; font-size:14px; font-weight:550; }
QPushButton#saveMode:hover { background: rgba(127,127,127,.12); }
QPushButton#saveMode:checked { background: rgba(64,133,245,.21); }
QPushButton#saveMode:focus { border:1px solid @ACCENT@; padding:5px 9px; }
QFrame#songKey { background:rgba(164,215,241,.11); border-radius:12px; }
#optionTitle { font-weight: 600; font-size: 16px; }
#optionNote { font-size: 13px; color: @FIELD@; }
QDialog#exportDialog { background: @CARD@; }
#exportDialog QLabel, #exportDialog QRadioButton, #exportDialog QCheckBox, #exportDialog QPushButton { color:@INK@; }
#exportDialog QLabel:disabled, #exportDialog QCheckBox:disabled, #exportDialog QLabel#field,
#exportDialog QLabel#optionNote { color:@FIELD@; }
#exportDialog QPushButton[seg]:checked, #exportDialog QPushButton#primary { color:@ACCENT_TEXT@; }
#exportDialog QPushButton#saveMode[editingFolder="true"] { background:transparent; border:none; }
#exportDialog QScrollArea, #exportDialog QWidget#exportPanel { background: transparent; }
#exportDialog QFrame#saveRail { background: @SIDEBAR@; }
#exportDialog QLineEdit#targetName { background: @WINDOW@; color:@INK@; border:1px solid @BORDER@;
                                   border-radius:7px; font-size:14px; padding:7px 10px; }
#exportDialog QLineEdit#targetName:focus { border-color:@LINK@; }
#exportDialog QLabel#nameWarning { color:@WARN@; font-size:13px; }
#field { color: @FIELD@; }
QPushButton[seg] { border: 1px solid rgba(127,127,127,0.35); background: rgba(127,127,127,0.06);
                   padding: 3px 11px; min-height: 18px; border-radius: 0; }
QPushButton[seg="first"] { border-top-left-radius: 6px; border-bottom-left-radius: 6px; }
QPushButton[seg="last"] { border-top-right-radius: 6px; border-bottom-right-radius: 6px; }
QPushButton[seg]:checked { background: @ACCENT@; color: @ACCENT_TEXT@; border-color: @ACCENT@; }
QPushButton#primary { background: @ACCENT@; color: @ACCENT_TEXT@; border: none;
                      border-radius: 9px; padding: 7px 20px; font-size: 14px; font-weight: 600; min-height: 22px; }
QPushButton#primary:disabled { background: rgba(127,127,127,0.25); }
QPushButton#tool { border: 1px solid @BORDER@; border-radius: 9px; padding: 6px 14px; font-size: 14px; font-weight:600;
                   background: @CARD@; min-height: 22px; }
QFrame#editTools { background:@CARD@; border:1px solid @BORDER@; border-radius:11px; }
QFrame#editGroup { background:rgba(64,133,245,.13); border-radius:19px; }
QWidget#editTools QPushButton#tool { font-size:13px; font-weight:550; min-height:22px; padding:5px 10px;
                                     border:none; border-radius:16px; background:transparent; }
QWidget#editTools QPushButton#tool:hover { background:rgba(127,127,127,.14); }
QWidget#editTools QPushButton#tool:checked { background:@ACCENT@; color:@ACCENT_TEXT@; }
QWidget#editTools QPushButton#tool:disabled { color:@FIELD@; }
QFrame#editTools QPushButton#resetTrack { border:1px solid @BORDER@; border-radius:15px;
    background:rgba(127,127,127,.10); font-size:13px; font-weight:600; padding:6px 13px; }
QFrame#editTools QPushButton#resetTrack:hover { background:rgba(127,127,127,.22); }
QFrame#editTools QPushButton#resetTrack:disabled { color:@FIELD@; }
QFrame#songCard { background:#202d36; border-radius:10px; border-left:4px solid #5fc9b0; }
QFrame#songCard QLabel { color:#e6ecf2; }
QFrame#songCard QLabel#subtitle { color:#c2d1d9; }
QFrame#songCard QLabel#artist { color:#91e6c9; font-size:12px; font-weight:600; }
QLabel#fileFormat { background:rgba(127,127,127,.16); border-radius:5px;
                    padding:3px 7px; font-size:12px; font-weight:600; }
QToolButton#fileTile { border:1px solid @BORDER@; border-radius:10px; padding:2px; font-size:13px; font-weight:600; }
QToolButton#fileTile[accent="true"] { background:rgba(64,133,245,.14); }
QToolButton#fileTile:hover { background:rgba(64,133,245,.23); }
QToolButton#fileTile[glyph="close"]:enabled:hover { background:rgba(224,84,76,.18); }
QToolButton#fileTile:disabled { color:@FIELD@; }
QFrame#presets { background:rgba(127,127,127,.11); border-radius:18px; }
QPushButton#percent { min-width:48px; padding:0 3px; min-height:30px; border:none; border-radius:15px;
                      background:transparent; font-size:14px; font-weight:600; }
QPushButton#percent:hover { background:rgba(127,127,127,.17); }
QPushButton#percent:checked, QPushButton#tapMain { background:@ACCENT@; color:@ACCENT_TEXT@; }
QPushButton#tapMain { border:none; font-size:18px; font-weight:600; border-radius:22px; min-height:44px; }
QPushButton#tapMain:hover { background:#317dce; color:white; }
QFrame#console QPushButton#ratio { padding:0; border:1px solid @BORDER@; border-radius:21px; font-size:17px; font-weight:600; }
QFrame#console QPushButton#ratio:hover { background:rgba(127,127,127,.16); }
QFrame#console Segmented { background:rgba(127,127,127,.14); border-radius:14px; }
QFrame#console QPushButton[seg] { min-height:24px; padding:0 8px; font-size:12px;
                                 border:0; border-radius:12px; }
QFrame#console QPushButton[seg]:!checked { background:transparent; }
QFrame#console QPushButton[seg]:!checked:enabled:hover { background:rgba(127,127,127,.14); }
QFrame#console QPushButton#solo { border:1px solid @BORDER@; border-radius:14px; padding:0; }
QFrame#console QPushButton#solo:checked { background:@ACCENT@; color:@ACCENT_TEXT@; }
QPushButton#tool:hover { border-color:@ACCENT@; }
QPushButton#tool:pressed { background:rgba(128,145,166,65); }
QPushButton#tool:disabled { color: @FIELD@; }
QPushButton#headBtn { border: 1px solid @BORDER@; border-radius: 9px; background: rgba(127,127,127,0.10);
                      font-size: 14px; font-weight: 600; min-height: 28px; padding: 0 12px; }
QPushButton#headBtn:hover { background: rgba(127,127,127,0.22); }
QPushButton#headBtn:disabled { color: rgba(127,127,127,0.6); }
QPushButton#headBtn[accent="true"] { background: @ACCENT@; color: @ACCENT_TEXT@; border-color: @ACCENT@; }
QPushButton#headBtn[accent="true"]:disabled { background: rgba(127,127,127,0.10); color: rgba(127,127,127,0.6);
                                              border-color: @BORDER@; }
QPushButton#solo { border: 1px solid rgba(127,127,127,0.3); border-radius: 6px; padding: 0; font-weight: 600; }
QPushButton#small:checked, QPushButton#solo:checked { background: @ACCENT@; border-color: @ACCENT@; color: white; }
QFrame#console { background: @CARD@; border: 1px solid @BORDER@; border-radius: 9px; }
QFrame#console QCheckBox { font-size: 12px; }
QFrame#console QLabel#cardTitle { font-size: 14px; font-weight: 600; }
QFrame#console QPushButton#small { min-width: 20px; padding: 2px 6px; min-height: 19px; }
QFrame#console QComboBox { font-size: 12px; }
QFrame#channel { background: transparent; border:none; border-bottom: 1px solid @BORDER@; }
QFrame#channel:hover { background:rgba(127,127,127,.055); }
QPushButton#small:hover:!checked, QPushButton#solo:hover:!checked, QPushButton#clearMix:hover {
    background:rgba(105,175,224,.19);
}
QPushButton#tracks { background:rgba(72,136,245,0.13); color:@LINK@; border:none;
                     border-radius:7px; padding:5px 12px; font-weight:600; }
QPushButton#tracks::menu-indicator { width:0; }
QFrame#stemTile { background:rgba(127,127,127,.12); border-radius:10px; }
QFrame#stemTile:hover { background:rgba(127,127,127,.2); }
QFrame#stemTile QLabel { background:transparent; }
QFrame#channel QSlider::sub-page:horizontal { background: rgba(127,127,135,0.32); }
QFrame#channel QSlider::handle:horizontal { width: 11px; margin: -7px 0; border: 1px solid #8993a1;
  border-radius: 3px; background: qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #ffffff,stop:0.4 #e3eaf2,stop:0.43 #354457,stop:0.57 #354457,stop:0.6 #ffffff,stop:1 #c2cbd6); }
QFrame#channel QSlider::handle:horizontal:focus { border-color: @ACCENT@; }
QPushButton#outputMute { border:1px solid transparent; border-radius:16px; padding:0; background:transparent; }
QPushButton#outputMute:hover, QPushButton#outputMute:focus { border-color:@LINK@; background:rgba(127,127,127,.14); }
QPushButton#outputMute:checked { background:rgba(220,60,72,.16); }
QLabel#channelTitle { font-weight: 600; font-size: 13px; }
QFrame#channel QPushButton { border: 1px solid @BORDER@; border-radius: 14px; background: rgba(127,127,135,0.09);
                             padding: 0; font-size: 13px; font-weight: 600; }
QFrame#channel QPushButton:hover, QFrame#channel QPushButton:focus { border-color: @ACCENT@; }
QFrame#channel QPushButton#mute:checked { background: #ce3f4a; border-color: #ce3f4a; color: white; }
QFrame#channel QPushButton#solo:checked { background: #ffc34d; border-color: #efae38; color: #382403; }
QLabel#mixGain { font-size: 12px; font-weight: 600; border-radius: 6px; background: rgba(127,127,135,0.10); }
QLabel#mixGain:hover, QLabel#mixGain:focus { color: @LINK@; background: @WINDOW@; }
QLineEdit#gainEdit { background: @WINDOW@; border: 1px solid @LINK@; border-radius: 5px;
                      font-size: 13px; font-weight: 600; padding: 0; }
QLabel#leadTitle { font-weight: 600; font-size: 14px; }
QLabel#leadStatus { font-size: 12px; color: @WARN@; }
QPushButton#clearMix { border: 1px solid @BORDER@; border-radius: 13px; padding: 0 10px;
                       background: rgba(127,127,135,.10); font-size: 13px; font-weight: 500; min-height: 26px; }
QPushButton#clearMix:hover, QPushButton#clearMix:focus { border-color: @LINK@; }
QPushButton#clearMix:pressed { background: @ACCENT@; color: @ACCENT_TEXT@; }
QPushButton#small { border: 1px solid rgba(127,127,127,0.3); border-radius: 6px; padding: 2px 8px;
                    background: rgba(127,127,127,0.06); min-width: 26px; }
QSlider::groove:horizontal { height: 4px; background: rgba(127,127,127,0.3); border-radius: 2px; }
QCheckBox#rowCheck { margin-left: 2px; }  /* the box lines up with the row icons above */
QSlider::sub-page:horizontal { background: @ACCENT@; border-radius: 2px; }
QSlider::handle:horizontal { width: 16px; height: 16px; margin: -6px 0; border-radius: 8px;
                             background: white; border: 1px solid rgba(0,0,0,0.25); }
QFrame#console QPushButton[seg]:disabled:checked { background:rgba(127,127,127,.24); border-color:@BORDER@; color:@FIELD@; }
QFrame#console QLabel:disabled, QFrame#console QPushButton:disabled,
QFrame#console QCheckBox:disabled, QFrame#console QComboBox:disabled { color:rgba(127,127,127,.8); }
QFrame#console QSlider::sub-page:horizontal:disabled { background:rgba(127,127,127,.42); }
QFrame#console QSlider::handle:horizontal:disabled { background:rgba(127,127,127,.85); }
QFrame#busyCard { background: @SEP_CARD@; border: 1px solid @BORDER@; border-radius: 20px; }
#busyTitle { font-size: 24px; font-weight: 700; }
#busyWhy { font-size: 14px; color: @FIELD@; }
#busyEta { font-size: 14px; font-weight: 600; }
QFrame#tipCard { background: @TIP_CARD@; border: 1px solid @BORDER@; border-radius: 14px; }
#tipText { font-size: 14px; }
#helpTitle { font-size: 26px; font-weight: 700; }
#helpLine { font-size: 14px; }
QScrollArea#helpArea, QScrollArea#helpArea > QWidget > QWidget { background: @WINDOW@; border: none; }
QFrame#busyPill { background: @SEP_CARD@; border: 1px solid @BORDER@; border-radius: 19px; }
#pillText { font-size: 14px; font-weight: 600; }
#pillNote { font-size: 14px; font-weight: 600; color: @WARN@; }
QFrame#transport { background: @CARD@; border: 1px solid @BORDER@; border-radius: 12px; }
QPushButton#tbtn { border: none; border-radius: 17px; background: rgba(127,127,127,0.10);
                    min-width: 34px; max-width: 34px; min-height: 34px; max-height: 34px; padding: 0; }
QPushButton#tbtn:checked { background: rgba(64,133,245,.24); }
QPushButton#tbtn:hover { background: rgba(127,127,127,0.18); }
QPushButton#tplay { border:none; border-radius:22px; background:@ACCENT@; padding:0;
                     min-width:44px; max-width:44px; min-height:44px; max-height:44px; }
QPushButton#tplay:disabled { background: rgba(127,127,127,0.35); }
QFrame#lcd { background: rgba(127,127,127,0.11); border-radius: 9px; }
QFrame#lcdDivider { background: rgba(126,149,171,0.27); }
#lcdTime { font-size: 19px; font-weight: 600; }
#lcdSub { font-size: 12px; color: @FIELD@; }
QFrame#vsep { background: @BORDER@; }
#groupTitle { font-size: 13px; font-weight: 600; color: @FIELD@; }
#chipText { font-size: 14px; font-weight: 600; }
QFrame#hline { background: @BORDER@; max-height: 1px; min-height: 1px; }
QPushButton#round { border: 1px solid @BORDER@; border-radius: 16px; background: rgba(127,127,127,0.10); padding: 0;
                    min-width: 32px; max-width: 32px; min-height: 32px; max-height: 32px; }
QPushButton#round:hover, QPushButton#tapPad:hover { background: rgba(127,127,127,0.22); }
QPushButton#tapPad { border: 1px solid @BORDER@; border-radius: 9px; background: rgba(127,127,127,0.10);
                     font-size: 15px; font-weight: 600; min-height: 30px; padding: 0 14px; }
QPushButton#candidate { border: none; border-radius: 8px; background: rgba(255,159,10,0.16); color: @WARN@;
                        padding: 7px 10px; text-align: left; font-weight: 600; }
#unit { font-size: 13px; font-weight: 600; color: @FIELD@; }
#badge { background: #ff9f0a; color: white; border-radius: 10px; font-weight: 700; min-width: 20px; max-width: 20px;
         min-height: 20px; max-height: 20px; }
"""


# App icon variants. The built ICO/ICNS stay light; this only changes the window and Dock icon while running.
ICON_CHOICES = {"light": "Светлая", "dark": "Тёмная"}
LANG_KEY = "appearance/language"
SITE = "https://count-in.app/"
SEEN_KEY = "app/seen_version"  # the version whose What's New the user has seen


def site_url(path: str = "") -> str:
    """A page of the site in the app's language: the Russian pages live under /ru/."""
    return SITE + ("" if i18n.language() == "en" else "ru/") + path
ICON_KEY = "appearance/icon"
ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256, 512, 1024)


def icon_choice() -> str:
    """Saved icon choice; a missing or unknown value means light."""
    v = QSettings().value(ICON_KEY, "light")
    return v if v in ICON_CHOICES else "light"


def app_icon(variant: str) -> QIcon:
    icon = QIcon()
    for size in ICON_SIZES:
        path = resource("assets", "icons", variant, "png", f"Count-In-{size}.png")
        if path.exists():
            icon.addFile(str(path), QSize(size, size))
    return icon


def apply_icon(app: QApplication) -> str:
    """Sets the app and window icon from the saved choice. Returns the variant."""
    variant = icon_choice()
    icon = app_icon(variant)
    app.setWindowIcon(icon)
    for w in app.topLevelWidgets():
        w.setWindowIcon(icon)
    return variant


def search_levels(t: Track, s: Settings) -> dict:
    """The levels the pauses are searched with: each part at the lowest level it was set to on this track.
    Raising a part again, fully or partly, to check the hi-hat against it keeps the pauses where they were;
    only the threshold or the user's own edits change them."""
    out = dict(t.search_levels or {})
    for k, v in s.levels.items():
        if v < 0:  # a boosted part never makes a pause
            out[k] = min(v, out.get(k, 0.0))
    return out


def search_key(t: Track, s: Settings) -> tuple:
    return tuple(sorted(search_levels(t, s).items())), s.threshold


def zones_key(s: Settings) -> tuple:
    return tuple(sorted(s.levels.items())), s.threshold


def quiet_stems(stems, sr):
    """Conservatively hide residual noise. Check the loudest 100 ms as well as the whole stem."""
    power = {}
    block = max(1, sr // 10)
    for name, data in stems.items():
        if not len(data):
            continue
        # Reduce directly over both channels. Avoid copying a full song or cancelling opposite phases.
        n = len(data) // block * block
        samples = data[:n].reshape(-1, block, data.shape[1])
        energy = np.einsum("ijk,ijk->i", samples, samples, dtype=np.float64)
        tail = data[n:]
        end = np.einsum("ij,ij->", tail, tail, dtype=np.float64)
        power[name] = ((energy.sum() + end) / data.size,
                       max(energy.max(initial=0) / (block * data.shape[1]), end / max(1, tail.size)))
    if not power or not np.isfinite(list(power.values())).all():
        return set()
    mean, peak = np.max(list(power.values()), axis=0)
    # Below the strongest channel by 40 dB overall AND 26 dB at the loudest point.
    return {k for k, (avg, high) in power.items() if avg < mean * 1e-4 and high < peak * 10 ** -2.6}


def mix_job(job: "Job", seq: int, pcm: np.ndarray, sr: int, st, levels: dict, search, memo=None, pans=None):
    """The backing (the song minus the turned-down stems), its waveform peaks and, when search holds
    (bars, threshold, search levels, fit the threshold), the pauses. They are searched in the mix without the
    search levels' parts, which may differ from what plays; with fit set the threshold first gets fitted to that
    mix (zones.auto_threshold). Runs off the UI thread: on a six-minute song this is about 0.4 s.
    Returns the waveform, pause results and quiet channels for the current sequence."""
    memo = {} if memo is None else memo
    if st is not None and memo.get("analyzed_stems") is not st:
        memo["quiet"] = quiet_stems(st, sr)
        memo["analyzed_stems"] = st
    wave_key = (st is not None, tuple(sorted(levels.items())), tuple(sorted((pans or {}).items())))
    old_wave = memo.get("wave")
    def mixed(span, gains, balance=None):
        job.check_cancel()
        if not st or not (gains or balance):
            return pcm[span]
        return backing_mix(pcm[span], {n: v[span] for n, v in st.items()}, gains, balance)

    if old_wave is not None and old_wave[0] is st and old_wave[1] == wave_key:
        env = old_wave[2]
    else:
        # Whole seconds preserve the 44.1 kHz bin phase. Keep a sub-ms tail in the last bin.
        env = np.empty(len(pcm) * 1000 // sr, np.float32)
        for ms in range(0, len(env), 2000):
            end = ms + 2000
            span = slice(ms * sr // 1000, end * sr // 1000 if end < len(env) else None)
            env[ms:end] = peaks_per_ms(mixed(span, levels, pans), sr)
        memo["wave"] = (st, wave_key, env)
    found, used = None, None
    if search is not None:
        bars, threshold, sl, fit, ref = search
        key = (tuple(sorted(sl.items())), ref)
        old = memo.get("pauses")
        if old is not None and old[0] is st and old[1] is bars and old[2] == key:
            heads, tails = old[3]
        else:
            heads, tails = backing_levels(pcm, sr, bars, ref, st, sl, job.check_cancel)
            memo["pauses"] = (st, bars, key, (heads, tails))
        fitted = zn.threshold_from_levels(heads) if fit else None
        if fitted is not None:
            threshold = float(round(fitted))
        found = zn.zones_from(zn.quiet_from_levels(heads, tails, threshold))
        used = (threshold, fit)
    return seq, len(pcm), env, found, used, memo.get("quiet", set()) if st is not None else set()


def fmt_short(t: float) -> str:
    return f"{int(t // 60)}:{t % 60:04.1f}"


def fmt_time(t: float) -> str:
    sign = "−" if t < 0 else ""
    t = abs(t)
    return f"{sign}{int(t // 60)}:{t % 60:06.3f}"


NOTES = {
    "second detector suggests another first beat at": "второй детектор предлагает другую первую долю на",
    "first beat agrees, check tempo and meter": "первая доля совпала, проверьте темп и размер",
    "second detector confirms the first beat": "второй детектор подтвердил первую долю",
    "bar length varies between downbeats": "длина такта плавает",
    "later downbeats disagree with the first one; candidate": "следующие сильные доли не сходятся с первой, кандидат",
    "no clear attack at the downbeat, using the beat grid": "на доле нет чёткой атаки, маркер стоит по сетке",
    "beat grid starts later in the song; check the downbeat marker": "сетка начинается позже, проверьте маркер «1»",
}


def translate(note: str) -> str:
    """Detector notes come in English; the Russian UI translates them."""
    if i18n.language() == "en":
        return note
    for en, ru in NOTES.items():
        note = note.replace(en, ru)
    return note.replace(" s", " с")


def reveal(path: Path) -> None:
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    elif sys.platform == "win32":
        # Full path: a bare name would also be looked up in the current folder.
        explorer = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "explorer.exe"
        subprocess.Popen([str(explorer), f"/select,{path}"])


def clip_note(clipped: int) -> str:
    return _("Клики перегружают звук в {n} сэмплах, убавьте громкость отсчёта или метронома", n=clipped) if clipped else ""


def log_path() -> Path:
    return Path(QStandardPaths.writableLocation(QStandardPaths.AppDataLocation)) / "count-in.log"


def setup_log() -> None:
    """Errors go to a log file next to the settings; a windowed Windows build has no console to show them."""
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=path, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.excepthook = lambda *exc: log.critical("unhandled error", exc_info=exc)


# --- background work ---


def _album_art(track, check_cancel):
    """Read a small thumbnail in the analysis worker, never a full image on the GUI thread."""
    index = track.info.cover_stream
    if index is None:
        return None
    try:
        # A Python-created QBuffer calls back into Python while image plugins hold
        # Qt's discovery lock. Menu icon loading on the UI thread takes the locks
        # in reverse order. QDataStream owns an entirely native read-only QBuffer.
        stream = QDataStream(QByteArray(io.cover_bytes(track.path, index, check_cancel)))
        reader = QImageReader(stream.device())
        size = reader.size()
        if size.isEmpty() or size.width() * size.height() > 25_000_000:
            return None
        if max(size.width(), size.height()) > library.COVER_LIMIT:
            reader.setScaledSize(size.scaled(library.COVER_LIMIT, library.COVER_LIMIT, Qt.KeepAspectRatio))
        image = reader.read()
        if not image.isNull():
            return image
    except Cancelled:
        raise
    except (OSError, RuntimeError, ValueError):
        log.debug("Cannot read embedded artwork", exc_info=True)
    return None


def preload_song(job, path):
    from .core import stemcache
    revision = source_revision(path)
    info = io.probe(path, check_cancel=job.check_cancel)
    if not 0 < info.duration * info.sr * info.channels * 4 <= 96 * 1024**2:
        return None
    key, keys = stemcache.source_keys(path, job.check_cancel)
    audio, info = io.decode(path, check_cancel=job.check_cancel, stereo_mix=True)
    if revision == source_revision(path):
        return path, revision, key, keys, audio, info


def _cache_analysis(track, pcm, sr, tonal):
    if track.key:
        key = track.key + ("-stereo" if track.info.source_channels else "")
        try:
            songs.save_analysis(key, sr, len(pcm), track.analysis, tonal)
        except (OSError, TypeError, ValueError):
            log.warning("analysis cache not saved", exc_info=True)


def _song_key(track, pcm, sr):
    tonal = an.detect_key(pcm, sr)
    _cache_analysis(track, pcm, sr, tonal)
    return tonal


def _source_audio(job, path, revision, preload, recent):
    """One immutable source per window. The serial analysis pool owns this cache."""
    from .core import stemcache, stems

    if recent is not None:
        identity = (path, revision, path.stat().st_ctime_ns, stemcache.PRECISION, stems.OVERLAP)
        if identity in recent:
            key, keys, pcm, info, env, ref, energy = recent[identity]
            metrics.record("reopen-hit")
            return key, keys.copy(), pcm, replace(info, tags=info.tags.copy()), env, ref, energy
        recent.clear()
    if preload and preload[:2] == (path, revision):
        key, keys, pcm, info = preload[2:]
        metrics.record("setlist-hit")
    elif revision[3] >= 8 << 20 and (os.cpu_count() or 1) > 2 and not rd._limited_dsp.get():
        # Large sources spend a second pass computing the library and stem keys.
        # Both readers share the filesystem cache and obey the same cancellation.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(1, "countin-source") as pool:
            digest = pool.submit(stemcache.source_keys, path, job.check_cancel)
            workers, budget = rd._dsp_budget(False, False)
            parallel = workers >= 5 and budget >= 384 << 20 and (os.cpu_count() or 1) >= 8
            pcm, info = io.decode(path, check_cancel=job.check_cancel, stereo_mix=True,
                                  workers=workers if parallel else 1)
            key, keys = digest.result()
    else:
        key, keys = stemcache.source_keys(path, job.check_cancel)
        pcm, info = io.decode(path, check_cancel=job.check_cancel, stereo_mix=True)
    job.check_cancel()
    env = peaks_per_ms(pcm, info.sr)
    ref = zn.level_db(pcm)
    block = max(1, info.sr // 100)
    chunks = pcm[:len(pcm) // block * block].reshape(-1, block, pcm.shape[1])
    power = np.einsum("ijk,ijk->i", chunks, chunks) / (block * pcm.shape[1])
    energy = np.r_[0.0, np.cumsum(power, dtype=float)]
    if recent is not None and not pcm.flags.writeable and pcm.nbytes <= 256 << 20:
        env.flags.writeable = energy.flags.writeable = False
        recent[identity] = key, keys.copy(), pcm, replace(info, tags=info.tags.copy()), env, ref, energy
    return key, keys, pcm, info, env, ref, energy


def _open_song_job(job, track, meter, preload, recent=None):
    result = analyze_job(job, track, meter, preload, defer_key=True, recent=recent)
    job.check_cancel()
    # Publish a complete rhythm/edit state. Only the UI sets the key after this handoff.
    pending = replace(track) if not track.error and track.tonal is None else None
    job.signals.rhythm_ready.emit(result)
    if pending is not None:
        job.check_cancel()
        try:
            return track, _song_key(pending, result[1], result[2])
        except (ValueError, RuntimeError, OSError):
            log.warning("key detection failed", exc_info=True)


def analyze_job(job: Job, track: Track, default_meter="4/4", preload=None, *, defer_key=False, recent=None):
    """Returns (track, pcm, sr, waveform peaks); the UI keeps the PCM, so the file is decoded once and never on
    the UI thread, and the waveform peaks get made here too."""
    job.report(_("Открываю: {name}", name=track.path.name))
    pcm, sr, env = None, 0, None
    try:
        before = source_revision(track.path)
        from .core import stemcache

        key, stem_keys, pcm, info, env, track.ref_db, track.energy = _source_audio(
            job, track.path, before, preload, recent)
        track.info = info
        sr = info.sr
        track.duration = len(pcm) / sr
        if before != source_revision(track.path):
            raise ValueError(_("Исходный файл изменился при открытии. Откройте песню заново."))
        track.source_revision, track.key, track.stem_keys = before, key, stem_keys
        job.check_cancel()
        job.signals.decoded.emit((track, pcm, sr, env))
        _card, art = library.read_card(track, before, key, job.check_cancel)
        if art is not None:
            job.signals.artwork.emit(track, art)
        analysis_key = track.key
        if analysis_key and info.source_channels:
            analysis_key += "-stereo"
        cached = songs.load_analysis(analysis_key, sr, len(pcm)) if analysis_key else None
        metrics.record("analysis-hit" if cached is not None else "analysis-miss")
        if cached is not None:
            track.analysis, track.tonal = cached
            checked = an.review_first(pcm, sr, track.analysis)
            if checked is not track.analysis:
                job.check_cancel()
                track.analysis = checked
                _cache_analysis(track, pcm, sr, track.tonal)
        else:
            job.report(_("Анализ: {name}", name=track.path.name))
            raw = an.detect(pcm, sr)
            job.check_cancel()
            try:
                track.analysis = an.review_first(pcm, sr, an.analyze(pcm, sr, raw))
            except an.RhythmError:
                track.analysis = an.Analysis(raw[0], raw[1], track.bpm, track.t0, 0, 0, 0, 0, manual=True)
            job.check_cancel()
            if not defer_key:
                track.tonal = _song_key(track, pcm, sr)
        job.check_cancel()
        track.bars = zn.bars_from(track.analysis.beats, track.analysis.downbeats, track.duration)

        a = track.analysis
        track.legacy_proposed = tempo.candidates(a.beats, a.downbeats, track.duration, a.first_downbeat, default_meter)
        track.proposed, track.proposed_bars = songs.proposed_grid(
            track.key, a, sr, len(pcm), default_meter, stemcache.DrumReader(stem_keys, sr, len(pcm), job.check_cancel),
            track.legacy_proposed)
        job.check_cancel()
    except Cancelled:
        raise
    except Exception as e:
        log.exception("analysis of %s failed", track.path)
        track.error = str(e)
    return track, pcm, sr, env


def warm_models():
    """Starts the separation process and loads its models there, so the first separation does not wait for
    them; on a Mac's first run it also builds the Core ML model. They stay loaded for the life of the app.
    PortAudio loads here too, so the first Play does not wait about 0.3 s for it."""
    threading.Thread(target=audio_devices.driver, name="portaudio", daemon=True).start()
    try:
        from .core import worker

        if not assets.missing("separator"):
            worker.separator().warm()
    except Exception:
        log.exception("model warm-up failed")


def zones_job(job: Job, t: Track, s: Settings, pcm: np.ndarray, sr: int, cached):
    """Separates the whole song when needed and finds the pauses. Returns (track, zones, key, (0, stems))."""
    st = cached[1] if _covers(cached, 0, len(pcm)) else _stems(job, pcm, sr, _("{name}: поиск пауз", name=t.path.name),
                                                           song=t.path, info=t.info, stem_keys=t.stem_keys)[0]
    job.report(_("Поиск пауз"))
    return t, find_zones(t, pcm, sr, st, s), zones_key(s), (0, st)


def _bars_of(zones) -> set[int]:
    return {i for z in zones or [] for i in range(z.first, z.last + 1)}


def keep(slider_value: int) -> float:
    """Linear gain a level slider leaves on its stem."""
    return 0.0 if slider_value == MUTE else 10 ** (slider_value / 20)


# --- widgets ---

class BeatStrip(QWidget):
    """Preview the timing and relative strength of count-in hits."""

    def __init__(self):
        super().__init__()
        self.levels = self.positions = ()
        self.setFixedHeight(32)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def show_beats(self, levels, positions=()):
        if self.levels != levels or self.positions != positions:
            self.levels, self.positions = levels, positions
            self.update()

    def paintEvent(self, event):
        if not self.levels:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        step = self.width() / len(self.levels)
        width = min(7, step * .62)
        painter.setBrush(accent_color(QApplication.instance()) if self.isEnabled() else self.palette().mid())
        for i, level in enumerate(self.levels):
            height = max(3., level * (self.height() - 3))
            radius = min(3., width / 2)
            x = self.positions[i] * (self.width() - 16) + 8 if self.positions else step * (i + .5)
            painter.drawRoundedRect(QRectF(x - width / 2, (self.height() - height) / 2,
                                           width, height), radius, radius)
        painter.end()


class Switch(QCheckBox):
    """A checkable, keyboard-accessible switch."""

    def __init__(self, title, checked=False):
        super().__init__(checked=checked, accessibleName=title, toolTip=title)
        from PySide6.QtCore import QVariantAnimation
        self.progress = float(checked)
        self.motion = QVariantAnimation(self, duration=115)
        self.motion.valueChanged.connect(self._slide)
        self.toggled.connect(self._animate)
        self.setFixedSize(38, 24)
        # macOS discounts native checkbox margins, but the switch paints its full rect.
        self.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        self.setCursor(Qt.PointingHandCursor)

    def _slide(self, x):
        self.progress = x
        self.update()

    def _animate(self, on):
        self.motion.stop()
        if self.isVisible():
            self.motion.setStartValue(self.progress)
            self.motion.setEndValue(float(on))
            self.motion.start()
        else:
            self._slide(float(on))

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(.45)
        accent = accent_color(QApplication.instance())
        p.setPen(QPen(accent, 1) if self.hasFocus() else Qt.NoPen)
        if self.hasFocus():
            p.drawRoundedRect(QRectF(1, 1, 36, 22), 11, 11)
        p.setPen(Qt.NoPen)
        p.setBrush(accent if self.isChecked() else QColor(130, 134, 145, 160))
        p.drawRoundedRect(QRectF(2, 2, 34, 20), 10, 10)
        p.setBrush(on_accent(QApplication.instance()) if self.isChecked() else Qt.white)
        fraction = self.progress if self.motion.state() == self.motion.State.Running else float(self.isChecked())
        p.drawEllipse(QRectF(4 + 14 * fraction, 4, 16, 16))
        p.end()


class Segmented(QWidget):
    """macOS-like segmented control."""

    changed = Signal(object)

    def __init__(self, options: list[tuple[str, object]], value=None, *, stretch=False, rounded=False):
        super().__init__()
        h = QHBoxLayout(self)
        inset = 2 if rounded else 0
        h.setContentsMargins(inset, inset, inset, inset)
        self.setAttribute(Qt.WA_StyledBackground, rounded)
        if rounded:
            self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        h.setSpacing(0)
        self.values = [v for _label, v in options]
        self.group = QButtonGroup(self)
        for i, (label, _value) in enumerate(options):
            b = QPushButton(label, checkable=True)
            b.setProperty("seg", "first" if i == 0 else "last" if i == len(options) - 1 else "mid")
            b.setFocusPolicy(Qt.TabFocus)
            self.group.addButton(b, i)
            if stretch:
                b.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            h.addWidget(b)
        if not stretch:
            h.addStretch()
        self.group.idClicked.connect(lambda i: self.changed.emit(self.values[i]))
        self.set_value(self.values[0] if value is None else value)

    def value(self):
        return self.values[self.group.checkedId()]

    def set_value(self, v):
        self.group.button(self.values.index(v)).setChecked(True)


class MetronomeVoice(Segmented):
    """Keep less common voices accessible and preserve them in saved songs."""

    QUICK = ("hihat", "stick", "cowbell")

    def __init__(self):
        super().__init__([(_(rd.VOICES[key]), key) for key in self.QUICK],
                         METRONOME_VOICE_DEFAULT, stretch=True, rounded=True)
        self.changed.connect(self.set_value)
        self.setToolTip(_("Все звуки доступны по правому щелчку"))
        for button in self.group.buttons():
            button.setToolTip(self.toolTip())
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._pick)

    def set_value(self, voice):
        if voice not in rd.VOICES:
            voice = METRONOME_VOICE_DEFAULT
        # Always keep the two common sounds. Show a restored alternative in the third slot.
        third = self.QUICK[2] if voice in self.QUICK[:2] else voice
        self.values[2] = third
        self.group.button(2).setText(_(rd.VOICES[third]))
        super().set_value(voice)

    def _pick(self, pos):
        menu = QMenu()
        voices = {menu.addAction(_(title)): key for key, title in rd.VOICES.items()}
        voice = voices.get(menu.exec(self.mapToGlobal(pos)))
        if voice and voice != self.value():
            self.set_value(voice)
            self.changed.emit(voice)


def glyph(kind: str, color: QColor, size: int = 18) -> QIcon:
    """Transport glyph on an 18-unit grid: start, prev, next, play, stop, left, right, plus, minus, close, fit."""
    dpr = 2
    pix = QPixmap(size * dpr, size * dpr)
    pix.setDevicePixelRatio(dpr)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(size / 18, size / 18)
    p.setPen(Qt.NoPen)
    p.setBrush(color)

    def tri(tip: float, base: float):
        p.drawPolygon(QPolygonF([QPointF(tip, 9), QPointF(base, 3.5), QPointF(base, 14.5)]))

    def lines(*pts):
        p.setPen(QPen(color, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        for a, b, c, d in pts:
            p.drawLine(QPointF(a, b), QPointF(c, d))

    if kind == "start":
        p.drawRoundedRect(QRectF(3, 3.5, 2.4, 11), 1, 1)
        tri(6.5, 15)
    elif kind == "prev":
        tri(1.5, 9)
        tri(9, 16.5)
    elif kind == "next":
        tri(16.5, 9)
        tri(9, 1.5)
    elif kind == "play":
        tri(15.5, 5)
    elif kind == "pause":
        for x in (4, 10.5):
            p.drawRoundedRect(QRectF(x, 3, 3.5, 12), 1, 1)
    elif kind == "record":
        p.drawEllipse(QRectF(3, 3, 12, 12))
    elif kind == "left":
        tri(4.5, 13)
    elif kind == "right":
        tri(13.5, 5)
    elif kind == "stop":
        p.drawRoundedRect(QRectF(4.5, 4.5, 9, 9), 1.5, 1.5)
    elif kind == "plus":
        lines((9, 4, 9, 14), (4, 9, 14, 9))
    elif kind == "minus":
        lines((4, 9, 14, 9))
    elif kind == "close":
        lines((5, 5, 13, 13), (13, 5, 5, 13))
    elif kind == "trash":
        lines((2.5, 4.5, 15.5, 4.5), (7, 2, 11, 2), (4, 5, 5, 16),
              (14, 5, 13, 16), (5, 16, 13, 16), (7.5, 8, 7.5, 12), (10.5, 8, 10.5, 12))
    elif kind == "clock":
        p.setBrush(Qt.NoBrush)
        lines((9, 5, 9, 9), (9, 9, 12, 10.5))
        p.drawEllipse(QRectF(2, 2, 14, 14))
    elif kind == "loop":  # two arrows chasing each other round
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(color, 1.8, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(QRectF(3, 4, 12, 10), 20 * 16, 140 * 16)
        p.drawArc(QRectF(3, 4, 12, 10), 200 * 16, 140 * 16)
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawPolygon(QPolygonF([QPointF(1.2, 6.2), QPointF(5.4, 6.2), QPointF(3.3, 9.6)]))
        p.drawPolygon(QPolygonF([QPointF(16.8, 11.8), QPointF(12.6, 11.8), QPointF(14.7, 8.4)]))
    elif kind == "folder":
        lines((2, 5, 2, 15), (2, 15, 16, 15), (16, 15, 16, 5), (16, 5, 9, 5),
              (9, 5, 7, 3), (7, 3, 2, 3), (2, 3, 2, 5), (2, 8, 16, 8))
    elif kind == "library":
        lines((2, 3, 2, 15), (6, 3, 6, 15), (10, 3, 10, 15), (13, 4, 16, 15))
    elif kind == "save":
        lines((2, 2, 13, 2), (13, 2, 16, 5), (16, 5, 16, 16), (16, 16, 2, 16),
              (2, 16, 2, 2), (5, 2, 5, 7), (5, 7, 12, 7), (12, 7, 12, 2),
              (5, 16, 5, 11), (5, 11, 13, 11), (13, 11, 13, 16))
    elif kind == "trainer":
        lines((2, 14, 7, 9), (7, 9, 10, 12), (10, 12, 16, 4), (16, 4, 11, 4), (16, 4, 16, 9))
    elif kind == "flag":
        lines((3, 16, 3, 2), (3, 2, 15, 2), (15, 2, 12, 6), (12, 6, 15, 10), (15, 10, 3, 10))
    elif kind == "fit":
        lines((2.5, 9, 15.5, 9), (2.5, 9, 5.5, 6), (2.5, 9, 5.5, 12), (15.5, 9, 12.5, 6), (15.5, 9, 12.5, 12))
    p.end()
    return QIcon(pix)


class AlbumCover(QWidget):
    def __init__(self):
        super().__init__(visible=False)
        self.setFixedSize(60, 60)
        self.icon = QIcon()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            library.paint_cover(painter, self.rect(), self.icon)


class ClickLabel(QLabel):
    clicked = Signal()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
            self.clicked.emit()


class StatusText(QLabel):
    """Keep the full message available to the transport even when only one line fits."""

    def __init__(self, *, icon=True):
        super().__init__(textFormat=Qt.PlainText)
        self.icon = icon
        self.setSizePolicy(QSizePolicy.Ignored if icon else QSizePolicy.Preferred,
                           QSizePolicy.Ignored if icon else QSizePolicy.Preferred)
        self.setMinimumWidth(1)
        self.error = False

    def setText(self, text, *, error=False):
        self.error = error
        super().setText(text)
        self.setToolTip(text)
        self.update()

    def clear(self):
        self.setText("")

    def _draw_icon(self, p):
        p.setRenderHint(QPainter.Antialiasing)
        dark = is_dark(QApplication.instance())
        warning = QColor("#ff928e" if dark else "#af2932")
        p.setPen(QPen(warning if self.error else QColor("#72bcff" if dark else "#0769cf"), 1.4))
        cy = self.height() / 2
        p.drawEllipse(QPointF(8, cy), 6.5, 6.5)
        p.drawLine(QLineF(8, cy-3, 8, cy+1) if self.error else QLineF(8, cy-1, 8, cy+3))
        p.drawPoint(QPointF(8, cy+3 if self.error else cy-3))
        p.setPen(warning if self.error else self.palette().windowText().color())

    def paintEvent(self, event):
        text = self.text().strip()
        if not text:
            return
        p = QPainter(self)
        p.setPen(self.palette().windowText().color())
        area = self.rect()
        if self.icon:
            self._draw_icon(p)
            area.adjust(24, 0, 0, 0)
        line, more, _rest = text.partition("\n")
        message = self.fontMetrics().elidedText(line.rstrip() + ("…" if more else ""), Qt.ElideRight, area.width())
        p.drawText(area, Qt.AlignVCenter | Qt.AlignLeft | Qt.TextSingleLine, message)


class LeadStatus(ClickLabel):
    """Keep the preferred width independent of which caption currently fits."""

    def __init__(self):
        super().__init__(_("(эксперимент)"), objectName="leadStatus")
        self.full = self.text()
        self.short = _("(эксп.)")
        self.setAccessibleName(self.full)

    def sizeHint(self):
        return self.fontMetrics().size(Qt.TextSingleLine, self.full)

    def minimumSizeHint(self):
        return self.fontMetrics().size(Qt.TextSingleLine, self.short)

    def resizeEvent(self, event):
        self.setText(self.full if event.size().width() >= self.sizeHint().width() else self.short)
        super().resizeEvent(event)


def add_buttons(h: QHBoxLayout, dialog: QDialog, ok: QPushButton) -> QPushButton:
    close = studio.close_button(dialog)
    h.insertWidget(0, close)
    h.addWidget(ok)
    return close


def keys(text: str) -> str:
    """Mac key symbols in a line of text, spelled the Windows way off a Mac."""
    if sys.platform == "darwin":
        return text
    for mac, win in (("⌘", "Ctrl+"), ("⌥", "Alt"), ("⇧", "Shift")):
        text = text.replace(mac, win)
    return text


class GlyphButton(QPushButton):
    """Centre on the actual button rect, independent of native push-button label offsets."""

    def paintEvent(self, event):
        icon = self.icon()
        if icon.isNull():
            super().paintEvent(event)
            return
        from PySide6.QtWidgets import QStyleOptionButton
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.icon = QIcon()
        p = QPainter(self)
        self.style().drawControl(QStyle.CE_PushButton, option, p, self)
        rect = QRect(QPoint(), self.iconSize())
        rect.moveCenter(self.rect().center())
        icon.paint(p, rect, Qt.AlignCenter, QIcon.Normal if self.isEnabled() else QIcon.Disabled)
        p.end()


def glyph_button(kind: str, tip: str, slot, name: str = "tbtn", color: QColor | None = None, size: int = 18) -> QPushButton:
    b = GlyphButton(objectName=name, clicked=slot, toolTip=tip, accessibleName=tip)
    b.setIcon(glyph(kind, color or QApplication.palette().text().color(), size))
    if color is None:
        b.setProperty("glyph", kind)  # redrawn in the new text colour when the appearance changes
    b.setIconSize(QSize(size, size))
    b.setFocusPolicy(Qt.TabFocus)
    b.setCursor(Qt.PointingHandCursor)
    return b


class Ring(QWidget):
    """Progress ring with the percent inside; without a value an arc turns to show the app is working."""

    def __init__(self, size: int):
        super().__init__()
        self.setFixedSize(size, size)
        self.frac: float | None = None
        self.angle = 0
        self.timer = QTimer(self, interval=40, timeout=self._turn)

    def set(self, frac: float | None):
        self.frac = frac
        self.timer.start() if frac is None else self.timer.stop()
        self.update()

    def _turn(self):
        self.angle = (self.angle - 12) % 360
        self.update()

    def hideEvent(self, e):
        self.timer.stop()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        s = self.width()
        pen = max(s / 9, 2.5)
        box = QRectF(pen / 2, pen / 2, s - pen, s - pen)
        p.setPen(QPen(QColor(127, 127, 127, 60), pen))
        p.drawEllipse(box)
        p.setPen(QPen(accent_color(QApplication.instance()), pen, Qt.SolidLine, Qt.RoundCap))
        if self.frac is None:
            p.drawArc(box, (90 + self.angle) * 16, -90 * 16)
            return
        p.drawArc(box, 90 * 16, -int(self.frac * 360 * 16))
        if s >= 48:
            f = QFont(self.font())
            f.setBold(True)
            f.setPixelSize(int(s * 0.27))
            p.setFont(f)
            p.setPen(self.palette().text().color())
            p.drawText(self.rect(), Qt.AlignCenter, f"{self.frac:.0%}")


class BusyCard(QFrame):
    """Large progress card in the centre of the waveform: what runs, why, how long, a music line. Clicks pass
    through it, so the waveform underneath stays editable."""

    def __init__(self):
        super().__init__(objectName="busyCard")
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFixedWidth(600)
        h = QHBoxLayout(self)
        h.setContentsMargins(26, 20, 26, 20)
        h.setSpacing(22)
        self.ring = Ring(76)
        h.addWidget(self.ring, 0, Qt.AlignVCenter)
        v = QVBoxLayout()
        v.setSpacing(5)
        align = Qt.AlignLeft
        self.title = QLabel(objectName="busyTitle", alignment=align)
        self.why = QLabel(objectName="busyWhy", alignment=align, wordWrap=True)
        self.eta = QLabel(objectName="busyEta", alignment=align)
        self.phrase = QLabel(objectName="progPhrase", alignment=align, wordWrap=True)
        self.wait = QLabel(objectName="sepWait", alignment=align, wordWrap=True)
        self.wait.hide()
        for w in (self.title, self.why, self.eta, self.wait, self.phrase):
            v.addWidget(w)
        h.addLayout(v, 1)
        shadow = QGraphicsDropShadowEffect(self, blurRadius=48, color=QColor(0, 0, 0, 70))
        shadow.setOffset(0, 12)
        self.setGraphicsEffect(shadow)
        self.hide()

    def set(self, title: str, why: str, frac: float | None, eta: str):
        self.title.setText(title)
        self.why.setText(why)
        self.ring.set(frac)
        self.eta.setText(eta)
        self.eta.setVisible(bool(self.eta.text()))


class BusyPill(QFrame):
    """The progress card folded into a capsule at the bottom of the waveform; a click unfolds it."""

    clicked = Signal()

    def __init__(self):
        super().__init__(objectName="busyPill")
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(38)
        h = QHBoxLayout(self)
        h.setContentsMargins(10, 0, 16, 0)
        h.setSpacing(9)
        self.ring = Ring(22)
        self.text = QLabel(objectName="pillText")
        self.note = QLabel(objectName="pillNote")  # what waits for the separation, in orange
        self.note.hide()
        h.addWidget(self.ring)
        h.addWidget(self.text)
        h.addWidget(self.note)
        shadow = QGraphicsDropShadowEffect(self, blurRadius=24, color=QColor(0, 0, 0, 60))
        shadow.setOffset(0, 5)
        self.setGraphicsEffect(shadow)
        self.hide()

    def mousePressEvent(self, _e):
        self.clicked.emit()


def tip_badge(kind: str, size: int = 28) -> QPixmap:
    """An orange round badge: a light bulb for a tip about the app, a note for a music line."""
    dpr = 2.0
    pix = QPixmap(int(size * dpr), int(size * dpr))
    pix.setDevicePixelRatio(dpr)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(ORANGE)
    p.drawEllipse(QRectF(0, 0, size, size))
    white = QColor(255, 255, 255)
    c = size / 2
    if kind == "tip":
        p.setBrush(white)
        p.drawEllipse(QPointF(c, c - size * 0.08), size * 0.21, size * 0.21)  # the bulb
        p.drawRoundedRect(QRectF(c - size * 0.11, c + size * 0.06, size * 0.22, size * 0.13), 1.5, 1.5)  # its neck
        p.drawRoundedRect(QRectF(c - size * 0.08, c + size * 0.22, size * 0.16, size * 0.06), 1.5, 1.5)  # the cap
    else:
        p.setPen(white)
        f = QFont()
        f.setPixelSize(int(size * 0.62))
        f.setBold(True)
        p.setFont(f)
        p.drawText(QRectF(0, -size * 0.02, size, size), Qt.AlignCenter, "♪")
    p.end()
    return pix


class TipCard(QFrame):
    """A tip about the app, or now and then a music line, shown over the waveform next to the progress
    capsule. An orange badge tells them apart. Clicks pass through it."""

    def __init__(self):
        super().__init__(objectName="tipCard")
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        h = QHBoxLayout(self)
        h.setContentsMargins(12, 10, 14, 10)
        h.setSpacing(10)
        self.badge = QLabel(fixedSize=QSize(28, 28))
        self.text = QLabel(objectName="tipText", wordWrap=True)
        h.addWidget(self.badge, 0, Qt.AlignTop)
        h.addWidget(self.text, 1)
        self.badges = {k: tip_badge(k) for k in ("tip", "music")}
        self.hide()

    def set(self, text: str, tip: bool):
        self.badge.setPixmap(self.badges["tip" if tip else "music"])
        self.text.setText(text.removeprefix("♪").strip())
        self.layout().invalidate()

    def fit_height(self, width, available):
        """Leave the type size alone when a short waveform needs tighter padding."""
        self.ensurePolished()
        pad = 4 if available < 150 else 10
        self.layout().setContentsMargins(12, pad, 14, pad)
        return self.heightForWidth(width)


def card(title: str, *buttons: QWidget) -> tuple[QFrame, QGridLayout]:
    """A titled card; buttons sit at the right end of the title row."""
    f = QFrame(objectName="card")
    v = QVBoxLayout(f)
    v.setContentsMargins(14, 12, 14, 14)
    v.setSpacing(10)
    head = QHBoxLayout()
    head.addWidget(QLabel(title, objectName="cardTitle"))
    head.addStretch()
    for b in buttons:
        head.addWidget(b, 0, Qt.AlignVCenter)
    v.addLayout(head)
    g = QGridLayout()
    g.setHorizontalSpacing(10)
    g.setVerticalSpacing(9)
    g.setColumnStretch(1, 1)
    v.addLayout(g)
    v.addStretch()
    return f, g


class MixButton(QPushButton):
    shifted = Signal()

    def nextCheckState(self):
        if QApplication.keyboardModifiers() & Qt.ShiftModifier:
            self.shifted.emit()
        else:
            super().nextCheckState()


class MuteButton(QPushButton):
    """Mute the channel and restore its last gain when unmuted."""

    def __init__(self, slider: QSlider, tip: str):
        super().__init__("M", objectName="mute", checkable=True, toolTip=tip, accessibleName=tip, focusPolicy=Qt.TabFocus)
        self.setFixedSize(32, 32)
        self.slider = slider
        self.level = slider.value() if slider.value() != slider.minimum() else (80 if slider.minimum() == 0 else 0)
        self.setChecked(slider.value() == slider.minimum())
        self.toggled.connect(self._toggle)
        slider.valueChanged.connect(self._sync)

    def _toggle(self, on: bool):
        if on:
            self.slider.setValue(self.slider.minimum())
        elif self.slider.value() == self.slider.minimum():
            self.slider.setValue(self.level)

    def _sync(self, v: int):
        if v != self.slider.minimum():
            self.level = v
        self.setChecked(v == self.slider.minimum())


def part_icon(kind: str, color: QColor, size: int = 16) -> QPixmap:
    """Small part or speaker glyph (guitar, mic, bass, drums, piano, speaker), drawn so it follows the theme colour."""
    dpr = 2
    pix = QPixmap(size * dpr, size * dpr)
    pix.setDevicePixelRatio(dpr)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(color)
    s = size / 16
    if kind == "click":
        p.scale(s, s)
        p.setPen(QPen(color, 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        p.drawPolyline(QPolygonF([QPointF(x, y) for x, y in ((10, 5), (9, 2), (7, 2), (3, 14), (13, 14), (12, 10))]))
        p.drawLine(8, 11, 14, 3)
        p.drawLine(11, 5, 13, 7)
    elif kind == "save":  # floppy disk
        p.drawRoundedRect(QRectF(2 * s, 2 * s, 12 * s, 12 * s), 1.6 * s, 1.6 * s)
        p.setCompositionMode(QPainter.CompositionMode_Clear)
        p.drawRect(QRectF(4.5 * s, 2 * s, 6.5 * s, 4 * s))  # shutter opening
        p.drawRoundedRect(QRectF(4 * s, 8.5 * s, 8 * s, 4 * s), 0.8 * s, 0.8 * s)  # label
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        p.drawRect(QRectF(8.6 * s, 2.6 * s, 1.6 * s, 2.6 * s))  # shutter slot
    elif kind == "reset":  # undo: an arc running counter-clockwise, its arrowhead at the upper left pointing left
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(color, 1.6 * s, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(QRectF(3 * s, 3 * s, 10 * s, 10 * s), 135 * 16, -300 * 16)  # from upper left, clockwise round
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawPolygon(QPolygonF([QPointF(1.6 * s, 2.6 * s), QPointF(6.6 * s, 3.4 * s), QPointF(3.0 * s, 7.6 * s)]))
    elif kind == "threshold":  # bars of a level meter cut by a dashed line
        for x, hgt in ((2, 6), (5.5, 11), (9, 4), (12.5, 8)):
            p.drawRoundedRect(QRectF(x * s, (15 - hgt) * s, 2.2 * s, hgt * s), 0.6 * s, 0.6 * s)
        p.setPen(QPen(color, 1.2 * s, Qt.DashLine))
        p.drawLine(QPointF(0.5 * s, 7.5 * s), QPointF(15.5 * s, 7.5 * s))
    elif kind == "file":  # document with a folded corner and a note
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(color, 1.2 * s, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPolygon(QPolygonF([QPointF(3.5 * s, 1.5 * s), QPointF(9.5 * s, 1.5 * s), QPointF(12.5 * s, 4.5 * s),
                                 QPointF(12.5 * s, 14.5 * s), QPointF(3.5 * s, 14.5 * s)]))
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawEllipse(QPointF(6.8 * s, 11.2 * s), 1.4 * s, 1.1 * s)  # note head
        p.drawRect(QRectF(7.6 * s, 6 * s, 0.9 * s, 5.2 * s))  # stem
    elif kind == "tracks":  # three clips on their lanes
        for x, y, w in ((1.5, 2.5, 9), (4.5, 6.6, 10), (2.5, 10.7, 7)):
            p.drawRoundedRect(QRectF(x * s, y * s, w * s, 2.8 * s), 1.2 * s, 1.2 * s)
    elif kind in ("speaker", "muted"):
        p.drawPolygon(QPolygonF([QPointF(1.5 * s, 6 * s), QPointF(4.5 * s, 6 * s), QPointF(8.5 * s, 2.5 * s),
                                 QPointF(8.5 * s, 13.5 * s), QPointF(4.5 * s, 10 * s), QPointF(1.5 * s, 10 * s)]))
        p.setBrush(Qt.NoBrush)
        if kind == "muted":  # a red cross where the sound waves were
            p.setPen(QPen(QColor(235, 64, 52), 1.6 * s, Qt.SolidLine, Qt.RoundCap))
            p.drawLine(QPointF(10.5 * s, 5.5 * s), QPointF(15 * s, 10.5 * s))
            p.drawLine(QPointF(10.5 * s, 10.5 * s), QPointF(15 * s, 5.5 * s))
        else:
            p.setPen(QPen(color, 1.3 * s, Qt.SolidLine, Qt.RoundCap))
            for r in (3.5, 6):
                p.drawArc(QRectF(8.5 * s - r * s, 8 * s - r * s, 2 * r * s, 2 * r * s), -50 * 16, 100 * 16)
    elif kind == "bass":
        p.save()
        p.translate(8 * s, 8 * s)
        p.rotate(45)
        p.drawRoundedRect(QRectF(-0.7 * s, -8.4 * s, 1.4 * s, 10 * s), 0.5 * s, 0.5 * s)  # long neck
        p.drawRoundedRect(QRectF(-1.4 * s, -8.8 * s, 2.8 * s, 2.2 * s), 0.7 * s, 0.7 * s)  # head
        p.drawEllipse(QPointF(0, 3.2 * s), 2.6 * s, 2.4 * s)
        p.drawEllipse(QPointF(0, 5.4 * s), 3.2 * s, 2.6 * s)
        p.restore()
    elif kind == "drums":
        p.drawEllipse(QRectF(2 * s, 5 * s, 12 * s, 4 * s))  # head
        p.drawRect(QRectF(2 * s, 7 * s, 12 * s, 5 * s))  # shell
        p.drawEllipse(QRectF(2 * s, 10 * s, 12 * s, 4 * s))
        p.setPen(QPen(color, 1.3 * s, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(4 * s, 1.5 * s), QPointF(8 * s, 6 * s))  # sticks
        p.drawLine(QPointF(12 * s, 1.5 * s), QPointF(8 * s, 6 * s))
    elif kind == "piano":
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(color, 1.2 * s))
        p.drawRoundedRect(QRectF(1.5 * s, 3 * s, 13 * s, 10 * s), 1.2 * s, 1.2 * s)
        for x in (5.8, 10.2):
            p.drawLine(QPointF(x * s, 9 * s), QPointF(x * s, 13 * s))
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        for x in (4.4, 8.8, 13.2):
            p.drawRect(QRectF((x - 1.1) * s, 3 * s, 2.2 * s, 6 * s))  # black keys
    elif kind == "guitar":
        p.save()
        p.translate(8 * s, 8 * s)
        p.rotate(45)
        p.drawRoundedRect(QRectF(-0.9 * s, -8 * s, 1.8 * s, 9 * s), 0.6 * s, 0.6 * s)  # neck
        p.drawRoundedRect(QRectF(-1.6 * s, -8.6 * s, 3.2 * s, 2.4 * s), 0.8 * s, 0.8 * s)  # head
        p.drawEllipse(QPointF(0, 1.4 * s), 3.2 * s, 2.8 * s)  # upper bout
        p.drawEllipse(QPointF(0, 4.6 * s), 4.0 * s, 3.4 * s)  # lower bout
        p.setBrush(QColor(0, 0, 0, 0))
        p.setCompositionMode(QPainter.CompositionMode_Clear)
        p.drawEllipse(QPointF(0, 2.8 * s), 1.1 * s, 1.1 * s)  # sound hole
        p.restore()
    else:
        p.drawRoundedRect(QRectF(5.5 * s, 1 * s, 5 * s, 8.5 * s), 2.5 * s, 2.5 * s)  # capsule
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(color, 1.4 * s, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(QRectF(3.5 * s, 3.5 * s, 9 * s, 8.5 * s), 180 * 16, 180 * 16)  # holder
        p.drawLine(QPointF(8 * s, 12 * s), QPointF(8 * s, 14.6 * s))  # stem
        p.drawLine(QPointF(5.5 * s, 14.6 * s), QPointF(10.5 * s, 14.6 * s))  # base
    p.end()
    return pix


def icon_label(kind: str, text: str) -> QWidget:
    w = QWidget(accessibleName=text)
    h = QHBoxLayout(w)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(6)
    icon = QLabel()
    icon.setPixmap(part_icon(kind, QColor(127, 127, 127)))
    h.addWidget(icon, 0, Qt.AlignVCenter)
    h.addWidget(QLabel(text, objectName="field"), 0, Qt.AlignVCenter)
    h.addStretch()  # icon and text stay together at the left edge
    return w


def row(grid: QGridLayout, label, *widgets) -> None:
    """A label (text or a widget) and the controls after it."""
    r = grid.rowCount()
    grid.addWidget(label if isinstance(label, QWidget) else QLabel(label, objectName="field"), r, 0)
    h = QHBoxLayout()
    h.setSpacing(6)
    name = label if isinstance(label, str) else label.toolTip() or label.accessibleName()
    for w in widgets:
        if name and not w.accessibleName() and not isinstance(w, QLabel):
            w.setAccessibleName(name)  # screen readers name the control after its row
        h.addWidget(w)
    h.addStretch()
    grid.addLayout(h, r, 1)


def stack(grid: QGridLayout, label: str, *widgets) -> None:
    """A label above its controls, for a narrow card."""
    grid.addWidget(QLabel(label, objectName="field"), grid.rowCount(), 0)
    h = QHBoxLayout()
    h.setSpacing(6)
    for w in widgets:
        h.addWidget(w)
    h.addStretch()
    grid.addLayout(h, grid.rowCount(), 0)


# --- preferences ---

OUT_DIR, OUT_GROUP = "output/dir", "output/group"
OUT_REVEAL = "output/reveal"
FILL_KEY = "fill/enabled"
UPDATE_CHANNEL_KEY = "updates/channel"
FILL_BUILD_KEY = "defaults/pause_buildup"  # old fill/buildup also stored incidental UI state


def default_pause_build():
    st = QSettings()
    if st.contains(FILL_BUILD_KEY):
        return pref_bool(FILL_BUILD_KEY, False)
    # Only Save as default wrote defaults/style together with the legacy flag.
    return st.contains("defaults/style") and pref_bool("fill/buildup", False)


PREROLL_KEY = "click/preroll"
GEOMETRY_KEY = "window/geometry"
SCALE_KEY = "editor/scale"
SCALE_OFFER_KEY = "editor/scaleOffered"
SCALES = (80, 90, 100, 110, 125)
EDITOR_SPLIT_KEY = "window/compactWaveSplit"
RESOURCE_MODE_KEY = "playback/conserveResources"
RECENT_KEY = "recent/files"
BOOST = 6  # dB a part slider goes above the mix
TRAINER_LAPS = 2  # loop passes before the speed trainer adds 5%
OUTPUT_VOLUME_KEY = "playback/volume"
DEFAULTS = "defaults/"  # prefix for the settings saved with "Save as default"
THRESHOLD_KEY = "fill/threshold"
LEGACY_VOLUME_AUTO_KEY = "clicks/auto_volume"
COUNT_VOLUME_KEY = "count_in_volume"
OUT_LEVELS = {"output/artist": "Исполнитель", "output/year": "Год", "output/album": "Альбом"}


def output_volume() -> float:
    """Speaker level for previews, 0..1, remembered between runs."""
    return int(QSettings().value(OUTPUT_VOLUME_KEY, 80)) / 100


def click_voice_picker(default: str) -> QComboBox:
    combo = QComboBox()
    for key, title in rd.VOICES.items():
        combo.addItem(_(title), key)
    combo.setCurrentIndex(combo.findData(default))
    return combo


def count_volume(stored, legacy=0) -> int:
    """Ignore the legacy level when the old Auto mode could have set it."""
    if stored is None:
        stored = 0 if pref_bool(LEGACY_VOLUME_AUTO_KEY, True) else legacy
    try:
        return int(stored)
    except (TypeError, ValueError):
        return 0


def output_prefs() -> tuple[Path | None, tuple[bool, bool, bool] | None]:
    """(root folder or None for next to the source, (artist, year, album) grouping or None)."""
    root = QSettings().value(OUT_DIR, "") or None
    if not root:
        return None, None
    group = tuple(pref_bool(k, True) for k in OUT_LEVELS) if pref_bool(OUT_GROUP, False) else None
    return Path(root), group


def run_dialog(dialog):
    """Dispose parent-owned dialogs once the caller has read the result."""
    try:
        return dialog.exec()
    finally:
        dialog.deleteLater()


class ScaleDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent, windowTitle=_("Масштаб интерфейса"))
        self.restart = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(16)
        layout.addWidget(QLabel(_("Рекомендуем 90%, чтобы все панели поместились на экране."), wordWrap=True))
        presets = QFrame(objectName="presets")
        row = QHBoxLayout(presets)
        row.setContentsMargins(3, 3, 3, 3)
        row.setSpacing(2)
        self.choices = QButtonGroup(self)
        for pct in SCALES:
            if pct > 100:
                continue
            button = QPushButton(f"{pct}%", objectName="percent", checkable=True, autoDefault=False)
            button.setChecked(pct == 90)
            button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            row.addWidget(button)
            self.choices.addButton(button, pct)
        presets.setStyleSheet("QPushButton#percent { min-height:40px; border-radius:20px; font-size:17px; }")
        layout.addWidget(presets)
        layout.addWidget(QLabel(_("Позже масштаб можно изменить в «Настройки → Интерфейс → Масштаб после перезапуска»."),
                                wordWrap=True, objectName="field"))
        actions = QHBoxLayout()
        self.later = QPushButton(_("При следующем запуске"), objectName="scaleLater", autoDefault=False, clicked=self.accept)
        self.apply = QPushButton(objectName="scaleApply", default=True, clicked=self.apply_now)
        self.setStyleSheet("""
            QPushButton#scaleApply, QPushButton#scaleLater { min-height:34px; border-radius:17px; padding:0 14px;
                font-size:13px; font-weight:600; background:rgba(127,127,127,.13); }
            QPushButton#scaleApply { background:#0862da; color:white; }
            QPushButton#scaleApply:hover { background:#1357b6; }
            QPushButton#scaleLater:hover { background:rgba(127,127,127,.22); }
        """)
        actions.addWidget(studio.close_button(self))
        actions.addStretch()
        actions.addWidget(self.later)
        actions.addWidget(self.apply)
        layout.addLayout(actions)
        self.choices.idClicked.connect(self.update_actions)
        self.update_actions()
        self.resize(max(470, self.minimumSizeHint().width()), self.sizeHint().height())

    def update_actions(self):
        changed = self.choices.checkedId() != 100
        self.later.setVisible(changed)
        self.apply.setText(_("Применить и перезапустить") if changed else _("Оставить 100%"))

    def apply_now(self):
        self.restart = self.choices.checkedId() != 100
        self.accept()


def offer_scale(window, settings, area, files):
    # QScreen already expresses the available desktop in system-scaled logical pixels.
    if (area.height() > 1080 or settings.contains(SCALE_KEY) or settings.value(SCALE_OFFER_KEY, False, type=bool)
            or "QT_SCALE_FACTOR" in os.environ or os.environ.get("COUNTIN_SMOKE") or window.current is not None):
        return False
    dialog = ScaleDialog(window)
    accepted = run_dialog(dialog) == QDialog.Accepted
    settings.setValue(SCALE_OFFER_KEY, True)
    if accepted:
        settings.setValue(SCALE_KEY, str(dialog.choices.checkedId()))
    settings.sync()
    if not accepted or not dialog.restart or window.current is not None:
        return False
    if settings.status() != QSettings.NoError:
        QMessageBox.warning(window, _("Масштаб интерфейса"), _("Не удалось сохранить масштаб."))
        return False
    # Qt reads the scale once, before the first application window exists.
    command = [sys.executable]
    if not getattr(sys, "frozen", False):
        command += ["-m", "countin.gui"]
    try:
        subprocess.Popen([*command, *map(str, files)], env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"})
    except OSError:
        QMessageBox.warning(window, _("Масштаб интерфейса"), _("Масштаб сохранён. Перезапусти программу вручную."))
        return False
    return True


class AssetsDialog(QDialog):
    """First run without the models: download them once, or take them from a folder (a flash drive, a backup).
    App updates no longer carry them, so they stay small."""

    def __init__(self, parent, group):
        super().__init__(parent)
        self.group = group
        self.setWindowTitle(_("Модели для Count-In"))
        self.setMinimumWidth(560)
        v = QVBoxLayout(self)
        v.setSpacing(12)
        v.addWidget(QLabel(_("Нужно скачать модели"), objectName="progTitle"))
        mb = assets.missing_bytes(group) / 1e6
        explanation = (_("Для анализа темпа нужно скачать {mb:.0f} МБ. Модели разделения понадобятся только при локальной обработке.", mb=mb)
                       if group == "analysis" else _("Для разделения на этом компьютере нужно скачать {mb:.0f} МБ.", mb=mb))
        if group == "analysis" and assets.missing(group) == [assets.REVIEW]:
            explanation = _("Вторая модель проверяет спорную первую долю. Можно скачать {mb:.0f} МБ или продолжить без неё.", mb=mb)
        text = QLabel(explanation, wordWrap=True, objectName="progWhy")
        v.addWidget(text)
        text.ensurePolished()
        text.setMinimumHeight(text.heightForWidth(self.minimumWidth() - v.contentsMargins().left()
                                                  - v.contentsMargins().right()))
        self.bar = QProgressBar(textVisible=False, fixedHeight=8)
        self.bar.hide()
        self.note = QLabel(objectName="field")
        v.addWidget(self.bar)
        v.addWidget(self.note)
        h = QHBoxLayout()
        self.later_b = studio.close_button(self)
        self.folder_b = QPushButton(_("Указать папку…"), objectName="tool", clicked=self._folder)
        self.get_b = QPushButton(_("Скачать"), objectName="primary", clicked=self._download)
        h.addWidget(self.later_b)
        h.addStretch()
        h.addWidget(self.folder_b)
        h.addWidget(self.get_b)
        v.addLayout(h)
        self.pool = QThreadPool()
        self.job = None

    def _start(self, fn, *args):
        self.bar.show()
        self.bar.setRange(0, 0)
        for b in (self.folder_b, self.get_b):
            b.setEnabled(False)
        self.later_b.setText(_("Отмена"))
        self.job = Job(fn, *args)
        self.job.signals.progress.connect(self._progress)
        self.job.signals.done.connect(lambda _r: self.accept())
        self.job.signals.failed.connect(self._failed)
        self.job.signals.cancelled.connect(self.reject)
        self.pool.start(self.job)

    def _progress(self, text, done, total):
        if total:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(done / total * 1000))
        self.note.setText(text)

    def _failed(self, msg):
        self.note.setText(_("Не получилось: {e}", e=msg))
        for b in (self.folder_b, self.get_b):
            b.setEnabled(True)
        self.later_b.setText(_("Закрыть"))

    def _download(self):
        def run(job):
            start = time.monotonic()

            def progress(d, n):
                text = _("Скачано {d:.0f} из {n:.0f} МБ", d=d / 1e6, n=n / 1e6)
                elapsed = time.monotonic() - start
                if elapsed > 2 and d:  # the first seconds give no steady speed
                    speed = d / elapsed
                    left = (n - d) / speed
                    text += " · " + _("{v} МБ/с", v=QLocale().toString(speed / 1e6, "f", 1))
                    text += " · " + _("осталось ~{m}:{s:02d}", m=int(left // 60), s=int(left % 60))
                job.report(text, d, n)

            assets.download(progress, job.cancelled.is_set, self.group)
        self._start(run)

    def _folder(self):
        d = QFileDialog.getExistingDirectory(self, _("Папка с моделями"))
        if not d:
            return
        folder = Path(d)
        if (folder / "assets").is_dir() and not assets.has_all(folder):
            folder = folder / "assets"
        if not any((folder / n).exists() for n in assets.FILES):
            self.note.setText(_("В этой папке нет моделей Count-In"))
            return

        def run(job):
            assets.copy_from(folder, lambda d, n: job.report(_("Скопировано {d:.0f} из {n:.0f} МБ", d=d / 1e6, n=n / 1e6), d, n), self.group)
        self._start(run)

    def reject(self):
        if self.job and not self.job.cancelled.is_set() and self.pool.activeThreadCount():
            self.job.cancelled.set()
            return
        super().reject()


def ensure_assets(parent, group="analysis") -> bool:
    """True when the models are in place, after asking for them if needed."""
    todo = assets.missing(group)
    if not todo:
        return True
    # Offer the optional model only once per session. Offline users can still open songs.
    if group == "analysis":
        if todo == [assets.REVIEW] and getattr(parent, "_offered_review", False):
            return True
        parent._offered_review = True
    run_dialog(AssetsDialog(parent, group))
    return not set(assets.missing(group)).difference({assets.REVIEW})


class TapDialog(QDialog):
    """Tap tempo over the playing song: Space taps, and once the taps stop the song carries on with a click
    at the tapped tempo and phase. Closing stops it; Apply keeps the tempo."""

    def __init__(self, parent, pcm: np.ndarray, sr: int, start: float, end: float, bpm: float, speed: float,
                 prepared: np.ndarray | None = None):
        super().__init__(parent)
        self.setWindowTitle(_("Темп на слух"))
        self.setMinimumWidth(460)
        source = pcm[round(start * sr):round(end * sr)]
        self.pcm = prepared if prepared is not None else rd.stretch(source, sr, speed) if speed != 1 else source
        self.sr, self.bpm, self.speed = sr, bpm, speed
        self.taps: list[float] = []  # unwrapped elapsed playback time, including completed laps
        self.valid = False
        self.clicking = False
        self.player = Player()
        self.player.low_latency = True
        self.player.volume = output_volume()
        self.hit = rd.load_samples(sr)[1]
        self.wall0 = time.monotonic()

        v = QVBoxLayout(self)
        v.setSpacing(14)
        self.value = QLabel(f"{bpm:.1f}", alignment=Qt.AlignCenter)
        f = self.value.font()
        f.setPointSizeF(f.pointSizeF() * 4.5)
        f.setBold(True)
        self.value.setFont(f)
        self.half_b = QPushButton("÷2", objectName="tapPad", focusPolicy=Qt.TabFocus, autoDefault=False,
                                  toolTip=_("Уменьшить темп вдвое"), clicked=lambda: self._scale_bpm(.5))
        self.double_b = QPushButton("×2", objectName="tapPad", focusPolicy=Qt.TabFocus, autoDefault=False,
                                    toolTip=_("Удвоить темп"), clicked=lambda: self._scale_bpm(2))
        bpm_row = QHBoxLayout()
        bpm_row.addStretch()
        bpm_row.addWidget(self.half_b)
        bpm_row.addWidget(self.value)
        bpm_row.addWidget(self.double_b)
        bpm_row.addStretch()
        v.addLayout(bpm_row)
        v.addWidget(QLabel(_("Исходный BPM · {a}–{b} · {speed}%", a=fmt_short(start), b=fmt_short(end),
                             speed=round(100 * speed)), objectName="field", alignment=Qt.AlignCenter))
        self.hint = QLabel(objectName="subtitle", alignment=Qt.AlignCenter, wordWrap=True)
        v.addWidget(self.hint)
        h = QHBoxLayout()
        h.addStretch()
        self.apply_b = QPushButton(_("Применить"), objectName="primary", clicked=self.accept,
                                   focusPolicy=Qt.TabFocus, autoDefault=False)
        close = add_buttons(h, self, self.apply_b)
        close.setFocusPolicy(Qt.TabFocus)
        for button in (self.half_b, self.double_b, close, self.apply_b):
            button.installEventFilter(self)
        self._set_measurement(None)
        v.addLayout(h)
        self._show_hint()

        self.timer = QTimer(self, interval=100, timeout=self._check)
        self.timer.start()
        self.player.loop = (0, len(self.pcm))
        try:
            self.player.play(self.pcm, {}, self.sr)
        except Exception as e:  # no output device
            self.hint.setText(_("Не удалось воспроизвести: {e}", e=e))
        self.wall0 = time.monotonic()

    def _now(self) -> float:
        """Estimate when the listener heard the tap using a monotonic clock and the output latency."""
        lag = self.player.stream.latency if self.player.stream else 0.0
        return max(0.0, time.monotonic() - self.wall0 - lag)

    def _show_hint(self):
        self.hint.setText(_("Стучите пробелом в такт, клик с вашим темпом пойдёт сам") if not self.clicking
                          else _("Играет клик с настуканным темпом. Пробел, чтобы настучать заново"))

    def _set_measurement(self, bpm: float | None):
        self.valid = bpm is not None
        if bpm is not None:
            self.bpm = bpm
            self.value.setText(f"{bpm:.1f}")
        self.apply_b.setEnabled(self.valid)
        self.half_b.setEnabled(self.valid and self.bpm >= 60)
        self.double_b.setEnabled(self.valid and self.bpm <= 160)

    def _scale_bpm(self, factor: float):
        self._set_measurement(self.bpm * factor)
        period = 60 * self.sr / (self.bpm * self.speed)
        anchor = self.taps[-1] * self.sr
        cursor = max(self.player.frames_played, self._now() * self.sr)
        first = anchor + max(0, math.ceil((cursor - anchor) / period)) * period
        self.player.periodic = (first, period, self.hit)
        self.clicking = True
        self._show_hint()

    def keyPressEvent(self, e):
        if e.key() != Qt.Key_Space:
            return super().keyPressEvent(e)
        e.accept()
        if e.isAutoRepeat():
            return
        now = self._now()
        if self.clicking or (self.taps and now - self.taps[-1] > max(2.5, 2.5 * 60 / (self.bpm * self.speed))):
            self.taps = []
            self.clicking = False
        self.player.periodic = None
        self.taps = (self.taps + [now])[-12:]
        self._set_measurement(tempo.tapped_bpm(self.taps, self.speed))
        if self.valid:
            period = 60 * self.sr / (self.bpm * self.speed)
            self.player.periodic = (now * self.sr + 2 * period, period, self.hit)
        self._show_hint()

    def eventFilter(self, obj, e):
        if e.type() in (QEvent.ShortcutOverride, QEvent.KeyPress, QEvent.KeyRelease) and e.key() == Qt.Key_Space:
            if e.type() == QEvent.KeyPress:
                self.keyPressEvent(e)
            else:
                e.accept()
            return True
        return super().eventFilter(obj, e)

    def _check(self):
        """Two beats without a tap: the tapping is over, the click takes over at the tapped tempo."""
        if self.player.finished:
            self.timer.stop()
        elif self.valid and not self.clicking and self._now() - self.taps[-1] > 2 * 60.0 / (self.bpm * self.speed):
            self.clicking = True
            self._show_hint()

    def done(self, r):
        self.timer.stop()
        self.player.stop()
        super().done(r)


class TempoSpin(QDoubleSpinBox):
    def focusInEvent(self, event):
        super().focusInEvent(event)
        if event.reason() == Qt.MouseFocusReason:
            # The line edit places the cursor after the spin box receives focus.
            QTimer.singleShot(0, self, self.selectAll)


class PauseWave(QWidget):
    """Show the section or pause grid over the original audio."""
    def __init__(self, env, start, end):
        super().__init__(objectName="well")
        self.env = env[round(start*1000):round(end*1000)] if env is not None else None
        self.start, self.end = start, end
        self.marks = []
        self.setFixedHeight(82)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        dark = is_dark(QApplication.instance())
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#121e2c" if dark else "#eaf1f9"))
        p.drawRoundedRect(self.rect(), 9, 9)
        w = self.width() - 24
        if w <= 0 or self.end <= self.start:
            return
        p.setPen(QColor("#6589a7" if dark else "#87a9c7"))
        p.drawLine(12, 41, 12+w, 41)
        if self.env is not None and len(self.env):
            idx = np.arange(w) * len(self.env) // w
            peaks = np.maximum.reduceat(self.env, idx)
            p.drawLines([QLineF(12+x, 41-h, 12+x, 41+h) for x, h in enumerate(32*peaks)])
        accent = accent_color(QApplication.instance())
        marks = self.marks
        if len(marks) * 7 > w:
            marks = [(sec, first) for sec, first in marks if first]
            marks = marks[::max(1, math.ceil(len(marks) * 7 / w))]
        for sec, first in marks:
            x = 12 + w * (sec - self.start) / (self.end - self.start)
            h = 31 if first else 18
            p.setPen(QPen(ORANGE if first else accent, 3 if first else 2, Qt.SolidLine, Qt.RoundCap))
            p.drawLine(QLineF(x, 41-h, x, 41+h))


class ZoneDialog(QDialog):
    def __init__(self, parent, start, end, bpm, beats, count_in=False, *, zone=None):
        super().__init__(parent)
        self.setWindowTitle(_("Пауза {a}–{b}", a=fmt_short(start), b=fmt_short(end)))
        studio.decorate(self, 594, reusable=True)
        self.removed = self.reset = False
        self.taps = []
        self.original = bpm, beats
        self.zone = zone
        v = QVBoxLayout(self)
        v.setContentsMargins(18, 15, 18, 15)
        v.setSpacing(13)
        studio.row(v, QLabel(fmt_short(start)), None, QLabel(fmt_short(end-start), objectName="secondary"),
                   None, QLabel(fmt_short(end)))
        self.preview = PauseWave(getattr(getattr(parent, "wave", None), "env", None), start, end)
        v.addWidget(self.preview)
        self.bpm = TempoSpin(minimum=30, maximum=320, decimals=1, value=bpm, keyboardTracking=False,
                             alignment=Qt.AlignCenter, accessibleName=_("Темп"))
        self.bpm.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.bpm.setFixedSize(135, 48)
        self.bpm.setStyleSheet("QDoubleSpinBox {font-size:30px; font-weight:600; border:0; "
                               "border-radius:9px; padding:0; background:rgba(118,145,176,30)}")
        self.half = QPushButton("÷2", clicked=lambda: self._scale(.5), toolTip=_("Уменьшить темп вдвое"))
        self.double = QPushButton("×2", clicked=lambda: self._scale(2), toolTip=_("Удвоить темп"))
        self.tap = QPushButton(_("Темп на слух"), clicked=self._tap, toolTip=_("Настучать темп пробелом"))
        self.tap.setMinimumWidth(148)
        self.tap.setStyleSheet("QPushButton {background:rgba(40,148,245,50)}"
                               "QPushButton:pressed {background:rgba(40,148,245,110)}")
        studio.row(v, self.half, self.bpm, QLabel("BPM", objectName="secondary"), self.double, None, self.tap)
        self.pulse = QLabel(objectName="reading")
        studio.row(v, QLabel(_("Долей в такте")), None, self.pulse)
        self.beats = QButtonGroup(self)
        self.more = QComboBox(accessibleName=_("Долей в такте"))
        self.more.setMinimumHeight(36)
        self.more.addItem(_("Ещё"), None)
        for n in (1, 9, 10, 11, 12):
            self.more.addItem(str(n), n)
        choices = QHBoxLayout()
        choices.setSpacing(6)
        for n in range(2, 9):
            btn = QPushButton(str(n), checkable=True)
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            self.beats.addButton(btn, n)
            choices.addWidget(btn)
        choices.addWidget(self.more)
        v.addLayout(choices)
        self.beats.idClicked.connect(self._meter)
        self.more.activated.connect(lambda i: self._meter(self.more.itemData(i) or self.meter))
        self.count_label = QLabel(_("Отсчёт перед вступлением"), wordWrap=True)
        self.count_in = Switch(self.count_label.text(), count_in)
        self.count_label.setBuddy(self.count_in)
        self.count_in.setToolTip(_("Конец паузы займёт отсчёт в темпе и размере следующего фрагмента."))
        studio.row(v, self.count_label, self.count_in).setStretch(0, 1)
        remove = QPushButton(_("Убрать паузу"), clicked=self._remove)
        remove.setStyleSheet("QPushButton {color:%s}" % ("#ff949c" if is_dark(QApplication.instance()) else "#ad2339"))
        reset = QPushButton(_("Как в песне"), clicked=self._reset)
        reset.setToolTip(_("Убрать ручной темп и размер, чтобы пауза снова шла по долям песни"))
        ok = QPushButton(_("Готово"), objectName="go", default=True, clicked=self.accept)
        studio.row(v, studio.close_button(self), remove, None, reset, ok)
        self._meter(beats)
        self.bpm.valueChanged.connect(self._refresh)
        self.bpm.lineEdit().textEdited.connect(self._typing)
        for control in self.findChildren(QWidget):
            control.installEventFilter(self)
            if isinstance(control, QPushButton):
                control.setAutoDefault(False)
                control.setProperty("dialogAction", True)
        ok.setDefault(True)
        self.bpm.setFocus()
        self.bpm.selectAll()

    def _typing(self, text):
        self.taps.clear()
        value, valid = self.bpm.locale().toDouble(text)
        if valid and 30 <= value <= 320:
            self._refresh(value)

    def _meter(self, n):
        self.meter = n
        btn = self.beats.button(n)
        if btn:
            btn.setChecked(True)
            self.more.setCurrentIndex(0)
        else:
            self.beats.setExclusive(False)
            if self.beats.checkedButton():
                self.beats.checkedButton().setChecked(False)
            self.beats.setExclusive(True)
            self.more.setCurrentIndex(self.more.findData(n))
        self._refresh()

    def _refresh(self, value=None):
        value = self.bpm.value() if value is None else value
        self.half.setEnabled(value >= 60)
        self.double.setEnabled(value <= 160)
        self.pulse.setText(" ".join(["<span style='color:#eb9418'>▮</span>"] + ["•"]*(self.meter-1)))
        wave = self.preview
        if self.zone is not None:
            z = replace(self.zone)
            if abs(value - self.original[0]) > .05:
                z.bpm = value
            if self.meter != self.original[1]:
                z.beats = self.meter
            wave.marks = [(t, i == 0 and bar.accent) for bar in zn.zone_bars(self.parent().current.bars, z)
                          for i, t in enumerate(bar.beats)]
        else:
            wave.marks = [(t, i % self.meter == 0) for i, t in enumerate(np.arange(wave.start, wave.end, 60/value))]
        wave.update()

    def _scale(self, factor):
        self.taps.clear()
        self.bpm.setValue(self.bpm.value()*factor)

    def _tap(self):
        now = time.monotonic()
        if self.taps and now - self.taps[-1] > 2.5:
            self.taps.clear()
        self.taps = (self.taps + [now])[-12:]
        value = tempo.tapped_bpm(self.taps, 1.)
        if value is not None:
            self.bpm.setValue(value)
        self.tap.setText(_("Темп на слух") + f" · {len(self.taps)}")
        QTimer.singleShot(2600, self, self._tap_idle)

    def _tap_idle(self):
        if not self.taps or time.monotonic() - self.taps[-1] >= 2.5:
            self.tap.setText(_("Темп на слух"))

    def eventFilter(self, obj, e):
        if e.type() in (QEvent.ShortcutOverride, QEvent.KeyPress, QEvent.KeyRelease) and e.key() == Qt.Key_Space:
            if e.type() == QEvent.KeyPress and not e.isAutoRepeat():
                self._tap()
            e.accept()
            return True
        return super().eventFilter(obj, e)

    def accept(self):
        self.bpm.interpretText()
        super().accept()

    def _remove(self):
        self.removed = True
        self.reject()

    def _reset(self):
        self.reset = True
        self.reject()


EXPORT_MODE, EXPORT_PARTS, EXPORT_CLICK, EXPORT_TEMPO, EXPORT_FORMAT = (
    "export/mode", "export/parts", "export/click", "export/tempo", "export/format")
EXPORT_SPLIT, EXPORT_CLICKWAV, EXPORT_NORM = "export/split", "export/clickwav", "export/normalize"


EXPORT_RATE = "export/rate"
EXPORT_BITS = "export/bits"
EXPORT_KBPS = "export/kbps"
EXPORT_LIMIT = "export/limit_click"


def export_value(key, choices, default):
    try:
        value = int(QSettings().value(key, default))
    except (ValueError, TypeError):
        return default
    return value if value in choices else default


def export_format() -> str | None:
    """The backing-track format chosen in the save dialog; None follows the source. A format saved with the
    defaults by an older version still counts until the dialog saves its own."""
    st = QSettings()
    v = st.value(EXPORT_FORMAT, st.value(DEFAULTS + "format", "")) or None
    return v if v in FORMAT_NAMES else None


class ExportDialog(QDialog):
    """Choose an audio mix or a DAW folder. Persist preferences only on acceptance."""

    def __init__(self, parent, target, *, has_eq=False, source=None):
        super().__init__(parent)
        self.setWindowTitle(_("Сохранить"))
        self.target = target
        self.source = source
        self.setObjectName("exportDialog")
        self.setSizeGripEnabled(True)
        self.setStyleSheet("""
            #exportDialog QLabel#optionTitle { font-size: 19px; }
            #exportDialog QCheckBox, #exportDialog QComboBox, #exportDialog QLabel { font-size: 14px; }
            #exportDialog QPushButton[seg] { min-height: 28px; padding: 3px 7px; border-radius: 7px; }
            #exportDialog QComboBox { min-height: 30px; }
            #exportDialog QScrollArea { border: none; }
        """)
        self.modes = QButtonGroup(self)
        ink = QColor("#eff5fc" if is_dark(QApplication.instance()) else "#192637")
        rail = QFrame(objectName="saveRail")
        sidebar = QVBoxLayout(rail)
        sidebar.setContentsMargins(7, 9, 7, 9)
        sidebar.setSpacing(5)
        for i, (kind, title) in enumerate((("file", _("Бэктрек")), ("vocals", _("Для сцены")),
                                           ("tracks", _("Мультитрек")))):
            b = QPushButton(title, objectName="saveMode", checkable=True, autoDefault=False)
            b.setCursor(Qt.PointingHandCursor)
            b.setIcon(QIcon(part_icon(kind, ink, 18)))
            b.setIconSize(QSize(18, 18))
            self.modes.addButton(b, i)
            sidebar.addWidget(b)
        sidebar.addStretch()
        sidebar.addWidget(QFrame(objectName="hline"))
        self.folder_settings = QPushButton(_("Сохранение"), objectName="saveMode", autoDefault=False,
                                           checkable=True, clicked=self._show_folder)
        self.folder_settings.setIcon(QIcon(part_icon("save", ink, 18)))
        sidebar.addWidget(self.folder_settings)
        self.modes.idClicked.connect(self._pick)
        self.heading = QLabel(objectName="optionTitle")
        self.backing = QWidget()
        fmt = QVBoxLayout(self.backing)
        fmt.setContentsMargins(0, 0, 0, 0)
        fmt.setSpacing(10)
        self.fmt = Segmented([(_(name), key) for key, name in FORMAT_NAMES.items()], export_format(), stretch=True)
        self.fmt.layout().setSpacing(6)
        self.fmt.changed.connect(self._update)
        for b in self.fmt.group.buttons():
            b.setAutoDefault(False)
        fmt.addWidget(QLabel(_("Формат"), objectName="field"))
        fmt.addWidget(self.fmt)
        self.limit_click = Switch(_("Ослаблять клик при перегрузе"), pref_bool(EXPORT_LIMIT, True))
        self.limit_click.setToolTip(_("Уменьшает громкость только тех ударов, которые перегружают микс. Максимум 12 дБ."))
        self.quality = QComboBox()
        self.quality_label = QLabel(objectName="field")
        self.rate = QComboBox(accessibleName=_("Частота дискретизации"))
        self.quality_label.setBuddy(self.quality)
        self.bits = export_value(EXPORT_BITS, (16, 24), 0)
        self.kbps = export_value(EXPORT_KBPS, io.BITRATES, 320)
        self.lossless_rate = export_value(EXPORT_RATE, io.RATES, 0)
        self.mp3_rate = export_value("export/mp3_rate", io.MP3_RATES, 0)
        self.mp3 = None
        self.rate.currentIndexChanged.connect(self._quality_changed)
        self.quality.currentIndexChanged.connect(self._quality_changed)
        self.routing = QLabel(_("L   Клик в наушники      ·      R   Музыка в зал (моно)"), objectName="optionNote")
        fmt.addWidget(self.routing)
        self.norm = Switch(_("Ровная громкость −14 LUFS, как в стримингах"), pref_bool(EXPORT_NORM, False))
        self.norm.setToolTip(_("Бэктреки из разных альбомов звучат одинаково громко. Пики не поднимаются выше −1 дБ, "
                               "поэтому динамичная песня может остаться чуть тише."))

        self.boxes = {
            EXPORT_PARTS: Switch(_("Дорожки отдельными файлами (WAV)")),
            EXPORT_CLICK: Switch(_("Сетка кликов (MIDI)")),
            EXPORT_TEMPO: Switch(_("Темповая карта (MIDI)")),
            EXPORT_CLICKWAV: Switch(_("Клик отдельным WAV")),
        }
        tips = {
            EXPORT_PARTS: _("Гитара, вокал, бас, барабаны, пианино и всё остальное, на полной громкости. Без галочки пишется один WAV с выбранными уровнями дорожек"),
            EXPORT_CLICK: _("Отсчёт и хай-хэт в паузах нотами на 10-м канале, General MIDI"),
            EXPORT_TEMPO: _("Темп и размер каждого такта, чтобы такты DAW совпали с песней"),
            EXPORT_CLICKWAV: _("Отсчёт и клик тем звуком, что звучит в прослушивании, с первого такта"),
        }
        files = QVBoxLayout()
        files.setSpacing(8)
        for key, box in self.boxes.items():
            box.setChecked(pref_bool(key, key != EXPORT_CLICKWAV))
            box.setToolTip(tips[key])
            box.toggled.connect(self._update)
            self._switch_row(files, box)

        self.multi = QWidget()
        files.setContentsMargins(0, 0, 0, 0)
        files.insertWidget(0, QLabel(_("WAV 32 бит float и MIDI с первого такта"), objectName="optionNote"))
        self.multi.setLayout(files)

        # What gets written and where
        self.kind_l = QLabel(objectName="field")
        self.name_l = QLineEdit(objectName="targetName")
        self.name_l.textEdited.connect(self._rename)
        self.names = {}
        self.extension = QLabel(objectName="field")
        self.warning = QLabel(objectName="nameWarning", wordWrap=True)
        self.dir_l = QLabel(objectName="optionNote")
        self.dir_l.setTextFormat(Qt.PlainText)
        self.dir_l.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.pick_folder = QPushButton(_("Папка…"), objectName="small", autoDefault=False, clicked=self._choose_dir)
        self.pick_folder.setIcon(glyph("folder", ink))
        box = QWidget()
        g = QGridLayout(box)
        g.setContentsMargins(0, 0, 0, 0)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(5)
        g.addWidget(self.kind_l, 0, 0, 1, 2)
        self.kind_l.setBuddy(self.name_l)
        g.addWidget(self.warning, 2, 0, 1, 3)
        g.addWidget(self.dir_l, 3, 0, 1, 2)
        g.addWidget(self.pick_folder, 3, 2)
        g.setColumnStretch(0, 1)
        name_row = QHBoxLayout()
        name_row.setSpacing(8)
        name_row.addWidget(self.name_l, 1)
        name_row.addWidget(self.extension)
        g.addLayout(name_row, 1, 0, 1, 3)

        self.ok = QPushButton(_("Сохранить"), objectName="primary", clicked=self._accept, default=True)
        h = QHBoxLayout()
        h.addStretch()
        add_buttons(h, self, self.ok)
        v = QVBoxLayout(self)
        v.setContentsMargins(18, 18, 18, 16)
        v.setSpacing(10)
        content = QVBoxLayout()
        content.setSpacing(12)
        content.addWidget(self.heading)
        self.options = QWidget()
        options = QVBoxLayout(self.options)
        options.setContentsMargins(0, 0, 0, 0)
        options.setSpacing(10)
        options.addWidget(self.backing)
        fields = QGridLayout()
        fields.setHorizontalSpacing(14)
        fields.setVerticalSpacing(5)
        fields.addWidget(QLabel(_("Частота дискретизации"), objectName="field"), 0, 0)
        fields.addWidget(self.rate, 1, 0)
        fields.addWidget(self.quality_label, 0, 1)
        fields.addWidget(self.quality, 1, 1)
        for col in (0, 1):
            fields.setColumnStretch(col, 1)
        options.addLayout(fields)
        self.norm_label = self._switch_row(options, self.norm)
        self.limit_label = self._switch_row(options, self.limit_click)
        options.addWidget(self.multi)
        self.apply_eq = Switch(_("Применить эквалайзер"))
        self.apply_eq.setEnabled(has_eq)
        self.apply_eq.setToolTip(_("Только для этого экспорта. Настройки прослушивания не изменятся.")
                                 if has_eq else _("Сначала настройте EQ в микшере."))
        self._switch_row(options, self.apply_eq)
        content.addWidget(self.options)
        self.folder_panel = self._folder_panel()
        content.addWidget(self.folder_panel)
        content.addStretch()
        content.addWidget(QFrame(objectName="hline"))
        content.addWidget(box)
        self.export_layouts = v, content, fmt, files, options
        body = QHBoxLayout()
        body.setSpacing(18)
        body.addWidget(rail)
        panel = QWidget(objectName="exportPanel")
        panel.setLayout(content)
        content.setContentsMargins(4, 4, 8, 4)
        content.setSizeConstraint(QLayout.SetMinimumSize)
        self.scroll = QScrollArea(widgetResizable=True, frameShape=QFrame.NoFrame)
        self.scroll.setWidget(panel)
        panel.setAutoFillBackground(False)
        body.addWidget(self.scroll, 1)
        v.addLayout(body, 1)
        v.addWidget(QFrame(objectName="hline"))
        v.addLayout(h)
        self._pick(2 if QSettings().value(EXPORT_MODE, "backing") == "multi" else int(pref_bool(EXPORT_SPLIT, False)))
        area = self.screen().availableGeometry()
        width, height = min(840, area.width()-36), min(570, area.height()-68)
        self.setMinimumSize(min(640, width), min(360, height))
        self.resize(width, height)

    @staticmethod
    def _switch_row(layout, switch):
        row = QHBoxLayout()
        label = QLabel(switch.accessibleName(), wordWrap=True, toolTip=switch.toolTip())
        label.setBuddy(switch)
        label.setEnabled(switch.isEnabled())
        row.addWidget(label, 1)
        row.addWidget(switch)
        layout.addLayout(row)
        return label

    def _folder_panel(self):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        self.root_dir = output_prefs()[0]
        self.next_to = QRadioButton(_("Рядом с исходным файлом"))
        self.to_dir = QRadioButton(_("В папку"))
        (self.to_dir if self.root_dir else self.next_to).setChecked(True)
        layout.addWidget(self.next_to)
        row = QHBoxLayout()
        row.addWidget(self.to_dir)
        self.root_label = QLabel(objectName="field", textFormat=Qt.PlainText)
        self.root_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        row.addWidget(self.root_label, 1)
        row.addWidget(QPushButton(_("Выбрать…"), objectName="small", autoDefault=False, clicked=self._choose_dir))
        layout.addLayout(row)
        self.group = QCheckBox(_("Раскладывать по папкам"), checked=pref_bool(OUT_GROUP, False))
        layout.addWidget(self.group)
        levels = QHBoxLayout()
        self.levels = {}
        for key, title in OUT_LEVELS.items():
            level = QCheckBox(_(title), checked=pref_bool(key, True))
            self.levels[key] = level
            levels.addWidget(level)
            level.toggled.connect(self._update)
        levels.addStretch()
        layout.addLayout(levels)
        self.open_after = Switch(_("Открывать папку после сохранения"), pref_bool(OUT_REVEAL, True))
        self.remember = Switch(_("Использовать эти настройки по умолчанию"))
        self._switch_row(layout, self.open_after)
        self._switch_row(layout, self.remember)
        self.to_dir.toggled.connect(self._directory_mode)
        self.group.toggled.connect(self._update)
        return panel

    def _directory_mode(self, on):
        if on and not self.root_dir:
            self._choose_dir()
        else:
            self._update()

    def _choose_dir(self):
        path = QFileDialog.getExistingDirectory(self, _("Папка для сохранения"),
                                                str(self.root_dir or self.default_target.parent))
        if path:
            self.root_dir = Path(path)
            self.to_dir.setChecked(True)
        elif not self.root_dir:
            self.next_to.setChecked(True)
        self._update()

    def _show_folder(self, on):
        self.folder_settings.setChecked(on)
        for button in self.modes.buttons():
            button.setProperty("editingFolder", on)
            button.style().unpolish(button)
            button.style().polish(button)
        self.folder_panel.setVisible(on)
        self.options.setVisible(not on)
        self.ok.setText(_("Готово") if on else _("Сохранить"))
        self.heading.setText(_("Папка для сохранения") if on else self.mode_title)
        self.scroll.verticalScrollBar().setValue(0)
        self._update()

    def _quality_changed(self, *_):
        if self.mp3:
            self.mp3_rate = self.rate.currentData()
            self.kbps = self.quality.currentData()
        elif self.modes.checkedId() == 2:
            self.lossless_rate = self.rate.currentData()
        else:
            self.lossless_rate = self.rate.currentData()
            self.bits = self.quality.currentData()

    def _quality_options(self, multi):
        mp3 = not multi and (self.fmt.value() or getattr(self.source, "format", None)) == "mp3"
        if self.mp3 == mp3 and self.quality.isEnabled() == (not multi):
            return
        self.mp3 = mp3
        sr = getattr(self.source, "sr", 0)
        with QSignalBlocker(self.rate), QSignalBlocker(self.quality):
            self.rate.clear()
            self.quality.clear()
            auto = io.export_rate("mp3" if mp3 else "wav", sr, 0) if sr else 0
            self.rate.addItem(_("Авто · {hz} Гц", hz=auto) if auto else _("Авто"), 0)
            for hz in (io.MP3_RATES if mp3 else io.RATES):
                self.rate.addItem(_("{hz} Гц", hz=hz), hz)
            self.rate.setCurrentIndex(self.rate.findData(self.mp3_rate if mp3 else self.lossless_rate))
            self.quality.setEnabled(not multi)
            label = _("Битрейт") if mp3 else _("Разрядность")
            self.quality_label.setText(label)
            self.quality.setAccessibleName(label)
            if multi:
                self.quality.addItem("32-bit float", 32)
            elif mp3:
                for kbps in io.BITRATES:
                    self.quality.addItem(f"{kbps} kbps", kbps)
                self.quality.setCurrentIndex(self.quality.findData(self.kbps))
            else:
                self.quality.addItem(_("Авто"), 0)
                for bits in (16, 24):
                    self.quality.addItem(f"{bits}-bit", bits)
                self.quality.setCurrentIndex(self.quality.findData(self.bits))

    def _pick(self, mode):
        button = self.modes.button(mode)
        button.setChecked(True)
        button.setFocus()
        channels = getattr(self.source, "source_channels", None)
        suffix = " · " + _("{n} кан. → стерео", n=channels) if channels else ""
        self.mode_title = button.text() + suffix
        self.backing.setVisible(mode != 2)
        self.multi.setVisible(mode == 2)
        self.routing.setVisible(mode == 1)
        self.norm_label.setVisible(mode != 2)
        self.norm.setVisible(mode != 2)
        self.limit_label.setVisible(mode == 0)
        self.limit_click.setVisible(mode == 0)
        self._show_folder(False)

    def _rename(self, text):
        self.names[self.modes.checkedId()] = text
        self._update()

    def _update(self, *_args):
        mode = self.modes.checkedId()
        multi = mode == 2
        self._quality_options(multi)
        self.default_target = self.target(self.fmt.value(), multi, mode == 1)
        use_dir = self.to_dir.isChecked() and self.root_dir is not None
        self.group.setEnabled(use_dir)
        for level in self.levels.values():
            level.setEnabled(use_dir and self.group.isChecked())
        root = self.root_dir if use_dir else self.default_target.parent
        if use_dir and self.group.isChecked():
            root = io.organized_dir(root, getattr(self.source, "tags", {}),
                                    *(level.isChecked() for level in self.levels.values()))
        self.kind_l.setText(_("Имя папки") if multi else _("Имя файла"))
        ext = "" if multi else self.default_target.suffix
        self.extension.setText(ext)
        self.extension.setVisible(bool(ext))
        auto_name = self.default_target.name if multi else self.default_target.stem
        name = self.names.get(mode, auto_name)
        if self.name_l.text() != name:
            self.name_l.setText(name)
            self.name_l.setCursorPosition(0)
        stem = name.strip()
        if ext and mode in self.names and Path(stem).suffix.lower() in io.FORMATS.values():
            stem = Path(stem).stem if Path(stem).name == stem else stem
        valid = io.valid_output_name(stem + ext) and bool(stem) and stem not in (".", "..")
        self.warning.setText(_("Введите допустимое имя без пути.") if not valid else "")
        self.warning.setVisible(not valid)
        self.ok.setEnabled(self.folder_settings.isChecked() or
                           (valid and (not multi or any(b.isChecked() for b in self.boxes.values()))))
        out = root / (stem + ext) if valid else self.default_target
        self.destination = out if valid else None
        folder = str(Path("~") / root.relative_to(Path.home())) if root.is_relative_to(Path.home()) else str(root)
        self.name_l.setToolTip(str(out) if valid else self.warning.text())
        self.dir_l.setToolTip(folder)
        self.root_label.setToolTip(str(self.root_dir or _("не выбрана")))
        self._elide_target()

    def _elide_target(self):
        for label in (self.root_label, self.dir_l):
            label.setText(label.fontMetrics().elidedText(label.toolTip(), Qt.ElideMiddle, label.width()))

    def resizeEvent(self, event):
        compact = self.height() < 470
        outer, content, fmt, files, options = self.export_layouts
        self.heading.setVisible(not compact or bool(getattr(self.source, "source_channels", None)))
        outer.setContentsMargins(*((12, 6, 12, 6) if compact else (18, 18, 18, 16)))
        for layout, normal in ((outer, 10), (content, 12), (fmt, 8), (files, 12), (options, 14)):
            layout.setSpacing(4 if compact else normal)
        super().resizeEvent(event)
        self._elide_target()

    def keyPressEvent(self, e):
        if self.modes.checkedButton().hasFocus() and e.key() in (Qt.Key_Up, Qt.Key_Down):
            index = (self.modes.checkedId() + (1 if e.key() == Qt.Key_Down else -1)) % 3
            self._pick(index)
            self.modes.button(index).setFocus()
        elif (self.modes.checkedId() != 2 and self.modes.checkedButton().hasFocus()
              and e.key() in (Qt.Key_Left, Qt.Key_Right)):
            i = self.fmt.values.index(self.fmt.value()) + (1 if e.key() == Qt.Key_Right else -1)
            self.fmt.set_value(self.fmt.values[min(max(i, 0), len(self.fmt.values) - 1)])
            self._update()
        else:
            super().keyPressEvent(e)

    def _accept(self):
        if self.folder_settings.isChecked():
            self._show_folder(False)
            return
        if self.destination is None or not self.ok.isEnabled():
            return
        st = QSettings()
        if self.remember.isChecked():
            st.setValue(OUT_DIR, str(self.root_dir) if self.to_dir.isChecked() else "")
            st.setValue(OUT_GROUP, self.group.isChecked())
            st.setValue(OUT_REVEAL, self.open_after.isChecked())
            for key, level in self.levels.items():
                st.setValue(key, level.isChecked())
        mode = self.modes.checkedId()
        st.setValue(EXPORT_MODE, "multi" if mode == 2 else "backing")
        st.setValue(EXPORT_FORMAT, self.fmt.value() or "")
        st.setValue(EXPORT_SPLIT, mode == 1)
        st.setValue(EXPORT_NORM, self.norm.isChecked())
        st.setValue(EXPORT_LIMIT, self.limit_click.isChecked())
        st.setValue(EXPORT_RATE, self.lossless_rate)
        st.setValue("export/mp3_rate", self.mp3_rate)
        st.setValue(EXPORT_BITS, self.bits)
        st.setValue(EXPORT_KBPS, self.kbps)
        for key, box in self.boxes.items():
            st.setValue(key, box.isChecked())
        self.accept()

    def choice(self) -> dict | None:
        """None for the backing track, else which multitrack files to write."""
        if self.modes.checkedId() != 2:
            return None
        return {"parts": self.boxes[EXPORT_PARTS].isChecked(), "click": self.boxes[EXPORT_CLICK].isChecked(),
                "tempo": self.boxes[EXPORT_TEMPO].isChecked(), "clickwav": self.boxes[EXPORT_CLICKWAV].isChecked()}


def system_info() -> dict[str, str]:
    """What a bug report tells about this computer: no names of files, folders or the user."""
    import platform

    from .core import worker

    info = {
        _("Версия"): update.current_version(),
        _("Система"): platform.platform(terse=True),
        _("Архитектура"): platform.machine(),
        _("Процессор"): _cpu_name(),
        _("Ядер"): str(os.cpu_count()),
        _("Память"): f"{_ram_gb():.0f} GB" if _ram_gb() else "?",
        _("Язык"): i18n.language(),
        # The setting alone: reading the key would touch the Keychain and could ask for access.
        _("Разделение"): _("в облаке") if cloud.AVAILABLE and pref_bool(CLOUD_KEY, False) else _("на этом компьютере"),
    }
    if metrics.enabled:
        info[_("Диагностика производительности")] = metrics.report()
    if worker.separator().last:
        sec, how = worker.separator().last
        info[_("Последнее разделение")] = f"{sec:.0f} s, {how}"
    return info


def _cpu_name() -> str:
    import platform
    import subprocess

    if sys.platform == "darwin":
        try:
            return subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True,
                                  timeout=2).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return platform.processor() or "?"


def _ram_gb() -> float:
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024**3
    except (ValueError, OSError, AttributeError):  # Windows has no sysconf
        import ctypes

        class Mem(ctypes.Structure):
            _fields_ = [("len", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                        ("rest", ctypes.c_ulonglong * 6)]

        m = Mem(len=ctypes.sizeof(Mem))
        try:
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            return m.total / 1024**3
        except Exception:
            return 0.0


def log_tail(limit: int = 190 * 1024) -> str:
    try:
        with log_path().open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - limit))
            data = stream.read(limit)
    except OSError:
        return ""
    return data.decode("utf-8", "replace").replace(str(Path.home()), "~")  # paths carry the account name


class ReportDialog(QDialog):
    """Help → Report a problem: the user's words, and with their consent this computer's details and the app log,
    go to the author through the Count-In server."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle(_("Сообщить о проблеме"))
        self.setMinimumWidth(520)
        v = QVBoxLayout(self)
        v.addWidget(QLabel(_("Что случилось? Что вы делали перед этим?"), objectName="field"))
        self.text = QPlainTextEdit(placeholderText=_("Например, после нажатия «Сохранить» программа зависла на 40%"))
        self.text.setMinimumHeight(120)
        v.addWidget(self.text)
        self.contact = QLineEdit(placeholderText=_("Почта или Telegram, если хотите получить ответ (необязательно)"))
        v.addWidget(self.contact)

        self.info = system_info()
        self.send_info = QCheckBox(_("Приложить сведения о компьютере"), checked=True)
        v.addWidget(self.send_info)
        shown = QLabel("\n".join(f"{k}: {val}" for k, val in self.info.items()), objectName="field")
        shown.setTextInteractionFlags(Qt.TextSelectableByMouse)
        shown.setContentsMargins(24, 0, 0, 0)
        v.addWidget(shown)
        self.send_info.toggled.connect(shown.setEnabled)
        self.send_log = QCheckBox(_("Приложить журнал программы (ошибки и время операций, без звука)"),
                                  checked=True)
        v.addWidget(self.send_log)

        self.note = QLabel(objectName="field", wordWrap=True)
        v.addWidget(self.note)
        h = QHBoxLayout()
        h.addStretch()
        self.ok = QPushButton(_("Отправить"), objectName="primary", clicked=self._send, default=True)
        add_buttons(h, self, self.ok)
        v.addLayout(h)
        self.pool = QThreadPool()

    def _send(self):
        from .core import cloud

        text = self.text.toPlainText().strip()
        if not text:
            self.note.setText(_("Опишите проблему хотя бы парой слов."))
            return
        payload = {"text": text[:4000], "contact": self.contact.text().strip()}
        if self.send_info.isChecked():
            payload["system"] = self.info
        if self.send_log.isChecked():
            payload["log"] = log_tail()
        self.ok.setEnabled(False)
        self.note.setText(_("Отправляю…"))
        self.job = Job(lambda _job: cloud.report(payload))
        self.job.signals.done.connect(self._sent)
        self.job.signals.failed.connect(self._failed)
        self.pool.start(self.job)

    def _sent(self, _r):
        log.info("bug report sent")
        self.note.setText(_("Отправлено. Спасибо!"))
        self.ok.setText(_("Готово"))
        self.ok.setEnabled(True)
        self.ok.clicked.disconnect()
        self.ok.clicked.connect(self.accept)

    def _failed(self, error: str):
        self.ok.setEnabled(True)
        if " 429 " in f" {error} ":
            self.note.setText(_("С этого адреса уже отправлено несколько отчётов. Попробуйте через час."))
        else:
            self.note.setText(_("Не отправилось: {e}", e=error.removeprefix("CloudError: ")))


class CredentialDialog(QDialog):
    """Keep the UI responsive during a system store prompt. Never log credentials or store errors."""

    credential_job = None

    def store(self, action, success, note, error, invalid=None):
        def run(_job):
            try:
                action()
            except ValueError:
                return invalid or error
            except Exception:
                return error
            return None

        self.setEnabled(False)
        self.store_result = success, note
        self.credential_job = Job(run)
        self.credential_job.signals.done.connect(self._stored)
        QThreadPool.globalInstance().start(self.credential_job)

    def _stored(self, error):
        self.credential_job = None
        self.setEnabled(True)
        success, note = self.store_result
        self.store_result = None
        if error:
            note.setText(error)
        else:
            success()

    def reject(self):
        if self.credential_job is None:
            super().reject()


class CloudKeyDialog(CredentialDialog):
    """Paste a Count-In key; a valid one turns on separation in the cloud and shows it in the preferences."""

    def __init__(self, parent):
        from .core import cloud

        super().__init__(parent)
        self.setWindowTitle(_("Ключ Count-In"))
        self.setMinimumWidth(460)
        v = QVBoxLayout(self)
        text = QLabel(_("Ключ включает разделение на дорожки на сервере Count-In. Песня уходит на сервер, исходный файл удаляется через сутки, дорожки хранятся 30 дней, чтобы та же песня открывалась без нового разделения."), objectName="field", wordWrap=True)
        v.addWidget(text)
        text.ensurePolished()
        text.setMinimumHeight(text.heightForWidth(self.minimumWidth() - v.contentsMargins().left()
                                                  - v.contentsMargins().right()))
        self.edit = QLineEdit(cloud.known_key() or "", placeholderText="cin_…", echoMode=QLineEdit.Password)
        v.addWidget(self.edit)
        self.note = QLabel(objectName="field", wordWrap=True)
        v.addWidget(self.note)
        h = QHBoxLayout()
        self.remove = QPushButton(_("Удалить ключ"), objectName="tool", clicked=self._remove, enabled=bool(cloud.known_key()))
        h.addWidget(self.remove)
        h.addStretch()
        self.ok = QPushButton(_("Проверить и сохранить"), objectName="primary", clicked=self._check, default=True)
        self.close_b = add_buttons(h, self, self.ok)
        self.job = None
        v.addLayout(h)
        self.pool = QThreadPool()

    def _check(self):
        from .core import cloud

        token = self.edit.text().strip()
        if not token:
            return
        self.ok.setEnabled(False)
        self.note.setText(_("Проверяю…"))
        self.close_b.setText(_("Отмена"))
        self.edit.setEnabled(False)
        self.remove.setEnabled(False)
        self.job = Job(lambda _job: cloud.me(token))
        self.job.signals.done.connect(self._checked)
        self.job.signals.failed.connect(self._refused)
        self.pool.start(self.job)

    def reject(self):
        if self.job:
            self.job.cancelled.set()
            self.job = None
        super().reject()

    def _checked(self, info):
        from .core import cloud

        if self.job is None:
            return
        self.job = None
        self.close_b.setText(_("Закрыть"))
        token = self.edit.text().strip()
        self.ok.setEnabled(True)
        self.store(lambda: cloud.set_key(token), lambda: self._key_saved(info), self.note,
                   _("Нет доступа к системному хранилищу."))
        self.edit.setEnabled(True)
        self.remove.setEnabled(bool(cloud.known_key()))

    def _key_saved(self, info):
        QSettings().setValue(CLOUD_KEY, True)
        self.note.setText(_("Ключ {name}: {used} из {limit} песен в этом месяце. Разделение в облаке включено.",
                            name=info["name"], used=info["used"], limit=info["limit"]))
        self.ok.setText(_("Готово"))
        self.ok.setEnabled(True)
        self.ok.clicked.disconnect()
        self.ok.clicked.connect(self.accept)

    def _refused(self, error: str):
        if self.job is None:
            return
        self.job = None
        self.close_b.setText(_("Закрыть"))
        self.edit.setEnabled(True)
        self.remove.setEnabled(cloud_key())
        self.ok.setEnabled(True)
        self.note.setText(_("Ключ не принят: {e}", e=error))

    def _remove(self):
        from .core import cloud

        if pref_bool(CLOUD_KEY, False):
            warm_models()
        self.store(lambda: cloud.set_key(None), self._removed, self.note, _("Нет доступа к системному хранилищу."))

    def _removed(self):
        QSettings().setValue(CLOUD_KEY, False)
        self.accept()


class ProxyLinkDialog(CredentialDialog):
    def __init__(self, parent, authority: str, username: str):
        super().__init__(parent)
        self.setWindowTitle(_("Прокси для облака"))
        self.authority, self.username = authority, username
        layout = QVBoxLayout(self)
        endpoint = QLabel(_("Прокси из ссылки: {host} · {user}", host=authority, user=username),
                          textFormat=Qt.PlainText, wordWrap=True)
        layout.addWidget(endpoint)
        self.password = QLineEdit(placeholderText=_("Пароль прокси"), echoMode=QLineEdit.Password)
        self.password.setAccessibleName(_("Пароль прокси"))
        layout.addWidget(self.password)
        self.note = QLabel(objectName="field", wordWrap=True)
        layout.addWidget(self.note)
        buttons = QHBoxLayout()
        buttons.addStretch()
        save = QPushButton(_("Сохранить"), objectName="primary", enabled=False, clicked=self._save)
        self.password.textChanged.connect(lambda value: save.setEnabled(bool(value)))
        add_buttons(buttons, self, save)
        layout.addLayout(buttons)
        self.password.setFocus()

    def _save(self):
        from .core import cloud

        password = self.password.text()
        if not password or not cloud_key():
            return
        value = f"socks5://{quote(self.username, safe='')}:{quote(password, safe='')}@{self.authority}"
        self.store(lambda: cloud.set_proxy_url(value), self._saved, self.note,
                   _("Не удалось сохранить прокси в системном хранилище."), _("Пароль прокси слишком длинный."))

    def _saved(self):
        self.password.clear()
        self.accept()


class SongPreferences(QWidget):
    """Edit the open song through its controls or store defaults for new songs."""

    def __init__(self, window):
        super().__init__()
        self.window_ui = window
        self.scope = Segmented([(_("Новые песни"), False), (_("Эта песня"), True)], stretch=True, rounded=True)
        self.scope.setObjectName("console")
        ready = bool(window.current and window.current.analysis and not window.job)
        self.scope.group.button(1).setEnabled(ready)
        self.scope.changed.connect(self._load)
        self.copy = QPushButton(objectName="small", autoDefault=False, clicked=self._copy)
        self.copy.setEnabled(ready)
        self.note = QLabel(objectName="field", wordWrap=True)
        self.speed = QSpinBox(minimum=50, maximum=150, suffix="%", keyboardTracking=False)
        self.speed.setAccessibleName(_("Скорость"))
        playback, grid = card(_("Воспроизведение"))
        self.presets = {}
        for pct in SPEED_PRESETS:
            b = QPushButton(f"{pct}%", checkable=True, objectName="percent", autoDefault=False)
            b.clicked.connect(lambda checked, n=pct: self._set_speed(n))
            self.presets[pct] = b
        row(grid, _("Скорость"), *self.presets.values(), self.speed)
        self.switches = {}
        for key, label in (("count_enabled", _("Отсчёт")), ("click_all", _("Метроном")), ("fill", _("Заполнение пауз"))):
            switch = self.switches[key] = Switch(label)
            r = grid.rowCount()
            grid.addWidget(QLabel(label), r, 0, 1, 2)
            grid.addWidget(switch, r, 1, Qt.AlignRight)
            switch.toggled.connect(lambda on, k=key: self._change(k, on))

        click, levels = card(_("Дорожка клика"))
        self.gain = Fader(_("Дорожка клика"), MUTE, BOOST)
        self.pan = QSlider(Qt.Horizontal, minimum=-100, maximum=100, tickInterval=25,
                           tickPosition=QSlider.TicksBelow, accessibleName=_("Панорама"))
        self.gain_text = QLabel(minimumWidth=60, alignment=Qt.AlignRight | Qt.AlignVCenter)
        self.pan_text = QLabel(minimumWidth=60, alignment=Qt.AlignRight | Qt.AlignVCenter)
        for i, (text, slider, value) in enumerate(((_("Громкость"), self.gain, self.gain_text),
                                                   (_("Панорама"), self.pan, self.pan_text))):
            levels.addWidget(QLabel(text), i, 0)
            levels.addWidget(slider, i, 1)
            levels.addWidget(value, i, 2)
            levels.addWidget(window._icon_button("reset", _("Сбросить"), lambda checked=False, s=slider: s.setValue(0)), i, 3)
        levels.setColumnStretch(1, 1)
        levels.addWidget(QLabel(_("Общий канал отсчёта, метронома и заполнения пауз."), objectName="field",
                                wordWrap=True), 2, 0, 1, 4)
        self.speed.valueChanged.connect(lambda n: self._change("speed", n))
        self.gain.valueChanged.connect(lambda n: self._change("part/click", n))
        self.pan.valueChanged.connect(lambda n: self._change("pan/click", n))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        for widget in (self.scope, playback, click):
            layout.addWidget(widget)
        footer = QHBoxLayout()
        footer.addWidget(self.note, 1)
        footer.addWidget(self.copy)
        layout.addLayout(footer)
        self.reset_song = QPushButton(_("Сбросить все настройки песни…"), autoDefault=False)
        self.reset_song.clicked.connect(self._reset_song)
        layout.addWidget(self.reset_song, 0, Qt.AlignLeft)
        self._load()

    def _reset_song(self):
        if self.window_ui._reset_song():
            self.window().close()

    def _set_speed(self, n):
        self.speed.setValue(n)
        self._labels()

    def _labels(self):
        for n, button in self.presets.items():
            button.setChecked(n == self.speed.value())
        db, pan = self.gain.value(), self.pan.value()
        self.gain_text.setText("−∞" if db == MUTE else _("{v:+d} дБ", v=db))
        self.pan_text.setText(("L " if pan < 0 else "R ") + str(abs(pan)) + "%" if pan else "C")

    def _load(self, *_args):
        song = self.scope.value()
        w = self.window_ui
        self.note.setTextFormat(Qt.PlainText)
        self.reset_song.setVisible(bool(song))
        self.reset_song.setEnabled(bool(song and w.current.key and not w.job))
        self.note.setText(w.current.path.stem if song else _("Для песен, открытых впервые"))
        self.copy.setText(_("Как для новых песен") if song else _("Взять из песни"))
        self.pan.setEnabled(not song or (w.pcm is not None and w.pcm.shape[1] == 2))
        values = w.song_options() if song else song_defaults()
        for key, control in self._controls().items():
            with QSignalBlocker(control):
                if key in self.switches:
                    control.setChecked(values[key])
                else:
                    control.setValue(values[key])
        self._labels()

    def _controls(self):
        return {**self.switches, "speed": self.speed, "part/click": self.gain, "pan/click": self.pan}

    def _change(self, key, value):
        self._labels()
        if self.scope.value():
            self.window_ui.apply_song_option(key, value)
        else:
            QSettings().setValue(FILL_KEY if key == "fill" else DEFAULTS + key, value)

    def _copy(self):
        values = song_defaults() if self.scope.value() else self.window_ui.song_options()
        for key, value in values.items():
            self._change(key, value)
        self._load()


def song_defaults():
    return {"speed": default_int("speed", 100, 50, 150),
            "count_enabled": pref_bool(DEFAULTS + "count_enabled", True),
            "click_all": pref_bool(DEFAULTS + "click_all", False), "fill": pref_bool(FILL_KEY, True),
            "part/click": default_int("part/click", 0, MUTE, BOOST),
            "pan/click": default_int("pan/click", 0, -100, 100)}


def default_int(key, fallback, low, high):
    try:
        value = int(QSettings().value(DEFAULTS + key, fallback))
    except (ValueError, TypeError):
        return fallback
    return value if low <= value <= high else fallback


CACHE_LIMIT = "cache/stemsGiB"
LOCAL_PRECISION = "separation/localPrecision"


def configure_stem_cache():
    from .core import stemcache
    try:
        gb = int(QSettings().value(CACHE_LIMIT, stemcache.DEFAULT_GIB))
    except (TypeError, ValueError, OverflowError):
        gb = stemcache.DEFAULT_GIB
    if not 1 <= gb <= 1024:
        gb = stemcache.DEFAULT_GIB
    requested = QSettings().value(LOCAL_PRECISION, "fp32")
    stemcache.PRECISION = "fp16" if sys.platform == "darwin" and requested == "fp16" else "fp32"
    stemcache.LIMIT = gb * stemcache.GIB
    return gb


class PrefsDialog(CredentialDialog):
    """Application preferences."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle(_("Настройки"))
        self.setMinimumWidth(660)
        st = QSettings()

        out, g = card(_("Сохранение"))
        self.next_to = QRadioButton(_("Рядом с исходным файлом"))
        self.to_dir = QRadioButton(_("В папку"))
        self.dir_l = QLabel(objectName="field")
        pick = QPushButton(_("Выбрать…"), objectName="small", clicked=self._pick)
        g.addWidget(self.next_to, 0, 0, 1, 3)
        g.addWidget(self.to_dir, 1, 0)
        g.addWidget(self.dir_l, 1, 1)
        g.addWidget(pick, 1, 2)
        self.group = QCheckBox(_("Раскладывать по папкам"))
        g.addWidget(self.group, 2, 0, 1, 3)
        levels = QHBoxLayout()
        levels.setContentsMargins(24, 0, 0, 0)
        self.levels = {}
        for key, title in OUT_LEVELS.items():
            box = QCheckBox(_(title), checked=pref_bool(key, True))
            box.toggled.connect(lambda on, k=key: self._save(k, on))
            self.levels[key] = box
            levels.addWidget(box)
        levels.addStretch()
        g.addLayout(levels, 3, 0, 1, 3)
        self.example = QLabel(objectName="field", wordWrap=True)
        g.addWidget(self.example, 4, 0, 1, 3)
        self.open_after = QCheckBox(_("Открывать папку после сохранения"), checked=pref_bool(OUT_REVEAL, True))
        self.open_after.toggled.connect(lambda on: self._save(OUT_REVEAL, on))
        g.addWidget(self.open_after, 5, 0, 1, 3)

        look, g2 = card(_("Внешний вид"))
        self.icon = QComboBox()
        for key, title in ICON_CHOICES.items():
            self.icon.addItem(_(title), key)
        self.icon.setCurrentIndex(list(ICON_CHOICES).index(icon_choice()))
        self.icon.currentIndexChanged.connect(self._icon)
        row(g2, _("Иконка программы"), self.icon)
        self.lang = QComboBox()
        for key, title in i18n.LANGUAGES.items():
            self.lang.addItem(_(title) if key == "system" else title, key)
        saved = st.value(LANG_KEY, "system")
        self.lang.setCurrentIndex(max(0, list(i18n.LANGUAGES).index(saved) if saved in i18n.LANGUAGES else 0))
        self.lang.currentIndexChanged.connect(self._lang)
        row(g2, _("Язык"), self.lang)
        self.lang_note = QLabel(_("Язык сменится после перезапуска программы"), objectName="field")
        self.lang_note.hide()
        g2.addWidget(self.lang_note, g2.rowCount(), 1)
        chords = parent.views["chords"]
        chord_label = _("Показывать аккорды")
        self.show_chords = Switch(chord_label, checked=chords.isChecked())
        self.show_chords.toggled.connect(chords.setChecked)
        chords.toggled.connect(self.show_chords.setChecked)
        row(g2, chord_label, self.show_chords)

        updates, update_grid = card(_("Обновления"))
        channel = QComboBox()
        channel.addItem("Stable", "stable")
        channel.addItem("Dev", "dev")
        channel.setCurrentIndex(channel.findData(st.value(UPDATE_CHANNEL_KEY, update.default_channel())))
        channel.currentIndexChanged.connect(lambda _i: parent._change_update_channel(channel.currentData()))
        row(update_grid, _("Канал обновлений"), channel)

        self.dir = st.value(OUT_DIR, "") or ""
        self.group.setChecked(pref_bool(OUT_GROUP, False))
        (self.to_dir if self.dir else self.next_to).setChecked(True)
        self.to_dir.toggled.connect(self._mode)
        self.group.toggled.connect(lambda on: self._save(OUT_GROUP, on))

        # Stems of songs already separated; the size gets counted off the UI thread
        cache, g3 = card(_("Кэш дорожек"))
        limit = configure_stem_cache()
        if sys.platform == "darwin":
            from .core import stemcache
            self.precision = QComboBox(accessibleName=_("Локальное разделение"))
            self.precision.addItem(_("Точный · FP32"), "fp32")
            self.precision.addItem(_("Быстрый · FP16"), "fp16")
            self.precision.setCurrentIndex(self.precision.findData(stemcache.PRECISION))
            self.precision.currentIndexChanged.connect(self._precision_changed)
            row(g3, _("Локальное разделение"), self.precision)
            hint = QLabel(_("Применяется к новым заданиям на Mac. У каждого режима свои дорожки в общем лимите кэша."),
                          objectName="field", wordWrap=True)
            g3.addWidget(hint, g3.rowCount(), 0, 1, 3)
        self.cache_l = QLabel(_("считаю…"), objectName="field", minimumWidth=190)
        self.cache_b = QPushButton(_("Очистить"), objectName="small", clicked=self._clear_cache, enabled=False)
        row(g3, _("Занимает"), self.cache_l, self.cache_b)
        self.cache_limit = QSpinBox(minimum=1, maximum=1024, value=limit,
                                    suffix=_(" ГБ"), keyboardTracking=False, accessibleName=_("Лимит кэша"))
        self.cache_limit.valueChanged.connect(self._limit_changed)
        row(g3, _("Лимит кэша"), self.cache_limit)
        g3.addWidget(QLabel(_("Песню, которую уже разделяли, программа открывает без нового разделения."),
                            objectName="field", wordWrap=True), g3.rowCount(), 0, 1, 2)
        self.pool = QThreadPool()
        self.pool.setMaxThreadCount(1)
        self.extra_cache = {}
        for key, title in (("playback", _("Звук для воспроизведения")), ("analysis", _("Анализ темпа"))):
            label = QLabel(objectName="field")
            clear = QPushButton(_("Очистить"), objectName="small", enabled=False)
            clear.clicked.connect(lambda _checked, k=key: self._inspect_extra(k, True))
            self.extra_cache[key] = label, clear
            row(g3, title, label, clear)
            self._inspect_extra(key)
        self._count_cache()

        self.pages = QStackedWidget()
        self.menu = QButtonGroup(self)
        rail = QFrame(objectName="saveRail")
        sidebar = QVBoxLayout(rail)
        sidebar.setContentsMargins(7, 9, 7, 9)
        sidebar.setSpacing(5)

        def page(name, icon, *cards):
            button = QPushButton(name, objectName="saveMode", checkable=True, autoDefault=False)
            button.setIcon(QIcon(part_icon(icon, self.palette().text().color(), 18)))
            button.setIconSize(QSize(18, 18))
            button.setCursor(Qt.PointingHandCursor)
            sidebar.addWidget(button)
            contents = QWidget()
            layout = QVBoxLayout(contents)
            layout.setContentsMargins(1, 1, 1, 1)
            for widget in cards:
                layout.addWidget(widget)
            layout.addStretch()
            scroll = QScrollArea(widgetResizable=True, frameShape=QFrame.NoFrame)
            scroll.setWidget(contents)
            self.menu.addButton(button, self.pages.addWidget(scroll))
            return button

        self.song_options = SongPreferences(parent)
        page(_("Песни"), "click", self.song_options).setChecked(True)
        page(_("Интерфейс"), "tracks", look)
        from .audio_setup import AudioSetup
        self.audio_setup = AudioSetup(parent)
        self.audio_page = page(_("Звук"), "speaker", self.audio_setup)
        self.audio_page.clicked.connect(self.audio_setup.load)
        page(_("Сохранение"), "save", out)
        performance, performance_grid = card(_("Производительность"))
        conserve = QCheckBox(_("Щадящий режим воспроизведения"), checked=pref_bool(RESOURCE_MODE_KEY, True))
        conserve.setToolTip(_("Тяжёлая подготовка звука выполняется, пока воспроизведение остановлено."))
        conserve.toggled.connect(parent._change_resource_mode)
        performance_grid.addWidget(conserve, 0, 0)
        diagnostics = QCheckBox(_("Диагностика производительности"), checked=metrics.enabled)
        diagnostics.setToolTip(_("Замеры за текущий сеанс попадут в отчёт об ошибке."))
        diagnostics.toggled.connect(metrics.enable)
        diagnostics.toggled.connect(lambda on: QSettings().setValue("performance/metrics", on))
        performance_grid.addWidget(diagnostics, 1, 0, 1, 2)
        counters = QLabel(objectName="field", wordWrap=True, textFormat=Qt.PlainText)
        performance_grid.addWidget(counters, 2, 0, 1, 2)

        def refresh_metrics():
            if metrics.enabled and counters.isVisible():
                counters.setText(metrics.summary(parent.player.dry if parent.play_start is not None else 0))

        copy_metrics = QPushButton(_("Копировать отчёт"))
        copy_metrics.clicked.connect(lambda: QApplication.clipboard().setText(
            metrics.report(parent.player.dry if parent.play_start is not None else 0)))
        diagnostics.toggled.connect(copy_metrics.setEnabled)
        copy_metrics.setEnabled(metrics.enabled)
        performance_grid.addWidget(copy_metrics, 3, 0)
        inspect = QPushButton(_("Диагностика звука"), enabled=metrics.enabled)
        inspect.clicked.connect(lambda: studio.sound_metrics(parent, self))
        diagnostics.toggled.connect(inspect.setEnabled)
        performance_grid.addWidget(inspect, 3, 1)
        monitor = QTimer(self, interval=1000, timeout=refresh_metrics)
        diagnostics.toggled.connect(counters.setVisible)
        diagnostics.toggled.connect(lambda on: monitor.start() if on else monitor.stop())
        counters.setVisible(metrics.enabled)
        if metrics.enabled:
            monitor.start()
        scale = QComboBox()
        for pct in SCALES:
            scale.addItem(f"{pct}%", str(pct))
        scale.setCurrentIndex(max(0, scale.findData(str(QSettings().value(SCALE_KEY, "100")))))
        scale.currentIndexChanged.connect(lambda _i: QSettings().setValue(SCALE_KEY, scale.currentData()))
        row(g2, _("Масштаб после перезапуска"), scale)
        page(_("Система"), "threshold", performance)
        page(_("Разделение и кэш") if sys.platform == "darwin" else _("Кэш"), "file", cache)
        page(_("Обновления"), "reset", updates)
        from .core import cloud

        if cloud_key():
            self.proxy_box, proxy_grid = card(_("Прокси для облака"))
            self.proxy_edit = QLineEdit(placeholderText="socks5://user:password@host:port",
                                        echoMode=QLineEdit.Password)
            self.proxy_note = QLabel(_("Оставь поле пустым, чтобы отключить SOCKS5."),
                                    objectName="field", wordWrap=True)
            self.proxy_read = Job(lambda _job: cloud.proxy_url())
            self.proxy_read.signals.done.connect(self._proxy_loaded)
            self.proxy_read.signals.failed.connect(self._proxy_unavailable)
            self.pool.start(self.proxy_read)
            proxy_save = QPushButton(_("Сохранить"), objectName="small", clicked=self._save_proxy)
            row(proxy_grid, "SOCKS5", self.proxy_edit, proxy_save)
            proxy_grid.addWidget(self.proxy_note, proxy_grid.rowCount(), 0, 1, 2)
            box, g4 = card(_("Ключ Count-In"))
            self.cloud = QCheckBox(_("Разделять песни на сервере Count-In"), checked=pref_bool(CLOUD_KEY, False))
            self.cloud.toggled.connect(self._cloud_toggled)
            g4.addWidget(self.cloud, 0, 0, 1, 2)
            g4.addWidget(QLabel(_("Перекрытие"), objectName="field"), 1, 0)
            self.overlap = QComboBox()
            for n, text in ((0, _("Авто · готовые дорожки")), (2, _("2 · быстрее")), (4, "4"), (8, _("8 · чище"))):
                self.overlap.addItem(text, n)
            self.overlap.setCurrentIndex(self.overlap.findData(cloud_overlap()))
            self.overlap.setToolTip(_("Авто сначала ищет готовые дорожки на компьютере, затем на сервере. Если их нет, запускает разделение 8×. Выбери 2×, 4× или 8× для точного совпадения качества. После облачного разделения другие пользователи с ключом и тем же файлом смогут скачать дорожки без расхода лимита."))
            self.overlap.currentIndexChanged.connect(lambda _i: QSettings().setValue(CLOUD_OVERLAP, self.overlap.currentData()))
            g4.addWidget(self.overlap, 1, 1)
            self.cloud_l = QLabel(_("проверяю ключ…"), objectName="field", wordWrap=True)
            g4.addWidget(self.cloud_l, 2, 0, 1, 2)
            self.music_l = QLabel(objectName="field", wordWrap=True)
            g4.addWidget(self.music_l, 3, 0, 1, 2)
            self.remove_key = QPushButton(_("Удалить ключ"), objectName="small", clicked=self._remove_key)
            g4.addWidget(self.remove_key, 4, 0, 1, 2, Qt.AlignLeft)
            policy = QComboBox()
            for name, value in ((_("Спросить"), "ask"), (_("Только облако"), "cloud"),
                                (_("Разделить локально"), "local")):
                policy.addItem(name, value)
            policy.setCurrentIndex(max(0, policy.findData(QSettings().value("cloud/fallback", "ask"))))
            policy.currentIndexChanged.connect(lambda _i: QSettings().setValue("cloud/fallback", policy.currentData()))
            row(g4, _("При ошибке облака"), policy)
            self.key_box = box
            self.cloud_page = page(_("Облако"), "speaker", box, self.proxy_box)
            self.cloud_job = Job(lambda _job: cloud.me())
            self.cloud_job.signals.done.connect(self._cloud_info)
            self.cloud_job.signals.failed.connect(self._cloud_refused)
            self.pool.start(self.cloud_job)
        sidebar.addStretch()
        self.menu.idClicked.connect(self.pages.setCurrentIndex)
        dialog = QVBoxLayout(self)
        body = QHBoxLayout()
        body.setSpacing(14)
        body.addWidget(rail)
        body.addWidget(self.pages, 1)
        dialog.addLayout(body, 1)
        dialog.addWidget(studio.close_button(self), 0, Qt.AlignLeft)
        self.resize(730, min(555, self.screen().availableGeometry().height() - 64))
        self._update()

    def _proxy_loaded(self, value):
        if not self.proxy_edit.isModified() and cloud_key():
            self.proxy_edit.setText(value)

    def _proxy_unavailable(self, _error):
        self.proxy_note.setText(_("Не удалось прочитать прокси из системного хранилища."))

    def _save_proxy(self):
        from .core import cloud

        if not cloud_key():
            return
        value = self.proxy_edit.text().strip()
        self.store(lambda: cloud.set_proxy_url(value), lambda: self._proxy_saved(value), self.proxy_note,
                   _("Не удалось сохранить прокси в системном хранилище."),
                   _("Введи адрес вида socks5://user:password@host:port."))

    def _proxy_saved(self, value):
        self.proxy_read.cancelled.set()
        self.proxy_edit.setText(value)
        self.proxy_note.setText(_("Прокси сохранён.") if value else _("SOCKS5 отключён."))

    def _save(self, key, value):
        QSettings().setValue(key, value)
        self._update()

    def _cloud_toggled(self, on: bool):
        """Takes effect at once: the cloud frees the local model, the local mode loads it again."""
        from .core import worker

        QSettings().setValue(CLOUD_KEY, on)
        if on:
            worker.separator().stop()
        else:
            warm_models()

    def _cloud_info(self, i: dict):
        self.cloud_l.setText(_("Ключ {name}: {used} из {limit} песен в этом месяце", name=i["name"], used=i["used"],
                               limit=i["limit"]))
        self.music_l.setText(_("Поиск музыки доступен: кнопка «Поиск музыки…» рядом с «Открыть…». Он работает и "
                               "при разделении на этом компьютере.") if i.get("music_search")
                             else _("Поиск музыки для этого ключа не включён."))

    def _remove_key(self):
        from .core import cloud

        if QMessageBox.question(self, _("Удалить ключ"), _("Удалить ключ Count-In с этого компьютера? Разделение "
                                "пойдёт на этом компьютере, поиск музыки пропадёт. Вернуть ключ можно, вставив "
                                "его снова.")) != QMessageBox.StandardButton.Yes:
            return
        if pref_bool(CLOUD_KEY, False):
            warm_models()
        self.store(lambda: cloud.set_key(None), self._removed, self.cloud_l, _("Нет доступа к системному хранилищу."))

    def _removed(self):
        QSettings().setValue(CLOUD_KEY, False)
        self.key_box.hide()
        self.proxy_box.hide()
        self.menu.button(0).click()
        self.cloud_page.hide()
        self.proxy_edit.clear()
        self.parent().check_music_access()

    def _cloud_refused(self, error: str):
        self.cloud_l.setText(_("Ключ не принят: {e}", e=error))

    def _inspect_extra(self, key, clear=False):
        from .core import playback_cache

        label, button = self.extra_cache[key]
        button.setEnabled(False)
        label.setText(_("считаю…"))
        task = Job(lambda job: (key, playback_cache.inspect_cache(key, clear)))
        task.signals.done.connect(self._extra_counted)
        self.pool.start(task)

    def _extra_counted(self, result):
        key, size = result
        label, button = self.extra_cache[key]
        label.setText(f"{size / 1e6:.1f} MB" if size else _("пусто"))
        button.setEnabled(size > 0)

    def _precision_changed(self, _index):
        QSettings().setValue(LOCAL_PRECISION, self.precision.currentData())
        configure_stem_cache()

    def _limit_changed(self, value):
        QSettings().setValue(CACHE_LIMIT, value)
        configure_stem_cache()  # Eviction runs on the next cache write, never during an edit.

    def _count_cache(self):
        from .core import stemcache

        self.cache_job = Job(lambda _job: stemcache.size())
        self.cache_job.signals.done.connect(self._cache_counted)
        self.pool.start(self.cache_job)

    def _cache_counted(self, result):
        size, songs = result
        self.cache_l.setText(_("{mb:.0f} МБ · песен: {n}", mb=size / 1e6, n=songs) if songs else _("пусто"))
        self.cache_b.setEnabled(songs > 0)

    def _clear_cache(self):
        from .core import stemcache

        self.cache_b.setEnabled(False)
        self.cache_l.setText(_("очищаю…"))
        self.cache_job = Job(lambda _job: (stemcache.clear(), stemcache.size())[1])
        self.cache_job.signals.done.connect(self._cache_counted)
        self.pool.start(self.cache_job)

    def _pick(self):
        d = QFileDialog.getExistingDirectory(self, _("Папка для сохранения"), self.dir or str(Path.home()))
        if d:
            self.dir = d
            self.to_dir.setChecked(True)
            self._mode(True)

    def _mode(self, to_dir: bool):
        if to_dir and not self.dir:
            self._pick()
            return
        QSettings().setValue(OUT_DIR, self.dir if to_dir else "")
        self._update()

    def _lang(self):
        QSettings().setValue(LANG_KEY, self.lang.currentData())
        self.lang_note.show()

    def _icon(self):
        QSettings().setValue(ICON_KEY, self.icon.currentData())
        apply_icon(QApplication.instance())

    def _update(self):
        to_dir = self.to_dir.isChecked() and bool(self.dir)
        self.dir_l.setText(self.dir_l.fontMetrics().elidedText(self.dir or _("не выбрана"), Qt.ElideMiddle, 300))
        self.dir_l.setToolTip(self.dir)
        self.group.setEnabled(to_dir)
        for box in self.levels.values():
            box.setEnabled(to_dir and self.group.isChecked())
        root, group = output_prefs()
        tags = {"artist": _("Исполнитель"), "album": _("Альбом"), "date": "2005"}
        folder = io.organized_dir(root, tags, *group) if root and group else root
        sample = io.output_path(Path(_("Песня") + ".mp3"), "mp3", {}, folder)
        shown = sample.relative_to(root) if folder else None
        self.example.setText(_("Пример: …/{path}", path=shown.as_posix()) if shown
                             else _("Файл ляжет рядом с исходником: {name}", name=sample.name))


# --- window ---

class Window(QMainWindow):
    updateFound = Signal(object)
    updateProgress = Signal(int)
    updateReady = Signal(object)

    def __init__(self):
        super().__init__()
        self.setWindowTitle(update.app_name(update.current_version()))
        self.setAcceptDrops(True)
        self.resize(1180, 780)

        self.current: Track | None = None
        self.info: io.AudioInfo | None = None
        self.pcm, self.sr = None, 0
        self.audio_work = AudioWork()
        self.conserve_resources = pref_bool(RESOURCE_MODE_KEY, True)
        self.audio_reserved = False
        self.pending_buffer = None
        self.wait_began = None
        self.wait_progress = None
        self.resource_timer = QTimer(self, interval=150, timeout=self._resource_wait_tick)
        self.stem_cache = None  # (first sample, stems) of the current track
        self.job: Job | None = None
        self.analysis_job: Job | None = None
        self.recent_source = {}
        self.analysis_pool = QThreadPool()
        self.analysis_pool.setMaxThreadCount(1)
        self.job_pool = QThreadPool()
        self.job_pool.setMaxThreadCount(1)
        self.preview_pool = QThreadPool()
        self.preview_pool.setMaxThreadCount(1)
        self.preview_task: Job | None = None
        self.preview_audio = {}
        self.full_preview_timer = QTimer(self, singleShot=True, interval=SPECULATIVE_DELAY_MS,
                                         timeout=self._prepare_full_preview)
        self.playback_cache_timer = QTimer(self, singleShot=True, interval=SPECULATIVE_DELAY_MS,
                                           timeout=self._write_playback_cache)
        self.playback_cache_pending = None
        self.playback_cache_job: Job | None = None
        self.playback_cache_pool = QThreadPool()
        self.playback_cache_pool.setMaxThreadCount(1)
        self.sep_job: Job | None = None  # whole-song separation started when a track opens
        self.sep_pool = QThreadPool()
        self.sep_pool.setMaxThreadCount(1)
        self.mix_pool = QThreadPool()  # backing, waveform peaks and pause search (mix_job)
        self.mix_pool.setMaxThreadCount(1)
        self.click_pool = QThreadPool()
        self.click_pool.setMaxThreadCount(1)
        self.click_job: Job | None = None
        self.lead_pool = QThreadPool()
        self.lead_pool.setMaxThreadCount(1)
        from PySide6.QtCore import QThread
        for pool in (self.analysis_pool, self.playback_cache_pool, self.sep_pool,
                     self.mix_pool, self.lead_pool):
            pool.setThreadPriority(QThread.LowPriority)
        if sys.platform == "win32":
            self.preview_pool.setThreadPriority(QThread.LowPriority)
        self.lead_job: Job | None = None
        self.lead_estimate: tuple[np.ndarray, np.ndarray] | None = None
        self.lead_preview: PreviewState | None = None
        self.mix_task = None
        self.mix_seq, self.mix_wanted = 0, (None, None, None)
        self.mix_pending = None
        self.mix_audio = {}
        self.stem_cache_checked = False
        self.after_sep: list = []  # actions that need the whole-song stems, run when they arrive
        self.player = Player()
        self.play_start = None
        self.ready_preview: PreviewState | None = None
        self.started_at = self.resume_library = None
        self.prefetch = self.preloaded = None
        self.routine = []
        self.routine_saved = None
        self.routine_advancing = False
        self.train_step, self.train_limit, self.train_laps, self.train_rest = 5, 100, TRAINER_LAPS, 0
        self.speed = 100  # playback and export speed in percent
        self.semis = 0  # transposition in semitones
        self.trainer_laps = 0  # loop passes counted for the speed trainer
        self.setlist: list[Path] = []  # songs opened together; N and P walk them
        self.resume_at = None  # song time a rebuilt preview carries on from
        self.preroll = False  # the pending preview starts with a bar of clicks before resume_at
        self.want_play = False  # a preview job is on its way to the speakers; Stop cancels that
        self.loop: tuple[float, float] | None = None  # song times played round while loop_on
        self.loop_on = False
        self.loop_rate: float | None = None
        self.trainer_steps = 0
        self.audition_end: float | None = None
        self.section_i = 0
        self.tempo_span = None  # an explicit selection, independent of the transport's stored loop
        self.job_shown = False  # the progress card shows only for jobs that take a while
        self.show_timer = QTimer(self, singleShot=True, interval=300, timeout=self._show_job)
        self.song_timer = QTimer(self, singleShot=True, interval=800, timeout=self._save_song)
        self.restoring = False  # a remembered song is being applied; nothing to save yet
        self.undo_stack: list = []  # earlier states of the track's edits (_edit_state), newest last
        self.redo_stack: list = []
        self.undo_base = None  # the state the next edit gets compared with
        self.undo_timer = QTimer(self, singleShot=True, interval=600, timeout=self._snap_undo)  # a drag is one step
        self.zones_pending = False  # a pause search waits for the running job
        self.models_warm = False  # the separation model starts loading with the first track
        self.backing_key, self.wave_source = None, None  # see _update_backing
        self.play_timer = QTimer(self, interval=16, timerType=Qt.PreciseTimer, timeout=self._tick)
        self.last_transport_paint = 0.
        self.last_saved: Path | None = None
        self.release = None
        self.staged: Path | None = None  # unpacked update waiting for a restart or quit
        self._update_busy = False

        self.updateFound.connect(self._update_found)
        self.updateProgress.connect(self._update_progress)
        self.updateReady.connect(self._update_ready)
        self.practice_data = {}
        self.practice_task = self.stage_view = None
        self.practice_timer = QTimer(self, singleShot=True, interval=850, timeout=self._practice_next)
        self._build_menu()
        self._build_body()
        self._show_recent()
        self._build_status()
        self._load_defaults()
        self._labels()
        self._enable()
        self.player.volume = output_volume()

        # Space plays from anywhere except text fields, so focus on a slider or checkbox does not swallow it.
        QApplication.instance().installEventFilter(self)

    def eventFilter(self, obj, e):
        if e.type() == QEvent.Show and isinstance(obj, QComboBox) and not isinstance(obj.itemDelegate(), ChoiceDelegate):
            obj.setItemDelegate(ChoiceDelegate(obj))
        if (e.type() == QEvent.KeyPress and e.key() in (Qt.Key_Left, Qt.Key_Right)
                and e.modifiers() in (Qt.ShiftModifier, Qt.ShiftModifier | Qt.AltModifier)
                and isinstance(obj, QWidget) and obj.window() is self
                and not isinstance(obj, (QLineEdit, QAbstractSpinBox, QComboBox, QSlider))
                and QApplication.activePopupWidget() is None and QApplication.activeModalWidget() is None
                and self.wave.sel):
            self._nudge_selection(bool(e.modifiers() & Qt.AltModifier), 1 if e.key() == Qt.Key_Right else -1)
            return True
        if (e.type() == QEvent.KeyPress and e.key() == Qt.Key_Escape and not e.modifiers()
                and not isinstance(obj, GainEdit)
                and isinstance(obj, QWidget) and obj.window() is self
                and QApplication.activeModalWidget() is None and QApplication.activePopupWidget() is None
                and self.wave.clear_selection()):
            return True
        if (e.type() == QEvent.KeyPress and e.key() == Qt.Key_Space and not e.isAutoRepeat()
                and not e.modifiers() and QApplication.activeModalWidget() is None
                and QApplication.activePopupWidget() is None and isinstance(obj, QWidget) and obj.window() is self):
            # Key events go to the focused widget first, so obj is what would type the space.
            if not isinstance(obj, (QLineEdit, QAbstractSpinBox)):
                self._play()
                return True
        front = QApplication.activeWindow()
        if (e.type() == QEvent.KeyPress and (e.key() in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Home, Qt.Key_L, Qt.Key_M, Qt.Key_I, Qt.Key_O,
                                                         Qt.Key_N, Qt.Key_P, Qt.Key_PageUp, Qt.Key_PageDown)
                                             or Qt.Key_1 <= e.key() <= Qt.Key_9)
                and not e.modifiers() and QApplication.activeModalWidget() is None
                and QApplication.activePopupWidget() is None
                and (front in (self, None) or not front.isVisible())  # not while Help is in front
                and not any(isinstance(x, (QLineEdit, QAbstractSpinBox, QSlider, QComboBox))
                            for x in (obj, QApplication.focusWidget()))):
            # Arrows walk the pauses, Home goes back to the count-in.
            if e.key() in (Qt.Key_I, Qt.Key_O):
                self._mark_boundary(int(e.key() == Qt.Key_O))
            elif e.key() == Qt.Key_L:
                self._transport_loop()
            elif e.key() == Qt.Key_M:
                self._add_marker()
            elif e.key() in (Qt.Key_N, Qt.Key_P):
                self._step_setlist(1 if e.key() == Qt.Key_N else -1)
            elif e.key() == Qt.Key_PageDown:  # page-turner pedals: right plays and stops, left plays again
                self._play()
            elif e.key() == Qt.Key_PageUp:
                self._replay()
            elif Qt.Key_1 <= e.key() <= Qt.Key_9:
                self._goto_marker(e.key() - Qt.Key_1)
            elif e.key() == Qt.Key_Home:
                self._to_start()
            else:
                self._jump_pause(-1 if e.key() == Qt.Key_Left else 1)
            return True
        return super().eventFilter(obj, e)

    # --- layout ---

    def _build_menu(self):
        mb = self.menuBar()
        file = mb.addMenu(_("Файл"))
        self.open_a = file.addAction(_("Открыть…"), QKeySequence.Open, self._open_dialog)
        self.library_a = file.addAction(_("Библиотека"), lambda: studio.library(self))
        self.music_a = file.addAction(_("Поиск музыки…"), self._open_music)
        self.music_a.setVisible(False)
        self.music_token = None
        self.music_dialog = None
        self.music_check = None
        self.recent_m = file.addMenu(_("Открыть недавние"))
        file.addSeparator()
        self.save_a = file.addAction(_("Сохранить"), QKeySequence.Save, self._save)
        self.close_a = file.addAction(_("Закрыть трек"), QKeySequence.Close, self._close_track)
        self.reveal_a = file.addAction(_("Показать сохранённый файл"), self._reveal)
        file.addSeparator()
        sets = file.addMenu(_("Сет-лист"))
        sets.addAction(_("Следующая песня сет-листа") + "\tN", lambda: self._step_setlist(1))
        sets.addAction(_("Предыдущая песня сет-листа") + "\tP", lambda: self._step_setlist(-1))
        self.match_a = file.addAction(_("Подогнать мою гитару…"), self._guitar_match)
        file.addSeparator()
        defaults = file.addMenu(_("Настройки песни"))
        defaults.addAction(_("Сохранить настройки как по умолчанию"), self._save_defaults)
        defaults.addAction(_("Вернуть настройки по умолчанию"), self._reset_settings)
        self.reset_song_a = defaults.addAction(_("Сбросить все настройки песни…"), self._reset_song)
        prefs = file.addAction(_("Настройки…"), QKeySequence.Preferences, self._prefs)
        prefs.setMenuRole(QAction.PreferencesRole)
        file.addSeparator()
        quit_a = file.addAction(_("Выход"), QKeySequence.Quit, QApplication.instance().quit)
        quit_a.setMenuRole(QAction.QuitRole)  # macOS moves it into the app menu

        # The keys after a tab show in the menu; the window's event filter handles them, so text fields keep them.
        edit = mb.addMenu(_("Правка"))
        edit.addAction(_("Отменить"), QKeySequence.Undo, self._undo)
        edit.addAction(_("Повторить"), QKeySequence.Redo, lambda: self._undo(redo=True))
        edit.addAction(_("История правок"), lambda: studio.changes(self))
        edit.addSeparator()
        edit.addAction(_("Начало выделения") + "\tI", lambda: self._mark_boundary(0))
        edit.addAction(_("Конец выделения") + "\tO", lambda: self._mark_boundary(1))
        self.fold_action = edit.addAction(_("Скрыть вырезы"))
        self.fold_action.setCheckable(True)
        self.fold_action.triggered.connect(self._fold_cuts)
        self.select_end_a = edit.addAction(_("Выделить до конца песни"), QKeySequence("Shift+End"), self._select_to_end)
        self.select_end_a.setEnabled(False)
        edit.addSeparator()
        self.import_gp_a = edit.addAction(_("Импортировать темпотрек из Guitar Pro…"), self._import_guitar_pro)
        self.import_gp_a.setEnabled(False)
        self.remove_gp_a = edit.addAction(_("Удалить импорт Guitar Pro…"), self._remove_guitar_pro)

        play = mb.addMenu(_("Воспроизведение"))
        self.play_a = play.addAction(_("Прослушать / Стоп") + "\t" + _("Пробел"), self._play)
        play.addAction(_("К отсчёту") + "\tHome", self._to_start)
        play.addAction(_("Предыдущая пауза") + "\t←", lambda: self._jump_pause(-1))
        play.addAction(_("Следующая пауза") + "\t→", lambda: self._jump_pause(1))
        play.addSeparator()
        play.addAction(_("Петля") + "\tL", self._transport_loop)
        trim_menu = play.addMenu(_("Обрезка"))
        self.trim = trim_menu.addAction(_("Обрезать тишину в начале"))
        self.trim.setCheckable(True)
        self.attack_trim = trim_menu.addAction(_("Обрезать до первой атаки…"), self._trim_to_attack)
        self.loop_count_a = play.addAction(_("Отсчёт перед каждым кругом"))
        self.loop_count_a.setCheckable(True)
        self.loop_count_a.toggled.connect(self._apply_loop)
        play.addSeparator()
        play.addAction(_("Играть сначала") + "\tPgUp", self._replay)
        play.addAction(_("Добавить метку части") + "\tM", self._add_marker)
        play.addAction(_("Перейти к такту…"), QKeySequence("Ctrl+G"), self._goto_bar)
        studio.menu(self, sets, play)
        play.addSeparator()
        self.trainer_a = play.addAction(_("Тренажёр скорости"))
        self.trainer_a.setCheckable(True)
        self.trainer_a.toggled.connect(self._reset_trainer)
        play.addAction(_("Медленнее"), QKeySequence("Ctrl+["), lambda: self._set_speed(self.speed - 5))
        play.addAction(_("Быстрее"), QKeySequence("Ctrl+]"), lambda: self._set_speed(self.speed + 5))

        view = mb.addMenu(_("Вид"))
        view.addAction(_("Приблизить"), QKeySequence.ZoomIn, lambda: self._zoom(0.5))
        view.addAction(_("Отдалить"), QKeySequence.ZoomOut, lambda: self._zoom(2.0))
        view.addAction(_("Весь трек"), QKeySequence("Ctrl+0"), self._zoom_fit)
        self.zoom_selection_a = view.addAction(_("Масштаб по выделению"), self._zoom_selection)
        self.zoom_selection_a.setEnabled(False)
        view.addSeparator()
        self.stage_a = view.addAction(_("Режим репетиции"), QKeySequence("F11"), self._rehearse)
        self.views = {}
        for key, text in (("colour", _("Волна по частотам")), ("chords", _("Аккорды")),
                          ("stems", _("Волны инструментов"))):
            option = view.addAction(text)
            option.setCheckable(True)
            option.setChecked(pref_bool("view/" + key, False))
            option.toggled.connect(lambda on, k=key: self._practice_toggle(k, on))
            self.views[key] = option

        if sys.platform == "darwin":
            win = mb.addMenu(_("Окно"))
            win.addAction(_("Свернуть"), QKeySequence("Ctrl+M"), self.showMinimized)
            win.addAction(_("Изменить масштаб окна"), lambda: self.showNormal() if self.isMaximized() else self.showMaximized())

        help_ = mb.addMenu(_("Справка"))
        about = help_.addAction(_("О программе Count-In"), self._about)
        about.setMenuRole(QAction.AboutRole)

        # ApplicationSpecificRole puts it into the app menu on macOS, under Settings, as macOS apps do.
        self.update_a = help_.addAction(_("Проверить обновления…"), self._update_action)
        self.update_a.setMenuRole(QAction.ApplicationSpecificRole)
        help_.addSeparator()
        help_.addAction(_("Справка Count-In"), QKeySequence.HelpContents, self._help)
        help_.addAction(_("Что нового"), lambda: self._whats_new(None))
        help_.addAction(_("Страница проекта"), lambda: QDesktopServices.openUrl(QUrl(site_url())))
        help_.addSeparator()
        help_.addAction(_("Сообщить о проблеме…"), lambda: run_dialog(ReportDialog(self)))

        if cloud.AVAILABLE:
            key_a = QAction(self, shortcut=QKeySequence("Ctrl+Alt+K"), triggered=self._cloud_key)
            key_a.setShortcutContext(Qt.ApplicationShortcut)
            self.addAction(key_a)

    def _header(self) -> QWidget:
        head = QWidget(objectName="header")
        h = QHBoxLayout(head)
        h.setContentsMargins(16, 4, 16, 3)
        h.setSpacing(8)
        self.song_card = song_card = QFrame(objectName="songCard")
        row = QHBoxLayout(song_card)
        row.setContentsMargins(10, 4, 10, 4)
        row.setSpacing(10)
        self.cover = AlbumCover()
        row.addWidget(self.cover)
        song = QVBoxLayout()
        song.setSpacing(1)
        self.title = QLabel("Count-In", objectName="title")
        self.title.setStyleSheet("font-size:18px;font-weight:600")
        self.subtitle = QLabel(objectName="artist", visible=False)
        self.album_l = QLabel(objectName="subtitle", visible=False)
        for label in (self.title, self.subtitle, self.album_l, self.warning):
            label.setTextFormat(Qt.PlainText)
            label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        song.addWidget(self.subtitle)
        song.addWidget(self.title)
        song.addWidget(self.album_l)
        song.addWidget(self.warning)
        self.warning.hide()
        row.addLayout(song, 1)

        recording = QFrame(objectName="console")
        info = QHBoxLayout(recording)
        info.setContentsMargins(14, 4, 8, 4)
        info.setSpacing(12)
        details = QVBoxLayout()
        details.setSpacing(4)
        details.setAlignment(Qt.AlignVCenter)
        clock = QLabel()
        clock.setPixmap(glyph("clock", QColor("#8995a6"), 16).pixmap(16, 16))
        self.length_l = QLabel("—", objectName="cardTitle")
        self.format_l = QLabel(objectName="fileFormat", textFormat=Qt.PlainText, visible=False)
        self._line(details, clock, self.length_l, self.format_l, None)
        self.file_l = QLabel("—", objectName="subtitle", textFormat=Qt.PlainText)
        details.addWidget(self.file_l)
        info.addLayout(details, 1)
        key = QFrame(objectName="songKey")
        key.setMinimumSize(76, 58)
        key_box = QVBoxLayout(key)
        key_box.setContentsMargins(10, 2, 10, 2)
        key_box.setSpacing(0)
        self.key_l = QLabel("—", alignment=Qt.AlignCenter)
        self.key_l.setStyleSheet("font-size:26px;font-weight:650")
        self.key_l.setToolTip(_("Тональность оценена по спектру всей песни, проверьте её на слух"))
        key_box.addWidget(self.key_l)
        key_box.addWidget(QLabel(_("Тональность"), objectName="subtitle", alignment=Qt.AlignCenter))
        info.addWidget(key, 0, Qt.AlignVCenter)
        output_card, output = self._panel()
        self.out_pct = QLabel(objectName="unit")
        self.out_pct.setToolTip(_("Громкость прослушивания"))
        self.out_volume = QSlider(Qt.Horizontal, minimum=0, maximum=100, minimumWidth=68,
                                  toolTip=_("Громкость прослушивания"), accessibleName=_("Громкость прослушивания"))
        self.out_volume.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        self.out_volume.setValue(round(output_volume() * 100))
        self.out_pct.setText(f"{self.out_volume.value()}%")
        self.out_volume.setFocusPolicy(Qt.TabFocus)
        self.speaker = MuteButton(self.out_volume, _("Выключить выход"))
        self.speaker.setObjectName("outputMute")
        self.speaker.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        self.speaker.setText("")
        self.speaker.setCursor(Qt.PointingHandCursor)
        self.speaker.setIconSize(QSize(20, 20))
        self.speaker.toggled.connect(self._speaker_icon)
        self.out_volume.valueChanged.connect(self._output_volume)
        self._speaker_icon()
        self.out_pct.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.out_pct.setFixedWidth(max(48, self.out_pct.fontMetrics().horizontalAdvance("100%") + 4))
        output.addStretch()
        self._line(output, self.speaker, self.out_volume, self.out_pct)
        self.output_meter = Meter()
        self._tint_channels()
        output.addWidget(self.output_meter)
        output.addStretch()
        output_card.setMinimumWidth(190)

        def tile(text, icon, action):
            b = QToolButton(objectName="fileTile", text=text, clicked=action)
            b.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
            b.setProperty("glyph", icon)
            b.setIcon(glyph(icon, self.palette().text().color(), 22))
            b.setIconSize(QSize(22, 22))
            b.setFixedHeight(60)
            b.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            b.setFocusPolicy(Qt.TabFocus)
            b.setCursor(Qt.PointingHandCursor)
            return b

        self.open_b = tile(_("Открыть"), "folder", self._open_dialog)
        self.open_b.setToolTip(_("Открыть аудиофайл или несколько песен для сет-листа."))
        self.open_b.setProperty("accent", True)
        self.library_b = tile(_("Библиотека"), "library", self.library_a.trigger)
        self.library_b.setToolTip(_("Все песни, недавние и скачанные файлы"))
        self.save_b = tile(_("Сохранить"), "save", self._save)
        self.save_b.setToolTip(_("Сохранить песню с текущими настройками") + " · " + QKeySequence(QKeySequence.Save).toString(QKeySequence.NativeText))
        self.music_b = tile(_("Поиск музыки…"), "play", self._open_music)
        self.music_b.setToolTip(_("Поиск музыки…"))
        self.music_b.hide()
        self.close_b = tile(_("Закрыть"), "close", self._close_track)
        self.close_b.setAccessibleName(_("Закрыть трек"))
        self.close_b.setToolTip(_("Закрыть трек") + " · " + QKeySequence(QKeySequence.Close).toString(QKeySequence.NativeText))
        files = QFrame(objectName="console")
        buttons = QGridLayout(files)
        buttons.setContentsMargins(8, 4, 8, 4)
        buttons.setSpacing(4)
        for i, button in enumerate((self.open_b, self.library_b, self.save_b, self.close_b)):
            buttons.setColumnStretch(i, 1)
            buttons.addWidget(button, 0, i)
        buttons.addWidget(self.music_b, 0, 4)
        for widget in (files, song_card, recording, output_card):
            widget.setFixedHeight(72)
        files.setMaximumWidth(492)
        # Reserve the format and time even on the drop page, so Close stays put.
        recording.setMinimumWidth(244)
        recording.setMaximumWidth(316)
        output_card.setMaximumWidth(320)
        h.addWidget(files, 29)
        h.addWidget(song_card, 32)
        h.addWidget(recording, 20)
        h.addWidget(output_card, 19)
        return head

    def _build_body(self):
        self.stack = QStackedWidget()
        drop_page = QWidget()
        dv = QVBoxLayout(drop_page)
        dv.setContentsMargins(40, 20, 40, 40)
        drop = ClickLabel(_("Перетащите сюда трек или щёлкните, чтобы выбрать\n\nmp3, FLAC, ALAC, WAV, AIFF, OGG, M4A"),
                          objectName="drop", alignment=Qt.AlignCenter, cursor=Qt.PointingHandCursor)
        drop.clicked.connect(self._open_dialog)
        drop.setToolTip(_("Открыть аудиофайл или несколько песен для сет-листа."))
        dv.addWidget(drop, 1)
        self.library_index = library.LibraryIndex(self)
        self.recent_box = library.RecentRow(self)
        dv.addWidget(self.recent_box)
        self.stack.addWidget(drop_page)
        self.stack.addWidget(self._editor())

        body = QWidget()
        v = QVBoxLayout(body)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.header = self._header()
        v.addWidget(self.header)
        v.addWidget(self.stack, 1)
        self.setCentralWidget(body)

    def _progress_panel(self) -> QWidget:
        """Progress of a blocking job in a card at the centre of the veiled waveform: what runs, why, how long,
        a tip and Cancel. Nothing in the window moves during a job."""
        panel = QWidget(objectName="progOverlay")
        box = QFrame(objectName="busyCard", fixedWidth=600)
        outer = QVBoxLayout(panel)
        outer.setAlignment(Qt.AlignCenter)
        outer.addWidget(box)
        shadow = QGraphicsDropShadowEffect(box, blurRadius=48, color=QColor(0, 0, 0, 70))
        shadow.setOffset(0, 12)
        box.setGraphicsEffect(shadow)
        v = QVBoxLayout(box)
        v.setAlignment(Qt.AlignCenter)
        v.setSpacing(4)
        self.prog_label = QLabel(objectName="progTitle", alignment=Qt.AlignCenter)
        self.prog_why = QLabel(objectName="progWhy", alignment=Qt.AlignCenter, wordWrap=True)
        self.prog_why.setFixedWidth(540)  # a fixed width lets the wrapped text get its full height
        self.progress = QProgressBar(textVisible=False, fixedHeight=8, fixedWidth=440)
        self.prog_eta = QLabel(objectName="progEta", alignment=Qt.AlignCenter)
        self.prog_phrase = QLabel(objectName="progPhrase", alignment=Qt.AlignCenter, wordWrap=True)
        self.prog_phrase.setFixedWidth(540)
        self.cancel_b = QPushButton(_("Отмена"), objectName="tool", clicked=self._cancel)
        self.cancel_b.setToolTip(_("Остановить текущую операцию"))
        self.cancel_b.setFocusPolicy(Qt.TabFocus)
        for w in (self.prog_label, self.prog_why):
            v.addWidget(w, 0, Qt.AlignHCenter)
        v.addSpacing(4)
        v.addWidget(self.progress, 0, Qt.AlignHCenter)
        v.addWidget(self.prog_eta, 0, Qt.AlignHCenter)
        v.addSpacing(2)
        v.addWidget(self.prog_phrase, 0, Qt.AlignHCenter)
        v.addSpacing(6)
        v.addWidget(self.cancel_b, 0, Qt.AlignHCenter)
        self.tip_timer = QTimer(self, interval=7000, timeout=self._next_tip)
        self.prog_panel = panel
        self._stage = None
        return panel

    def _next_tip(self):
        """A practical tip for every progress display; while the parts separate with a part turned down, a note
        that the pauses come only after it."""
        tip = True  # music lines are off until a better set is chosen
        text = keys(_(random.choice(TIPS)))
        if self.sep_job and self._full_stems() is None and self._filling() and self.settings().levels:
            text = _("Паузы найдём после разделения, без приглушённых дорожек")
        self.prog_phrase.setText(text)
        self.wave.busy.phrase.setText(text)
        self.wave.tips.set(text, tip)
        self.wave._place_overlay()

    # --- progress of analysis and background separation ---

    def show_busy(self, title: str, why: str, frac: float | None, eta: str, docked: bool = False):
        """Analysis or background separation in the large card at the centre of the waveform, or, when docked,
        in the capsule at its bottom with the tips card beside it. Both let clicks through to the waveform."""
        w = self.wave
        if not self.tip_timer.isActive():
            self._next_tip()
            self.tip_timer.start()
        w.busy.set(title, why, frac, eta)
        w.pill.ring.set(frac)
        w.pill.text.setText(title + (f"  ·  {frac:.0%}  ·  {eta}" if frac is not None else ""))

        # A part turned down before the parts exist: the waveform and the pauses wait for them, and the user
        # should see that rather than think the levels did nothing
        waiting = bool(self.sep_job and self._full_stems() is None and self.settings().levels)
        w.pill.note.setText("·  " + _("волна и паузы обновятся после разделения"))
        w.pill.note.setVisible(waiting)
        if waiting:
            w.busy.wait.setText(_("Волна и паузы без убранных инструментов появятся, когда закончится разделение"))
        w.busy.wait.setVisible(waiting or bool(self.after_sep))
        w.busy.setVisible(not docked)
        w.pill.setVisible(docked)
        self._show_tips()

    def _show_tips(self):
        """The tips card shows while anything runs: analysis, background separation or a blocking job."""
        w = self.wave
        w.tips_on = w.busy.isVisible() or w.pill.isVisible() or self.job is not None
        w._place_overlay()
        w.update()

    def changeEvent(self, e):
        if e.type() == QEvent.WindowStateChange and hasattr(self, "play_timer"):
            self.play_timer.setInterval(80 if self.isMinimized() and self.audition_end is None else 16)
            if not self.isMinimized() and self.play_start is not None:
                self.wave.update()
        if e.type() == QEvent.PaletteChange:  # light or dark appearance: redraw the glyphs in the new text colour
            if hasattr(self, "speaker"):
                self._speaker_icon()
                self._tint_channels()
            for b in self.findChildren(QAbstractButton):
                if b.property("glyph"):
                    b.setIcon(glyph(b.property("glyph"), self.palette().text().color(), b.iconSize().width()))
        super().changeEvent(e)

    def hide_busy(self):
        w = self.wave
        self.dock_timer.stop()
        self.busy_docked = False
        w.busy.hide()
        w.busy.wait.hide()
        w.pill.hide()
        if not self.job:
            self.tip_timer.stop()
        self._show_tips()

    def _dock_busy(self):
        """A few seconds into the separation the card folds into the capsule."""
        if not self.sep_job:
            return
        self.busy_docked = True
        self.wave.busy.hide()
        self.wave.pill.show()
        self._show_tips()

    def _undock_busy(self):
        """The capsule opens back into the card for a few seconds."""
        self.busy_docked = False
        self.wave.pill.hide()
        self.wave.busy.show()
        self._show_tips()
        self.dock_timer.start()

    # --- transport and navigation ---

    def _transport(self) -> QWidget:
        """Playback, speed and pitch controls under the overview."""
        bar = QFrame(objectName="transport")
        h = QHBoxLayout(bar)
        h.setContentsMargins(10, 3, 10, 3)
        h.setSpacing(4)
        self.play_b = glyph_button("play", _("Пробел"), self._play, "tplay", on_accent(QApplication.instance()))
        for b in (glyph_button("start", _("К отсчёту (Home)"), self._to_start),
                  glyph_button("prev", _("Предыдущая пауза (←)"), lambda: self._jump_pause(-1)),
                  self.play_b,
                  glyph_button("next", _("Следующая пауза (→)"), lambda: self._jump_pause(1))):
            h.addWidget(b)
        self.loop_b = glyph_button("loop", _("Петля"), self._transport_loop)
        self.loop_b.setCheckable(True)
        self.loop_b.setEnabled(False)
        h.addWidget(self.loop_b)
        h.addSpacing(8)
        lcd = QFrame(objectName="lcd")
        lh = QHBoxLayout(lcd)
        lh.setContentsMargins(9, 3, 9, 3)
        lh.setSpacing(6)
        self.lcd_time = practice_view.TransportTime(objectName="lcdTime", alignment=Qt.AlignCenter)
        self.lcd_time.setToolTip(_("Время песни"))
        # Qt's macOS "monospace" alias can resolve to the proportional system font.
        clock_font = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        if sys.platform == "darwin":
            clock_font.setFamily("Menlo")
        elif sys.platform == "win32":
            clock_font.setFamily("Consolas")
        self.lcd_time.setStyleSheet(f'font-family:"{clock_font.family()}"')
        self.lcd_time.setTextFormat(Qt.PlainText)
        lcd.setToolTip(_("Время воспроизведения. Отрицательное значение показывает, сколько осталось до начала песни."))
        lh.addWidget(self.lcd_time)
        self.lcd_divider = QFrame(objectName="lcdDivider")
        lh.addWidget(self.lcd_divider)
        self.lcd_info = QVBoxLayout()
        self.lcd_info.addStretch()
        self.lcd_bar = QLabel(objectName="lcdSub", alignment=Qt.AlignLeft | Qt.AlignVCenter)
        self.lcd_pulse = practice_view.TransportPulse()
        self.lcd_info.addWidget(self.lcd_bar)
        self.lcd_info.addWidget(self.lcd_pulse)
        self.lcd_info.addStretch()
        lh.addLayout(self.lcd_info)
        h.addWidget(lcd)
        h.addStretch()
        presets = QFrame(objectName="presets")
        speeds = QHBoxLayout(presets)
        speeds.setContentsMargins(3, 3, 3, 3)
        speeds.setSpacing(2)
        self.speed_presets = {}
        for pct in SPEED_PRESETS:
            button = QPushButton(f"{pct}%", objectName="percent", checkable=True,
                                 checked=self.speed == pct, focusPolicy=Qt.TabFocus)
            button.clicked.connect(lambda _on, value=pct: self._set_speed(value))
            self.speed_presets[pct] = button
            button.setToolTip(f"{_('Скорость')} · {pct}%")
            speeds.addWidget(button)
        h.addWidget(presets)
        h.addSpacing(10)
        h.addWidget(glyph_button("minus", _("Медленнее на 1%"), lambda: self._set_speed(self.speed - 1), "round"))
        self.speed_spin = QSpinBox(minimum=50, maximum=150, value=self.speed, suffix="%",
                                   keyboardTracking=False, accessibleName=_("Скорость"))
        self.speed_spin.setAlignment(Qt.AlignCenter)
        self.speed_spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.speed_spin.setFrame(False)
        self.speed_spin.lineEdit().setMinimumWidth(76)
        self.speed_spin.lineEdit().setStyleSheet("background:transparent;border:none;padding:0;")
        self.speed_spin.setToolTip(_("Скорость прослушивания и сохранения. Тон не меняется, отсчёт и хай-хэт встают на замедленную сетку. Ниже 80% звук размывается, но разбирать ноты это не мешает."))
        self.speed_spin.valueChanged.connect(self._set_speed)
        self.speed_spin.editingFinished.connect(self.speed_spin.clearFocus)
        h.addWidget(self.speed_spin)
        h.addWidget(glyph_button("plus", _("Быстрее на 1%"), lambda: self._set_speed(self.speed + 1), "round"))
        self.speed_bpm_l = QLabel(objectName="lcdSub", toolTip=_("Темп с учётом скорости"))
        h.addWidget(self.speed_bpm_l)
        h.addStretch()
        help_b = QPushButton("?", objectName="tbtn", clicked=self._help, toolTip=_("Справка Count-In"))
        help_b.setFocusPolicy(Qt.TabFocus)

        h.addWidget(QLabel(_("Тон"), objectName="groupTitle"))
        h.addSpacing(4)
        h.addWidget(glyph_button("minus", _("На полтона ниже"), lambda: self._set_semis(self.semis - 1), "round"))
        self.semis_l = QLabel("0", objectName="chipText", alignment=Qt.AlignCenter, minimumWidth=32)
        self.semis_l.setToolTip(_("Сдвиг тона в полутонах, темп не меняется. −1 подходит для строя Eb, −2 для строя D. Сохранённый файл тоже сдвигается."))
        h.addWidget(self.semis_l)
        h.addWidget(glyph_button("plus", _("На полтона выше"), lambda: self._set_semis(self.semis + 1), "round"))
        h.addSpacing(12)
        h.addWidget(help_b)
        return bar

    def _size_transport(self, large):
        if getattr(self, "_large_transport", None) == large:
            return
        self._large_transport = large
        self.lcd_divider.setFixedSize(1, 34 if large else 25)
        self.lcd_info.setSpacing(6 if large else 3)
        self.lcd_pulse.setFixedHeight(5 if large else 4)
        row = self.transport.layout()
        row.setContentsMargins(12, 8 if large else 4, 12, 8 if large else 4)
        row.setSpacing(8 if large else 2)
        self.transport.setStyleSheet("""
            QPushButton#tbtn, QPushButton#round {
                min-width:50px; max-width:50px; min-height:50px; max-height:50px; border-radius:25px; font-size:19px; }
            QPushButton#tplay { min-width:68px; max-width:68px; min-height:68px; max-height:68px; border-radius:34px; }
            QFrame#presets { border-radius:25px; }
            QPushButton#percent { min-width:58px; min-height:44px; border-radius:22px; font-size:18px; }
            #lcdTime { font-size:25px; }
            #groupTitle, #lcdSub { font-size:16px; }
            #chipText { font-size:21px; }
        """ if large else "")
        for b in self.transport.findChildren(GlyphButton):
            size = (32 if b is self.play_b else 24) if large else 18
            b.setIconSize(QSize(size, size))
            if kind := b.property("glyph"):
                b.setIcon(glyph(kind, self.palette().text().color(), size))
        self.play_b.setIcon(glyph(self.play_b.property("playState") or "play", on_accent(QApplication.instance()),
                                  self.play_b.iconSize().width()))
        width, height = (100, 50) if large else (76, 36)
        self.speed_spin.setFixedSize(width, height)
        self.speed_spin.lineEdit().setMinimumWidth(width)
        self.speed_spin.setStyleSheet(
            f"QSpinBox {{border:1px solid #658edd;border-radius:{height // 2}px;font-size:{21 if large else 17}px;"
            "font-weight:600;padding:0;background:rgba(64,133,245,.08)}")
        self.transport.ensurePolished()
        # Reserve the longest readouts before sizing the scroll area. Crossing its
        # scrollbar threshold would change the height available to the waveform.
        for label, samples in (
            (self.lcd_time, ("−00:00.00\u2007",)),
            (self.lcd_bar, (_("отсчёт"), _("такт {n}", n=888))),
            (self.speed_bpm_l, (_("→ {bpm} BPM", bpm="888.8"),)),
        ):
            label.ensurePolished()
            label.setFixedWidth(max(label.fontMetrics().horizontalAdvance(s) for s in samples) + 4)
        self.transport.layout().activate()
        self.transport_strip.setFixedHeight(self.transport.sizeHint().height() + 2)

    def _step_setlist(self, d: int):
        t = self.current
        if not self.setlist:
            self.status.setText(_("Чтобы собрать сет-лист, откройте или перетащите несколько песен сразу"))
            return
        i = self.setlist.index(t.path) if t and t.path in self.setlist else -1
        j = i + d
        if 0 <= j < len(self.setlist) and not self.job:
            self.open_files([self.setlist[j]])
            self.status.setText(_("Сет-лист: песня {i} из {n}", i=j + 1, n=len(self.setlist)))

    def _replay(self):
        """From the loop start, the playhead or the count-in again, with the count-in bar before a mid-song start."""
        at = self.loop[0] if self.loop_on and self.loop else self.wave.play_t
        if at is None:
            self._stop()
            self._play()
        else:
            self._play_at(at, preroll=True)

    def _here(self) -> float | None:
        w = self.wave
        return w.cursor_t if w.cursor_t is not None else w.play_t

    def _set_markers(self, markers: list):
        t = self.current
        t.markers = sorted(markers)
        if imported := t.guitar_import:
            owned = set(t.markers)
            t.guitar_import = replace(imported, markers=tuple(mark for mark in imported.markers if mark in owned))
        self.wave.markers = t.markers
        self._enable_tempo_reset()
        self._song_changed()
        self.wave.update()

    def _move_marker(self, i, at):
        t = self.current
        if t and 0 <= i < len(t.markers) and not self.job:
            self._snap_undo()
            markers = list(t.markers)
            markers[i] = (min(t.duration, max(0., at)), markers[i][1])
            self._set_markers(markers)
            self._snap_undo()

    def _add_marker(self):
        """A named section at the play position: keys 1–9 jump to the first nine."""
        t, at = self.current, self._here()
        if not (t and t.analysis) or at is None:
            self.status.setText(_("Щёлкните по волне, где начинается часть, и добавьте метку"))
            return
        name, ok = QInputDialog.getText(self, _("Метка части"), _("Название части:"),
                                        text=_("Часть {n}", n=len(t.markers) + 1))
        if ok and name.strip():
            self._set_markers(t.markers + [(float(at), name.strip())])

    def _marker_menu(self, i: int):
        t = self.current
        menu = QMenu()
        rename, delete = menu.addAction(_("Переименовать…")), menu.addAction(_("Убрать метку"))
        chosen = menu.exec(QCursor.pos())
        at, name = t.markers[i]
        if chosen is rename:
            new, ok = QInputDialog.getText(self, _("Метка части"), _("Название части:"), text=name)
            if ok and new.strip():
                self._set_markers(t.markers[:i] + [(at, new.strip())] + t.markers[i + 1 :])
        elif chosen is delete:
            self._set_markers(t.markers[:i] + t.markers[i + 1 :])

    def _goto_marker(self, i: int):
        t = self.current
        if t and i < len(t.markers):
            self._go_to(t.markers[i][0])

    def _goto_bar(self):
        t = self.current
        if not (t and t.bars):
            return
        n, ok = QInputDialog.getInt(self, _("Перейти к такту"), _("Номер такта:"), 1, 1, len(t.bars))
        if ok:
            self._go_to(t.bars[n - 1].start)

    def _go_to(self, at: float):
        w = self.wave
        w.set_playhead(at, snap=False)
        span = w.v1 - w.v0
        w.show_range(at - 0.1 * span, at + 0.9 * span)
        if self.play_start is not None or self.want_play:
            self._play_at(at, preroll=True)

    def _switch_mix(self, name, solo, on, exclusive=False):
        if not self.restoring:
            self.ab.setChecked(False)
        muted = self._muted_parts()
        selected = {k for k, b in self.solo_b.items() if b.isChecked()}
        if exclusive:
            if self.take_panel is not None:
                self.take_panel.exclusive_mix(solo)
            if solo:
                selected = {name}
                muted.discard(name)
            else:
                muted = self.parts.keys() - {name}
                selected.clear()
        elif on:
            (muted if solo else selected).discard(name)
        self._set_switches(muted, selected)

    def _muted_parts(self):
        return {k for k, b in self.mute_b.items() if b.isChecked()}

    def _stored_levels(self):
        return {k: self.last_levels.get(k, 0) if s.value() == MUTE else s.value()
                for k, s in self.parts.items()}

    def _restore_levels(self, levels, muted, selected=(), before=()):
        # Older songs used the bottom slider position for mute. Named mixes
        # also stored the last audible dB value in channel order.
        old = dict(zip(self.parts, before))
        muted = set(muted)
        for k, s in self.parts.items():
            if k not in levels:
                continue
            value = int(levels[k])
            if value <= MUTE:
                muted.add(k)
                value = old.get(k, 0)
            with QSignalBlocker(s):
                s.setValue(max(MUTE + 1, value))
            self.last_levels[k] = s.value()
            self.bottomed.discard(k)
        self._set_switches(muted, selected)

    def _set_switches(self, muted, selected=()):
        """Apply a single mix revision, including group operations and saved mixes."""
        previous = self.player.solo
        old_gains = self.player.gains
        for name, slider in self.parts.items():
            for button, state in ((self.mute_b[name], name in muted), (self.solo_b[name], name in selected and name not in muted)):
                with QSignalBlocker(button):
                    button.setChecked(state)
            if name not in muted and slider.value() == MUTE:
                with QSignalBlocker(slider):
                    slider.setValue(self.last_levels.get(name, 0))
                self.bottomed.discard(name)
        self._sync_gains()
        self._labels()
        self._dim_channels()
        changed = {k for k, g in self.player.gains.items() if g != old_gains.get(k, 1.)}
        if changed:
            self._song_changed()
            if changed - {"click"}:
                self.zone_timer.start()
        if self.restoring:
            return
        if not ((self.player.solo - previous) - {"click"}):
            if changed - {"click"} and self.play_start is not None and self._needs_parts(self.settings()):
                if not self._activate_mix() and not self.player.src[1].keys() - {"click"}:
                    self._request_parts()
            return
        if self._activate_mix():
            return
        if self._request_parts():
            return
        if not self.player.src[1].keys() - {"click"} and self.play_start is not None:
            self._restart_preview(separate=True)  # the playing preview has no parts yet
        elif self._full_stems() is None and not self.sep_job:
            self.status.setText(_("Соло заработает, когда песня разделится на дорожки"))

    def _set_semis(self, n: int):
        """Transposition in semitones, −6..+6; a playing preview carries on in the new key."""
        n = int(np.clip(n, -6, 6))
        if n == self.semis:
            return
        self.semis = n
        self._practice_display()
        self._song_changed()
        self.semis_l.setText(f"{n:+d}".replace("-", "−") if n else "0")
        self._show_detector()
        self._restart_preview()

    def _set_speed(self, pct: int):
        """Playback and export speed in percent, 50..150; a playing preview carries on at the new speed."""
        pct = int(np.clip(pct, 50, 150))
        with QSignalBlocker(self.speed_spin):
            self.speed_spin.setValue(pct)
        for speed, button in self.speed_presets.items():
            button.setChecked(speed == pct)
        if pct == self.speed:
            return
        self.speed = pct
        self._song_changed()
        if self.current and not self.restoring:
            self._refresh()
            self._restart_preview()

    def _speed_bpm(self, at=None):
        t = self.current
        if t is None or not t.bpm:
            self.speed_bpm_l.clear()
            return
        at = self._here() if at is None else at
        if self.loop_on and self.loop and (at is None or not self.loop[0] <= at < self.loop[1]):
            at = self.loop[0]
        at = t.t0 if at is None else at
        section = t.sections[tempo.index(t.sections, at)] if t.sections else None
        bpm = section.bpm if section else t.bpm
        if self.play_start is not None and self.ready_preview:
            state = self.ready_preview
            rate = state.clock.rate_at(at) if state.clock else state.sound[0]
        else:
            rate = edit_clock(t, self._playback_settings()).rate_at(at)
        stamp = (bpm, rate)
        if stamp != getattr(self, "_speed_stamp", None):
            self._speed_stamp = stamp
            text = QLocale().toString(bpm * rate, "f", 1)
            self.speed_bpm_l.setText(_("→ {bpm} BPM", bpm=text))

    def _nav_changed(self):
        """Update the position and effective tempo on the transport clock."""
        w = self.wave
        t = w.cursor_t if w.cursor_t is not None else w.play_t
        if t is None:
            t = w.first_click() if self.count_enabled.isChecked() else 0.
        if self.current and self.current.analysis:
            self._speed_bpm(t)
        bar = w._bar_at(t)
        # Reserve the sign cell even at zero so crossing the downbeat never shifts the digits.
        shown = self.session_status[1] if self.session_status else t
        self.lcd_time.setText(("−" if shown < 0 else "\u2007") + fmt_time(abs(shown))[:-1] + "\u2007")
        self._practice_clock(t, bar)
        session = self.take_panel is not None and (self.take_panel.capturing() or
                    (self._take_mode == "reamp" and self.take_panel.busy()))
        icon = "stop" if self.play_start is not None or session else "play"
        if icon != self.play_b.property("playState"):  # this runs on every playback tick
            self.play_b.setProperty("playState", icon)
            self.play_b.setIcon(glyph(icon, on_accent(QApplication.instance()), self.play_b.iconSize().width()))
        w.overview.follow_cursor(t)

    def _jump_pause(self, d: int):
        """Previous (-1) or next (+1) pause from the current one, or from the play position."""
        w = self.wave
        if not w.zones:
            return
        if w.current_zone is not None:
            i = w.current_zone + d
        else:
            t = w.cursor_t if w.cursor_t is not None else w.play_t if w.play_t is not None else 0.0
            starts = [zn.bounds(w.bars, z)[0] for z in w.zones]
            i = sum(a <= t for a in starts) - (1 if d < 0 else 0)
        self._go_pause(int(np.clip(i, 0, len(w.zones) - 1)))

    def _go_pause(self, i: int):
        """Makes pause i the current one, brings it into view and plays from the bar before it."""
        w = self.wave
        z = w.zones[i]
        a, b = zn.bounds(w.bars, z)
        w.current_zone, w.play_t = i, w.bars[max(z.first - 1, 0)].start
        span = max(w.v1 - w.v0, (b - a) * 1.6)
        w.show_range((a + b - span) / 2, (a + b + span) / 2)
        self._nav_changed()
        self._play_at(w.play_t)

    def _to_start(self):
        """Back to the count-in: Play starts from it again."""
        w, t = self.wave, self.current
        self._stop()
        w.play_t, w.current_zone = None, None
        if t and t.analysis:
            if self.loop_on:
                self.loop_on = False
                self._reset_trainer()
                self._apply_loop()
                self._refresh()
            lead = min((c.time for c in w.clicks), default=t.t0) if self.count_enabled.isChecked() else 0.
            w.play_t = lead
            w.show_range(lead - 1.0, lead - 1.0 + (w.v1 - w.v0))
        self._nav_changed()

    def _zoom(self, k: float):
        w = self.wave
        mid = w._display(w.cursor_t) if w.cursor_t is not None else (w._display(w.v0) + w._display(w.v1)) / 2
        half = min(max(w._display_span() * k, 0.3), max(w.duration + 10, 10)) / 2
        w.show_range(w._source(mid - half), w._source(mid + half))

    def _zoom_fit(self):
        self.wave.show_range(self.wave.first_click() - 1.0, self.wave.duration + 1.0)

    def _help(self):
        """The user guide on the site, in the app's language."""
        QDesktopServices.openUrl(QUrl(site_url("guide/")))

    # --- tempo card ---

    def _tempo_card(self) -> QWidget:
        """Keep tempo controls together regardless of the width of the panel."""
        self.bpm_spin = TempoSpin(decimals=2, minimum=30, maximum=320, singleStep=0.1)
        self.bpm_spin.setKeyboardTracking(False)
        self.bpm_spin.valueChanged.connect(self._bpm_edited)
        spin, size, width = self.bpm_spin, 36, 150
        spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
        spin.setAlignment(Qt.AlignCenter)

        # Plain numbers until clicked: no focus by tab or on start, so no blinking cursor while working
        # elsewhere; Enter or a click elsewhere drops the focus again.
        spin.setFocusPolicy(Qt.ClickFocus)
        spin.editingFinished.connect(spin.clearFocus)

        # A frameless field with its font set in code: a style sheet border on a spin box without buttons
        # leaves its text field a few pixels wide.
        spin.setFrame(False)

        # The native macOS field still draws its own box and focus ring around the text; a transparent inner
        # field drops both, and a soft fill shows where the typing goes.
        spin.setAttribute(Qt.WA_MacShowFocusRect, False)
        spin.lineEdit().setAttribute(Qt.WA_MacShowFocusRect, False)
        spin.setStyleSheet("QDoubleSpinBox { background: transparent; border: none; padding: 0; margin: 0; }"
                           "QDoubleSpinBox QLineEdit { background: transparent; border: none; border-radius: 8px; }"
                           "QDoubleSpinBox QLineEdit:hover, QDoubleSpinBox QLineEdit:focus "
                           "{ background: rgba(127,127,127,0.13); }")
        spin.lineEdit().setMinimumWidth(width - 4)  # a styled spin box would squeeze its text field
        font = QFont(self.font())
        font.setPixelSize(size)
        font.setWeight(QFont.DemiBold)
        spin.setFont(font)
        spin.setFixedSize(width, max(24, int(size * 1.35)))
        spin.lineEdit().setStyleSheet("background: transparent;")

        panel, v = self._panel()
        self.meter_seg = Choice([(m, m) for m in rd.METERS], "4/4")
        self.meter_seg.setAccessibleName(_("Размер участка"))
        self.meter_seg.setToolTip(_("Размер участка"))
        self.bpm_spin.setToolTip(_("Ввести темп участка в ударах в минуту."))
        self.meter_seg.changed.connect(self._meter_changed)
        self.imported_meter_l = QLabel(objectName="field", visible=False)
        self.beat_note = QPushButton("⚠ " + _("Доля 1"), objectName="beatNote", visible=False)
        self.beat_note.setFixedHeight(24)
        self.beat_note.setAccessibleName(_("Первая доля и темп"))
        note_menu = QMenu(self.beat_note)
        self.beat_note.setMenu(note_menu)
        self.note_text = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.note_text.setFixedWidth(308)
        self.note_text.setMargin(12)
        detail = QWidgetAction(note_menu)
        note_panel = QWidget()
        note_layout = QVBoxLayout(note_panel)
        note_layout.addWidget(self.note_text)
        self.show_first_b = QPushButton(_("Показать первую долю"), clicked=lambda: self._inspect_beat())
        note_layout.addWidget(self.show_first_b)
        self.grid_rows = []
        self.grid_comparison = QTextBrowser(visible=False, openLinks=False)
        self.grid_comparison.anchorClicked.connect(lambda url: self._inspect_beat(int(url.fragment())))
        note_menu.aboutToShow.connect(self._show_grid_comparison)
        self.grid_comparison.setAccessibleName(_("Сравнение сеток"))
        self.grid_comparison.setFixedWidth(350)
        note_layout.addWidget(self.grid_comparison)
        note_layout.addWidget(studio.close_button(note_menu), 0, Qt.AlignLeft)
        detail.setDefaultWidget(note_panel)
        note_menu.addAction(detail)
        self._line(v, QLabel(_("Темп"), objectName="cardTitle"), self.beat_note, None, self.meter_seg, self.imported_meter_l,
                   self._icon_button("reset", _("Вернуть темп, найденный детектором"), self._reset_tempo))
        v.addStretch(1)
        value = QWidget()
        digits = QVBoxLayout(value)
        digits.setContentsMargins(0, 0, 0, 0)
        digits.setSpacing(0)
        digits.addWidget(self.bpm_spin)
        digits.addWidget(QLabel("BPM", objectName="unit", alignment=Qt.AlignCenter))
        self._line(v, None, glyph_button("minus", _("Уменьшить темп участка"), self.bpm_spin.stepDown, "round"),
                   value, glyph_button("plus", _("Увеличить темп участка"), self.bpm_spin.stepUp, "round"), None)
        half = QPushButton("÷2", objectName="ratio", clicked=lambda: self._scale_bpm(.5))
        twice = QPushButton("×2", objectName="ratio", clicked=lambda: self._scale_bpm(2.))
        half.setToolTip(_("Уменьшить темп вдвое"))
        twice.setToolTip(_("Удвоить темп"))
        for b in (half, twice):
            b.setFixedSize(44, 44)
        v.addStretch(1)
        tap = QPushButton("Tap Tempo", objectName="tapMain", clicked=self._tap,
                          toolTip=_("Настучать темп пробелом под играющую песню"))
        tap.setFixedSize(144, 51)
        self._line(v, None, half, tap, twice, None)
        v.addStretch(1)
        return panel

    @staticmethod
    def _panel():
        panel = QFrame(objectName="console")
        v = QVBoxLayout(panel)
        v.setContentsMargins(10, 4, 10, 4)
        v.setSpacing(2)
        return panel, v

    @staticmethod
    def _line(v, *widgets):
        row = QHBoxLayout()
        row.setSpacing(5)
        for w in widgets:
            if w is None:
                row.addStretch()
            else:
                row.addWidget(w)
        v.addLayout(row)
        return row

    def _level_line(self, layout, slider, value, title=None):
        text = QLabel(title or _("Громкость"), objectName="field")
        text.setFixedWidth(max(100, text.fontMetrics().horizontalAdvance(_("Порог тишины")) + 6))
        value.setFixedWidth(62)
        value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        if isinstance(slider, GainSlider):
            slider.setToolTip(slider.accessibleName() + ". " + _("Двойной щелчок возвращает 0 дБ."))
        text.setToolTip(slider.toolTip())
        self._line(layout, text, slider, value)

    def _tool_strip(self, content):
        strip = QScrollArea(widgetResizable=True, frameShape=QFrame.NoFrame)
        strip.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        strip.setWidget(content)
        strip.setFixedHeight(content.sizeHint().height() + 2)
        strip.horizontalScrollBar().rangeChanged.connect(
            lambda _a, b: strip.setFixedHeight(content.sizeHint().height() + 2 +
                                                (strip.horizontalScrollBar().sizeHint().height() if b else 0)))
        return strip

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "reveal_b"):
            self.reveal_b.setText(self.reveal_b.accessibleName() if event.size().width() >= 1120 else "")
        if hasattr(self, "header"):
            compact = event.size().width() < 1340
            self.selection_time.setVisible(event.size().width() >= 1660)
            tight = event.size().width() < 1420
            if tight != getattr(self, "_compact_edits", None):
                self._compact_edits = tight
                margin = 2 if tight else 4
                self.edit_tools.layout().setContentsMargins(6, margin, 6, margin)
                self.edit_tools.setStyleSheet(
                    "QWidget#editTools QPushButton#tool {padding:5px 4px;}" if tight else "")
            if compact != getattr(self, "_compact_footer", False):
                self._compact_footer = compact
                self.mix_footer.setSpacing(3 if compact else 5)
                self.mixer.setStyleSheet("""
                    QLabel#leadTitle { font-size:13px; }
                    QLabel#leadStatus { font-size:11px; }
                    QPushButton#clearMix { font-size:12px; padding:0 3px; }
                """ if compact else "")
            for title in self.transport.findChildren(QLabel, "groupTitle"):
                title.setVisible(not compact)
            large = event.size().width() >= 1660 and event.size().height() >= 850
            if getattr(self, "_large_transport", None) != large:
                self._size_transport(large)
                for panel in self.click_panels:
                    panel.setStyleSheet("""
                        QLabel#cardTitle {font-size:17px;}
                        QLabel#field, QCheckBox#rowCheck {font-size:14px;}
                        QComboBox {min-height:30px; font-size:14px;}
                        QFrame#console Segmented {border-radius:18px;}
                        QFrame#console QPushButton[seg] {min-height:32px; border-radius:16px; font-size:14px;}
                    """ if large else "")
                self.tempo_card.setStyleSheet("""
                    QLabel#cardTitle {font-size:17px;}
                    QPushButton#round {min-width:42px; max-width:42px; min-height:42px;
                                       max-height:42px; border-radius:21px;}
                """ if large else "")
            short = event.size().height() < 830
            for panel in self.click_panels:
                panel.layout().setContentsMargins(10, 1 if short else 6, 10, 1 if short else 6)
                panel.layout().setSpacing(0 if short else 4)
            self.count_strip.setFixedHeight(20 if short else 34)
            # Qt clamps the first resize to the previous layout's minimum, including the footer.
            self.wave.setMinimumHeight(46 if short else 90)
            self.wave.overview.setFixedHeight(29 if short else 46)
            self.editor_split.widget(0).layout().setSpacing(2 if short else 6)
            self.editor_split.parentWidget().layout().setSpacing(2 if short else 8)
            self._compact_studio()
            self._place_mixer()
            self.console.setMaximumHeight(372 if short else max(510, int(event.size().height() * .60)))
            self.tempo_card.layout().setSpacing(0 if short else 3)
            self.fit_timer.start()

    def _fit_warning(self):
        if not self.warning.isHidden() and self.warning.toolTip():
            self.warning.setText(self.warning.fontMetrics().elidedText(
                self.warning.toolTip(), Qt.ElideRight, self.warning.width()))

    def _split_moved(self):
        self.manual_split = True
        self._fit_console()

    def _fit_console(self):
        self._fit_warning()
        # Clamp after layout. QSplitter can reserve the old mixer height beyond the new panel.
        top, bottom = self.editor_split.sizes()
        limit = self.console.maximumHeight()
        needed = self.console.widget().minimumSizeHint().height() + 4
        if self._take_mode != "play":
            needed = max(needed, self.play_console.minimumSizeHint().height()+4)
        preferred = bottom
        if not self.manual_split:
            # Reserve space for the overview and transport. Keep the wave close to a quarter of the window.
            top_controls = top - self.wave.height()
            preferred = top + bottom - top_controls - round(self.height() * .24)
        target = min(max(preferred, needed), limit)
        if target != bottom:
            self.editor_split.setSizes([max(0, top + bottom - target), target])

    def _show_console(self):
        studio = self._take_mode != "play" and not self.mix_shortcut.isChecked()
        target = self.studio_console if studio else self.play_console
        if self.console.widget() is not target:
            previous = self.console.takeWidget()
            previous.setParent(self)
            previous.hide()
            self.console.setWidget(target)
            target.show()
        self._compact_studio()
        self._place_mixer()

    def _compact_studio(self):
        compact = self.width() < 1660
        self.reset_tempo_map_b.setAccessibleName(_("Сбросить темпотрек"))
        self.reset_tempo_map_b.setText("↺" if compact else _("Сбросить темпотрек"))
        label = _("Назад") if self.mix_shortcut.isChecked() else _("Микшер")
        self.mix_shortcut.setText(label)
        if not self.mix_shortcut.isChecked():
            self.mix_shortcut.setFixedWidth(self.mix_shortcut.sizeHint().width())
        self.mix_shortcut.setAccessibleName(label)
        self.mix_shortcut.setToolTip(label if self.mix_shortcut.isChecked() else _("Микшер и отсчёт"))
        self.match_b.setVisible(self._take_mode != "reamp")
        self.match_b.setText("Guitar Match" if compact else _("Подогнать мою гитару…"))

    def _place_mixer(self):
        wide = (self._take_mode != "reamp" and self.console.widget() is self.studio_console and self.width() >= 1750)
        if wide and self.mixer.parentWidget() is not self.studio_console:
            self.studio_console.layout().addWidget(self.mixer, 2)
            self.mixer.show()
        elif not wide and self.mixer.parentWidget() is not self.play_console:
            self.play_console.layout().addWidget(self.mixer, 0, 2, 2, 1)
            self.mixer.show()

    def _mode_toggled(self, index, checked):
        # An accessibility Toggle can select a button without sending a click.
        mode = self.mode_buttons.values[index]
        if checked and mode != self._take_mode:
            self._set_mode(mode)

    def _mode_clicked(self, mode):
        # Re-selecting the active tab is a shortcut back from the mixer.
        if mode == self._take_mode and self.mix_shortcut.isChecked():
            self.mix_shortcut.setChecked(False)

    def _set_mode(self, mode):
        if self.take_panel is not None and self.take_panel.capturing() and self._take_mode != mode:
            self.mode_buttons.set_value(self._take_mode)
            if mode != "play":
                self.status.setText(_("Сначала остановите запись или реампинг."))
                return
            self.mix_shortcut.setChecked(True)
            return
        if mode != "play":
            if self.job or self.pcm is None or not (self.current and self.current.analysis and self.current.key):
                self.mode_buttons.set_value(self._take_mode)
                self.status.setText(_("Сначала откройте песню"))
                return
            if self.take_panel is None:
                from .takes import record_panel
                self.take_panel = record_panel(self, mode)
                if self.take_panel is None:
                    self.mode_buttons.set_value(self._take_mode)
                    return
                self.studio_console.layout().insertWidget(0, self.take_panel, 5)
            self.take_panel.set_mode(mode)
        elif self.take_panel is not None:
            self.take_panel.cancel_warmup()
            self.take_panel.cancel_prepare()
            if self.take_panel.busy():
                self.take_panel.finish()
        self._take_mode = mode
        if self.take_panel is not None:
            self.take_panel.show_channel(mode != "play")
            self._dim_channels()
        self.mode_buttons.set_value(mode)
        self.mix_shortcut.setEnabled(mode != "play")
        if self.mix_shortcut.isChecked():
            self.mix_shortcut.setChecked(False)
        else:
            self._show_console()
        self._sync_transport_loop()

    def _close_studio(self):
        if self.take_panel is not None:
            self.take_panel.shutdown()
            self.take_panel.hide()
            self.studio_console.layout().removeWidget(self.take_panel)
            self.take_panel.deleteLater()
            self.take_panel = None
            self._set_mode("play")

    def _editor(self) -> QWidget:
        self.warning = QLabel(objectName="warning")
        self.warning.setFixedHeight(self.warning.fontMetrics().height() + 2)
        self.wave = Wave()
        self.selection_b = QPushButton(_("Выделить"), objectName="tool", checkable=True, toggled=self._selection_mode)
        self.selection_b.setToolTip(_("Потяните по волне, чтобы выделить участок по долям. Option/Alt — без привязки. "
                                      "Esc или щелчок вне выделения снимает его."))
        self.selection_actions = QPushButton(_("Действия…"), objectName="tool", enabled=False,
                                             clicked=self._selection_menu)
        self.saved_loops_b = QPushButton(_("Петли…"), objectName="tool")
        self.selection_actions.setToolTip(_("Изменить темп, скорость или границы выделенного участка."))
        self.saved_loops_b.setToolTip(_("Перейти к сохранённой петле или удалить её."))
        self.saved_loops_menu = QMenu(self.saved_loops_b)
        self.saved_loops_menu.aboutToShow.connect(self._show_saved_loops)
        self.saved_loops_b.setMenu(self.saved_loops_menu)
        self.import_gp_b = QPushButton("Guitar Pro…", objectName="tool", enabled=False, clicked=self._import_guitar_pro)
        self.remove_gp_b = QPushButton(_("Удалить импорт…"), objectName="tool", enabled=False, clicked=self._remove_guitar_pro)
        self.remove_gp_b.setToolTip(_("Убрать привязку Guitar Pro и импортированные метки."))
        self.reset_tempo_map_b = QPushButton(_("Сбросить темпотрек"), objectName="tool", enabled=False,
                                             clicked=self._reset_tempo_map)
        self.reset_tempo_map_b.setToolTip(_("Вернуть автоматические темп, размеры, границы и первую долю."))
        self.import_gp_b.setToolTip(_("Импорт Guitar Pro…"))
        self.add_marker_b = QPushButton(_("+ Метка"), objectName="tool", enabled=False, clicked=self._add_marker)
        self.add_marker_b.setToolTip(_("Добавить метку части в позиции плейхеда (M)"))
        self.selection_time = QLabel(objectName="field")
        edit_tools = QHBoxLayout()
        group = QFrame(objectName="editGroup")
        primary = QHBoxLayout(group)
        primary.setContentsMargins(4, 3, 4, 3)
        primary.setSpacing(2)
        trainer = self.trainer_b = QPushButton(_("Тренажёр"), objectName="tool", checkable=True,
                                               toolTip=_("Настроить тренажёр…"), accessibleName=self.trainer_a.text())
        trainer.clicked.connect(self._show_trainer)
        trainer.setContextMenuPolicy(Qt.CustomContextMenu)
        trainer.customContextMenuRequested.connect(self._show_trainer)
        self.add_marker_b.setText(_("Метка"))
        for button, kind in ((self.saved_loops_b, "loop"), (trainer, "trainer"), (self.add_marker_b, "flag")):
            button.setProperty("glyph", kind)
            button.setIconSize(QSize(16, 16))
            button.setIcon(glyph(kind, self.palette().text().color(), 16))
        self.in_button = QPushButton("I", objectName="tool", clicked=lambda: self._mark_boundary(0))
        self.out_button = QPushButton("O", objectName="tool", clicked=lambda: self._mark_boundary(1))
        self.fold_button = QPushButton("✂", objectName="tool", checkable=True, clicked=self._fold_cuts)
        for button, title in ((self.in_button, _("Начало выделения")), (self.out_button, _("Конец выделения")),
                              (self.fold_button, _("Скрыть вырезы"))):
            button.setFixedWidth(26)
            button.setStyleSheet("padding:0; border-radius:11px; font-weight:700;")
            button.setAccessibleName(title)
            button.setToolTip(title)
        for button in (self.selection_b, self.in_button, self.out_button, self.selection_actions,
                       self.fold_button, self.saved_loops_b, trainer):
            primary.addWidget(button)
        edit_tools.addWidget(group)
        annotations = QFrame(objectName="editGroup")
        tools_row = QHBoxLayout(annotations)
        tools_row.setContentsMargins(4, 3, 4, 3)
        tools_row.setSpacing(2)
        for button in (self.import_gp_b, self.remove_gp_b, self.add_marker_b):
            tools_row.addWidget(button)
        edit_tools.addWidget(annotations)
        self.quick_actions = self.wave.selection_bar = QFrame(self.wave, objectName="selectionBar")
        self.quick_actions.setStyleSheet("""
            QFrame#selectionBar {background:palette(window);border:1px solid palette(highlight);border-radius:14px;}
            QFrame#selectionBar QPushButton {background:transparent;border:0;border-radius:10px;
                font-size:13px;padding:6px 9px;font-weight:550;}
            QFrame#selectionBar QPushButton:hover {background:rgba(60,150,240,0.23);}
        """)
        quick = QHBoxLayout(self.quick_actions)
        quick.setContentsMargins(5, 4, 5, 4)
        quick.setSpacing(1)
        for title, key, tip in ((_("Петля"), "loop", _("Повторять выделенный участок.")),
                                (_("Скорость…"), "speed", _("Изменить скорость только выделенного участка.")),
                                ("Tap Tempo", "tap", _("Настучать темп выделенного участка пробелом.")),
                                (_("Пауза"), "pause", _("Сделать паузой с хай-хэтом")),
                                (_("Вырезать"), "cut", _("Вырезать выделение")),
                                (_("Экспорт"), "save", _("Экспортировать выделение…")),
                                ("×", "clear", _("Снять выделение"))):
            action = QPushButton(title, toolTip=tip)
            action.clicked.connect(lambda checked=False, command=key: self._selection_menu(command=command))
            quick.addWidget(action)
        self.quick_actions.hide()
        edit_tools.addWidget(self.selection_time)
        edit_tools.addStretch()
        self._take_mode = "play"
        self.take_panel = None
        self.mode_buttons = Segmented([(_("Играть"), "play"), (_("Запись"), "record"),
                                       (_("Реампинг"), "reamp")], rounded=True)
        self.mode_buttons.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.mode_buttons.group.idToggled.connect(self._mode_toggled)
        self.mode_buttons.changed.connect(self._mode_clicked)
        edit_tools.addWidget(self.mode_buttons)
        mode_style = """
            QPushButton { border:0; border-radius:18px; padding:6px 13px; min-height:24px;
                font-weight:600; font-size:15px; background:transparent; }
            QPushButton:hover {background:rgba(90,156,221,45);}
            QPushButton:checked {background:#42baff; color:#102339;}
        """
        self.mode_buttons.setStyleSheet(mode_style)
        self.mix_shortcut = QPushButton(_("Микшер и отсчёт"), checkable=True, objectName="tool",
                                        toolTip=_("Микшер и отсчёт"), accessibleName=_("Микшер и отсчёт"))
        self.mix_shortcut.setStyleSheet(mode_style)
        self.mix_shortcut.setEnabled(False)
        self.mix_shortcut.toggled.connect(self._show_console)
        edit_tools.addWidget(self.mix_shortcut)
        from . import stage
        self.live_button = QPushButton("Live", objectName="tool", clicked=lambda: stage.open_live(self))
        self.live_button.setStyleSheet(mode_style)
        edit_tools.addWidget(self.live_button)
        self.session_status = None
        edit_tools.addStretch()
        for b in (glyph_button("minus", _("Отдалить"), lambda: self._zoom(2.0)),
                  glyph_button("plus", _("Приблизить"), lambda: self._zoom(0.5)),
                  glyph_button("fit", _("Весь трек"), self._zoom_fit)):
            edit_tools.addWidget(b)
        self.reset_tempo_map_b.setObjectName("resetTrack")
        edit_tools.addWidget(self.reset_tempo_map_b)
        self.lane = self.wave.lane = TempoLane(self.wave)
        self.lane.selected.connect(self._select_section)
        self.lane.splitAt.connect(self._split_section)
        self.lane.moved.connect(self._move_section)
        self.lane.joined.connect(self._join_sections)
        self.lane.shifted.connect(self._shift_section)
        self.lane.editRequested.connect(self._edit_tempo_section)
        self.wave.phaseDragged.connect(self._wave_phase)
        self.wave.t0Changed.connect(self._marker_moved)
        self.wave.overlay = self._progress_panel()
        self.wave.overlay.setParent(self.wave)
        self.wave.overlay.hide()
        self.busy_docked = False
        self.dock_timer = QTimer(self, singleShot=True, interval=4000, timeout=self._dock_busy)
        self.wave.busy, self.wave.pill, self.wave.tips = BusyCard(), BusyPill(), TipCard()
        for w in (self.wave.busy, self.wave.pill, self.wave.tips):
            w.setParent(self.wave)
        self.wave.pill.clicked.connect(self._undock_busy)
        self.wave.pill.setToolTip(_("Показать ход обработки"))
        self.wave.tip_lines = [self.wave.busy.phrase, self.prog_phrase]
        self.wave.navChanged.connect(self._nav_changed)

        self.tempo_card = self._tempo_card()

        count, v = self._panel()
        self.style_seg = Segmented([(_("Ровный"), "even"), (_("Нарастание"), "buildup"), ("MIDI…", "midi")], "buildup", stretch=True, rounded=True)
        self.style_seg.setAccessibleName(_("Рисунок"))
        self.style_seg.group.button(0).setToolTip(_("Ровные удары без нарастания."))
        self.style_seg.group.button(1).setToolTip(_("Учащать удары перед вступлением."))
        self.style_seg.group.button(2).setToolTip(_("Выбрать MIDI-файл для отсчёта."))
        self.style_seg.changed.connect(self._style_changed)
        self.bars_seg = Choice([(_("1 такт"), 1), (_("2 такта"), 2)], 2)
        self.bars_seg.setAccessibleName(_("Длина"))
        self.bars_seg.setToolTip(_("Сколько тактов отсчитать перед песней."))
        self.bars_seg.changed.connect(self._refresh)
        self.count_enabled = Switch(_("Отсчёт"), True)
        self.count_enabled.setToolTip(_("Включить отсчёт перед началом песни."))
        self.count_enabled.toggled.connect(self._count_toggled)
        self.preroll_cb = QCheckBox(_("При старте с середины"), objectName="rowCheck", checked=pref_bool(PREROLL_KEY, True))
        self.preroll_cb.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        self._line(v, QLabel(_("Отсчёт"), objectName="cardTitle"), None, self.count_enabled,
                   self._icon_button("reset", _("Вернуть отсчёт по умолчанию"), self._reset_count))
        self.count_voice = click_voice_picker(COUNT_VOICE_DEFAULT)
        self.count_voice.setAccessibleName(_("Звук отсчёта"))
        self.count_voice.setToolTip(_("Звук отсчёта"))
        self.count_strip = BeatStrip()
        self.count_strip.setAccessibleName(_("Рисунок отсчёта"))
        self.count_strip.setToolTip(_("Высота столбика показывает громкость удара."))
        v.addWidget(self.count_strip)
        v.addWidget(self.style_seg)
        self._line(v, self.bars_seg, self.count_voice)
        self.volume = GainSlider(Qt.Horizontal, minimum=-24, maximum=6, value=0, minimumWidth=90, tracking=False)
        self.volume_l = GainLabel(self.volume, 60)
        self.volume.setAccessibleName(_("Громкость"))
        self._level_line(v, self.volume, self.volume_l)
        v.addWidget(self.preroll_cb, 0, Qt.AlignLeft)
        self.preroll_cb.setToolTip(_("Когда песня играет с плейхеда или петля начинается заново, перед этим местом звучит такт клика в его темпе."))
        self.preroll_cb.toggled.connect(lambda on: QSettings().setValue(PREROLL_KEY, on))

        self.metro_card, v = self._panel()
        self.click_all = Switch(_("На всю песню"))
        self.click_all.setToolTip(_("Клик на каждую долю после отсчёта, до конца песни. Заполнение пауз при этом не нужно."))
        self.pulse = practice_view.Pulse()
        self._line(v, QLabel(_("Метроном"), objectName="cardTitle"), self.pulse, self.click_all,
                   self._icon_button("reset", _("Сбросить метроном"), self._reset_metro))
        self.click_voice = MetronomeVoice()
        v.addStretch(1)
        from . import rhythm_practice
        self.gap = None
        self.gap_b = QPushButton(_("Ритм…"), objectName="small", checkable=True,
                                 clicked=lambda: rhythm_practice.edit(self))
        studio.row(v, QLabel(_("Звук клика"), objectName="field"), None, self.gap_b)
        v.addWidget(self.click_voice)
        self.click_voice.setAccessibleName(_("Звук клика"))
        self.click_db = GainSlider(Qt.Horizontal, minimum=-12, maximum=12, minimumWidth=90, tracking=False)
        self.click_db_l = GainLabel(self.click_db, 60)
        self.click_db.setAccessibleName(_("Громкость клика"))
        v.addStretch(1)
        self._level_line(v, self.click_db, self.click_db_l)
        v.addStretch(1)
        self.pattern: Path | None = None

        save_b = self._icon_button("save", _("Сохранить эти настройки как настройки по умолчанию"), self._save_defaults)
        reset_b = self._icon_button("reset", _("Вернуть настройки по умолчанию"), self._reset_settings)
        unmute = QPushButton(_("Сбросить Mute и Solo"), objectName="clearMix", clicked=self._clear_mixer,
                             toolTip=_("Снять Mute и Solo со всех инструментов. Прежние уровни громкости сохранятся."))
        unmute.setCursor(Qt.PointingHandCursor)
        self.mutes = []
        self.mute_b = {}
        self.last_levels = {}
        self.bottomed = set()
        self.pans, self.minis = {}, {}
        self.meters = {}
        self.parts: dict[str, QSlider] = {}
        self.solo_b: dict[str, QPushButton] = {}
        self.part_l: dict[str, QLabel] = {}
        self.mix_rows = {}
        self.mix_visibility = {}
        self.hidden_parts = set()
        self.channel_overrides = {}
        self.mixer, mixer_layout = self._panel()
        self.tracks = QPushButton(objectName="tracks")
        self.tracks.setToolTip(_("Показать или скрыть дорожки в микшере. Звук не изменится."))
        menu = QMenu(self.tracks)
        self.tracks.setMenu(menu)
        picker = QWidget()
        picker.setMinimumWidth(432)
        choices = QVBoxLayout(picker)
        self.stem_count = QLabel(objectName="field")
        self._line(choices, QLabel(_("Дорожки"), objectName="cardTitle"), self.stem_count, None,
                   QPushButton(_("Авто"), objectName="small", clicked=self._auto_channels, toolTip=_("Скрыть пустые дорожки автоматически.")),
                   QPushButton("×", objectName="small", clicked=menu.close, accessibleName=_("Закрыть"), toolTip=_("Закрыть")))
        tiles = QGridLayout()
        tiles.setSpacing(8)
        tiles.setColumnStretch(0, 1)
        tiles.setColumnStretch(1, 1)
        choices.addLayout(tiles)
        choices.addWidget(studio.close_button(menu), 0, Qt.AlignLeft)
        popup = QWidgetAction(menu)
        popup.setDefaultWidget(picker)
        menu.addAction(popup)
        self.channel_status = {}
        self.take_strips = strips = QVBoxLayout()
        strips.setContentsMargins(0, 0, 0, 0)
        strips.setSpacing(1)
        self.channel_icons = {}
        for i, (name, label, icon, tip) in enumerate((*PARTS, ("click", "Клик", "click", "Выключить клик"))):
            s = self.parts[name] = Fader(_(label), MUTE, BOOST)
            s.setValue(0)
            gain = self.part_l[name] = GainLabel(s, 66)
            solo = MixButton("S", objectName="solo", checkable=True, focusPolicy=Qt.TabFocus,
                               toolTip=_("Слушать выбранные дорожки. Shift + S оставляет только эту."),
                               accessibleName=_("Соло: {part}", part=_(label)))
            self.solo_b[name] = solo
            mute = self.mute_b[name] = MixButton("M", objectName="mute", checkable=True, focusPolicy=Qt.TabFocus,
                toolTip=_(tip) + ". " + _("Shift + M выключает остальные дорожки."), accessibleName=_(tip))
            self.mutes.append(mute)
            for button, is_solo in ((mute, False), (solo, True)):
                button.toggled.connect(lambda on, k=name, mode=is_solo: self._switch_mix(k, mode, on))
                button.shifted.connect(lambda k=name, mode=is_solo: self._switch_mix(k, mode, True, True))
            meter = self.meters[name] = Meter()
            meter.setAccessibleName(_(label))
            symbol = QLabel(alignment=Qt.AlignCenter)
            pan = self.pans[name] = practice_view.Pan(_(label))
            pan.valueChanged.connect(self._pan_changed)
            mini = self.minis[name] = practice_view.StemWave()
            mini.seek.connect(self._seek_mini)
            strip = channel_strip(_(label), s, meter, gain, self.mutes[-1], solo, symbol, pan, mini)
            strips.addWidget(strip, 1)
            self.mix_rows[name] = strip
            if name == "click":
                self.channel_icons[name] = (icon, symbol, None)
                strip.setToolTip(_("Общий канал отсчёта, метронома и заполнения пауз."))
                mini.hide()
                continue
            tile = QFrame(objectName="stemTile")
            tile.setMinimumHeight(60)
            line = QHBoxLayout(tile)
            line.setContentsMargins(12, 6, 12, 6)
            line.setSpacing(9)
            badge = QLabel(alignment=Qt.AlignCenter)
            badge.setFixedSize(30, 30)
            self.channel_icons[name] = (icon, symbol, badge)
            line.addWidget(badge)
            caption = QVBoxLayout()
            caption.setSpacing(0)
            caption.setAlignment(Qt.AlignVCenter)
            caption.addWidget(QLabel(_(label)))
            self.channel_status[name] = QLabel(_("Нет сигнала"), objectName="field")
            caption.addWidget(self.channel_status[name])
            line.addLayout(caption, 1)
            switch = Switch(_(label), checked=True)
            switch.setToolTip(_("Показать или скрыть дорожку «{part}» без изменения звука.", part=_(label)))
            tile.setToolTip(switch.toolTip())
            switch.clicked.connect(lambda shown, key=name: self._set_channel_visible(key, shown))
            self.mix_visibility[name] = switch
            line.addWidget(switch)
            span = 2 if i == len(PARTS) - 1 and i % 2 == 0 else 1
            tiles.addWidget(tile, i // 2, i % 2, 1, span)
        self._sync_channels()
        self.guitar, self.vocals = self.parts["guitar"], self.parts["vocals"]
        self.suppress_lead = Switch(_("Приглушить соло-гитару (эксперимент)"))
        self.suppress_lead.setToolTip(_("Использует готовую гитарную дорожку. Результат зависит от сведения записи."))
        self.suppress_lead.toggled.connect(self._lead_toggled)
        self.match_b = QPushButton(_("Подогнать мою гитару…"), objectName="tool", clicked=self._guitar_match)
        self.match_b.setToolTip(_("Сравнить запись своей гитары с гитарой из песни и получить настройки эквалайзера"))
        pauses, v = self._panel()
        self.fill = Switch(_("Заполнение пауз"), pref_bool(FILL_KEY, True))
        self.fill.setToolTip(_("Заполнять тихие такты выбранным звуком"))
        self.fill_build = Segmented([(_("Ровный"), False), (_("Нарастание"), True)],
                                    default_pause_build(), stretch=True, rounded=True)
        self.fill_build.setAccessibleName(_("Рисунок"))
        self._line(v, QLabel(_("Паузы"), objectName="cardTitle"), None, self.fill,
                   self._icon_button("reset", _("Сбросить настройки пауз"), self._reset_pauses))
        self.fill_voice = click_voice_picker("hihat")
        self.fill_voice.setAccessibleName(_("Звук пауз"))
        self.fill_voice.setToolTip(_("Звук пауз"))
        self.fill_bars = Choice([(_("По каждой паузе"), None), (_("Без отсчёта"), 0),
                                 (_("1 такт"), 1), (_("2 такта"), 2)], None)
        self.fill_bars.setAccessibleName(_("Отсчёт в конце паузы"))
        self.fill_bars.setToolTip(_("Отсчёт в конце паузы"))
        v.addWidget(self.fill_build)
        pair = QGridLayout()
        pair.setHorizontalSpacing(10)
        pair.setVerticalSpacing(1)
        for col, (name, picker) in enumerate(((_("Звук пауз"), self.fill_voice),
                                               (_("Отсчёт перед вступлением"), self.fill_bars))):
            pair.addWidget(QLabel(name, objectName="field"), 0, col)
            pair.addWidget(picker, 1, col)
            pair.setColumnStretch(col, 1)
        v.addLayout(pair)
        self.fill_db = GainSlider(Qt.Horizontal, minimum=-24, maximum=6, minimumWidth=90, tracking=False)
        self.fill_db.setAccessibleName(_("Громкость пауз"))
        self.fill_db_l = GainLabel(self.fill_db, 60)
        self._level_line(v, self.fill_db, self.fill_db_l)
        self.fill_db.valueChanged.connect(self._labels)
        self.fill_db.valueChanged.connect(self._click_sound)
        self.fill_voice.currentIndexChanged.connect(self._click_sound)
        self.fill_bars.changed.connect(self._click_sound)
        self.fill_build.setToolTip(_("Последний такт паузы ведёт к вступлению. Его вторая половина звучит восьмыми, последние три удара громче, как в отсчёте «Нарастание»."))
        self.fill_build.changed.connect(self._click_sound)
        self.fill_build.group.button(0).setToolTip(_("Ровные удары без нарастания."))
        self.fill_build.group.button(1).setToolTip(self.fill_build.toolTip())

        # How quiet a bar must be to count as a pause; the waveform shows the level as a dashed line
        self.threshold = QSlider(Qt.Horizontal, minimum=-36, maximum=-6, minimumWidth=110)
        self.threshold.setValue(int(zn.QUIET_DB))
        self.threshold.setToolTip(_("Насколько тише среднего уровня песни должен быть такт, чтобы считаться паузой. "
                                    "На волне этот уровень показан оранжевыми полосами у правого края."))
        self.threshold.setAccessibleName(_("Порог тишины"))
        self.threshold_l = QLabel(minimumWidth=55)
        self._level_line(v, self.threshold, self.threshold_l, _("Порог тишины"))

        for w in (self.volume, *self.parts.values()):
            w.valueChanged.connect(self._labels)
        for name, w in self.parts.items():
            w.valueChanged.connect(lambda value, k=name: self._gains(k, value))
        self.trim.toggled.connect(self._refresh)
        self.fill.toggled.connect(self._fill_toggled)
        self.click_all.toggled.connect(self._click_all_toggled)
        self.count_voice.currentIndexChanged.connect(self._click_sound)
        self.click_voice.changed.connect(self._click_sound)
        self.volume.valueChanged.connect(self._click_sound)
        self.click_db.valueChanged.connect(self._labels)
        self.click_db.valueChanged.connect(self._click_sound)
        self.wave.zonesEdited.connect(self._zones_edited)
        self.wave.zoneClicked.connect(self._edit_zone)
        self.wave.spanSelected.connect(self._span_selected)
        self.wave.fadeChanged.connect(self._set_fade)
        self.wave.seamRequested.connect(self._lane_menu)
        self.wave.loopResized.connect(self._resize_loop)
        self.wave.waveMenu.connect(self._wave_menu)
        self.wave.markerMenu.connect(self._marker_menu)
        self.wave.playFrom.connect(self._play_from)
        self.wave.playheadClicked.connect(self._seek)

        # Pauses get searched again shortly after the levels or the threshold stop moving.
        self.zone_timer = QTimer(self, singleShot=True, interval=500, timeout=self._levels_settled)
        for w in (*self.parts.values(), self.threshold):
            if w is self.parts["click"]:
                continue
            w.valueChanged.connect(lambda _v: self.zone_timer.start())  # start(int) would take the value as msec
        self.threshold.valueChanged.connect(self._labels)
        self.threshold_timer = QTimer(self, singleShot=True, interval=1200)
        self.threshold_timer.timeout.connect(self._threshold_shown)
        self.threshold.valueChanged.connect(self._threshold_moved)
        self.threshold.sliderReleased.connect(self.threshold_timer.start)
        self.threshold.valueChanged.connect(self._song_changed)

        self.ab = QPushButton(_("B · Микс"), objectName="small", checkable=True,
                              toolTip=_("A — исходное звучание, B — ваш микс. На экспорт сравнение не влияет."))
        self.ab.setFixedWidth(100)
        self.ab.toggled.connect(self._compare)
        presets = QPushButton(_("Пресеты"), objectName="small", toolTip=_("Выбрать микс для репетиции"))
        self.presets = QMenu(presets)
        presets.setMenu(self.presets)
        for target, text in ((None, _("Исходный микс")), ("guitar", _("Без гитары")),
                             ("drums", _("Без ударных")), ("vocals", _("Без вокала"))):
            self.presets.addAction(text, lambda checked=False, part=target: self._preset(part))
        self.presets.addSeparator()
        self.presets.addAction(self.views["stems"])
        self.eq_b = QPushButton("EQ", objectName="small", checkable=True, toolTip=_("Эквалайзер дорожек"))
        self.eq_b.clicked.connect(lambda: studio.equalizer(self))
        self._line(mixer_layout, QLabel(_("Микшер"), objectName="cardTitle"), None,
                   self.ab, presets, self.eq_b, self.tracks)
        mixer_layout.addLayout(strips, 1)
        lead = ClickLabel(_("Приглушить соло-гитару"), objectName="leadTitle")
        status = LeadStatus()
        for label in (lead, status):
            label.setToolTip(self.suppress_lead.toolTip())
            label.setCursor(Qt.PointingHandCursor)
            label.clicked.connect(self.suppress_lead.click)
        self.mix_footer = self._line(mixer_layout, self.suppress_lead, lead, status, None, unmute, reset_b, save_b)
        self.click_panels = (count, self.metro_card, pauses)
        # Reamp has its own inline match controls. Keep the toolbar geometry
        # stable when its shortcut is hidden or Mixer changes to Back.
        policy = self.match_b.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.match_b.setSizePolicy(policy)
        edit_tools.addWidget(self.match_b)

        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(16, 3, 16, 5)
        v.setSpacing(8)
        tools = self.edit_tools = QFrame(objectName="editTools")
        edit_tools.setSpacing(5)
        edit_tools.setContentsMargins(6, 4, 6, 4)
        tools.setLayout(edit_tools)
        v.addWidget(self.lane)
        self.wave.chords = practice_view.Chords(self.wave)
        self.wave.chords.setVisible(self.views["chords"].isChecked())
        v.addWidget(self.wave.chords)
        self.wave.edit_lane = EditLane(self.wave)
        self.wave.edit_lane.menuRequested.connect(self._lane_menu)
        v.addWidget(self.wave.edit_lane)
        badge = self.wave.loop_badge = glyph_button(
            "loop", _("Щёлкните по петле, чтобы изменить её или удалить."), self._loop_menu,
            name="loopBadge", color=QColor("white"), size=17)
        badge.setParent(self.wave)
        badge.setFixedSize(32, 22)
        badge.setCheckable(True)
        badge.setStyleSheet("""
            QPushButton#loopBadge { background:#526579; border:1px solid #a5b4c4;
                border-radius:10px; padding:0; min-width:0; min-height:0; }
            QPushButton#loopBadge:checked { background:#086bc4; border-color:#8eceff; }
            QPushButton#loopBadge:hover { background:#2186df; }
        """)
        badge.setContextMenuPolicy(Qt.CustomContextMenu)
        badge.customContextMenuRequested.connect(self._loop_menu)
        badge.hide()
        waveform = QWidget()
        top = QVBoxLayout(waveform)
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        top.addWidget(self.wave, 1)
        overview = Overview(self.wave, 46)
        overview.setToolTip(_("Щёлкните для перехода или перетащите рамку, чтобы прокрутить волну."))
        overview.markerClicked.connect(self._goto_marker)
        overview.markerMoved.connect(self._move_marker)
        top.addWidget(overview)
        top.addWidget(self._tool_strip(tools))
        self.transport = self._transport()
        self.transport_strip = self._tool_strip(self.transport)
        top.addWidget(self.transport_strip)
        bottom = QWidget()
        if sys.platform == "win32":
            # A fixed-pitch fallback for Cyrillic widens all three columns on Windows.
            font = bottom.font()
            font.setFamily("Segoe UI")
            bottom.setFont(font)
        controls = QGridLayout(bottom)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setHorizontalSpacing(8)
        controls.setVerticalSpacing(5)
        controls.addWidget(self.tempo_card, 0, 0)
        controls.addWidget(self.metro_card, 1, 0)
        controls.addWidget(count, 0, 1)
        controls.addWidget(pauses, 1, 1)
        controls.addWidget(self.mixer, 0, 2, 2, 1)
        for col, stretch in enumerate((26, 32, 42)):
            controls.setColumnStretch(col, stretch)
        controls.setRowStretch(0, 6)
        controls.setRowStretch(1, 5)
        self.console = QScrollArea(widgetResizable=True, frameShape=QFrame.NoFrame)
        self.play_console = bottom
        self.studio_console = QWidget(self)
        self.studio_console.hide()
        QHBoxLayout(self.studio_console).setContentsMargins(0, 0, 0, 0)
        self.console.setWidget(bottom)
        self.editor_split = QSplitter(Qt.Vertical, childrenCollapsible=False, handleWidth=9)
        self.editor_split.addWidget(waveform)
        self.editor_split.addWidget(self.console)
        self.fit_timer = QTimer(self, singleShot=True, interval=0, timeout=self._fit_console)
        self.editor_split.splitterMoved.connect(self._split_moved)
        self.editor_split.setStretchFactor(0, 1)
        self.editor_split.setStretchFactor(1, 0)
        self.editor_split.setSizes([260, 400])
        saved_split = QSettings().value(EDITOR_SPLIT_KEY)
        self.manual_split = bool(saved_split and self.editor_split.restoreState(saved_split))
        self.console.setMinimumHeight(210)
        v.addWidget(self.editor_split, 1)
        return page

    def showEvent(self, event):
        super().showEvent(event)
        self.activity_timer.start()

    def hideEvent(self, event):
        self.activity_timer.stop()
        super().hideEvent(event)

    def _activity(self):
        if self.analysis_job:
            label = _("Анализ темпа")
        elif self.job:
            label = self._stage or _("Подготовка")
        elif self.sep_job:
            label = self.sep_stage or _("Дорожки")
        else:
            task = (self.preview_task or self.lead_job or self.mix_task or self.practice_task
                    or self.playback_cache_job or self.click_job)
            if task:
                label = task.stage or _("Подготовка")
            elif self.prefetch:
                label = _("Подготовка")
            else:
                label = ""
        if label != self.activity.text():
            self.activity.setText(label)
            self.activity.setVisible(bool(label) and self.status_stack.currentIndex() == 0)

    def _build_status(self):
        inset = QHBoxLayout()
        inset.setContentsMargins(16, 0, 16, 4)
        self.centralWidget().layout().addLayout(inset)
        footer = QFrame(objectName="footer")
        inset.addWidget(footer)
        row = QHBoxLayout(footer)
        row.setContentsMargins(12, 4, 6, 4)
        row.setSpacing(10)
        self.status = StatusText()
        self.activity = StatusText(icon=False)
        self.activity.setMaximumWidth(190)
        self.activity.hide()
        self.activity_timer = QTimer(self, interval=450, timeout=self._activity)
        self.reveal_b = QPushButton(objectName="small", clicked=self._reveal)
        self.reveal_b.setAccessibleName(_("Показать в Finder") if sys.platform == "darwin" else _("Показать в папке"))
        self.reveal_b.setIcon(glyph("folder", QColor("#428ee8"), 16))
        self.reveal_b.setFocusPolicy(Qt.TabFocus)
        self.reveal_b.setToolTip(_("Показать сохранённый файл"))
        self.version_l = QLabel(f"v{update.current_version()}", objectName="version", alignment=Qt.AlignCenter)
        self.version_l.setToolTip(_("Версия приложения"))

        self.update_b = QPushButton(objectName="update", clicked=self._update_action)
        self.update_b.setFocusPolicy(Qt.TabFocus)
        self.update_b.setCursor(Qt.PointingHandCursor)
        progress_row = QWidget()
        progress_layout = QHBoxLayout(progress_row)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        progress_layout.setSpacing(10)
        self.backing_caption = StatusText(icon=False)
        pulse = QProgressBar(minimum=0, maximum=0, textVisible=False)
        pulse.setFixedSize(48, 4)
        pulse.setStyleSheet("QProgressBar {border:0; border-radius:2px; background:rgba(120,145,165,60)}"
                            "QProgressBar::chunk {background:#22adff; border-radius:2px}")
        cancel = QPushButton(_("Отмена"), objectName="cancelBacking")
        cancel.setCursor(Qt.PointingHandCursor)
        for control_widget in (pulse, self.backing_caption, cancel):
            progress_layout.addWidget(control_widget)
        cancel.clicked.connect(lambda: self.take_panel and self.take_panel.cancel_prepare())
        progress_layout.addStretch()
        self.status_stack = QStackedWidget()
        self.status_stack.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.status_stack.addWidget(self.status)
        self.status_stack.addWidget(progress_row)
        self.status_stack.currentChanged.connect(
            lambda index: self.activity.setVisible(index == 0 and bool(self.activity.text())))
        self.status_stack.setMinimumWidth(pulse.width() + cancel.sizeHint().width() + 60)
        self.output_notice = StatusText()
        self.output_notice.hide()
        self.notice_timer = QTimer(self, singleShot=True, interval=7000, timeout=self._clear_output_notice)
        row.addWidget(self.output_notice, 1)
        row.addWidget(self.status_stack, 1)
        for x in (self.activity, self.reveal_b, self.update_b, self.version_l):
            x.setAttribute(Qt.WA_LayoutUsesWidgetRect)
            row.addWidget(x, 0, Qt.AlignVCenter)
        footer.setFixedHeight(max(36, self.fontMetrics().height() + 18))
        self.reveal_b.hide()
        self._show_version()

    def _show_output_notice(self, text):
        self.output_notice.setText(text)
        self.status_stack.hide()
        self.output_notice.show()
        self.notice_timer.start()

    def _clear_output_notice(self):
        self.notice_timer.stop()
        self.output_notice.hide()
        self.status_stack.show()

    def _show_version(self):
        """The badge shows once an update is ready to install, or when it can only be downloaded by hand."""
        r = self.release
        self.update_b.setVisible(bool(r))
        if not r:
            return
        if self.staged:
            label = _("Перезапустить и обновить до v{version}", version=r.version)
        elif update.can_self_update(r) and self._update_busy:
            label = _("Загрузка обновления…")
        else:
            label = _("Скачать v{version}", version=r.version)
            self._update_menu(label)
        self.update_b.setEnabled(not self._update_busy)
        self.update_b.setText(label)
        self.update_b.setToolTip(label)

    # --- dialogs ---

    def _prefs(self):
        run_dialog(PrefsDialog(self))
        self.check_music_access()

    def _change_resource_mode(self, enabled):
        self.recent_source = {}
        self.preloaded = None
        self._stop()
        self.conserve_resources = enabled
        QSettings().setValue(RESOURCE_MODE_KEY, enabled)
        self._cancel_preview()
        self.ready_preview = None
        self._queue_preview()

    def open_proxy_link(self, link: str):
        from .core import cloud

        if cloud.key_pending() and not getattr(self, "key_read_complete", False):
            self.waiting_proxy = link
            return
        if not cloud_key():
            self.status.setText(_("Чтобы настроить прокси, сначала добавьте ключ Count-In."))
            return
        try:
            authority, username = cloud.proxy_link(link)
        except ValueError:
            QMessageBox.warning(self, _("Прокси для облака"), _("Не удалось прочитать ссылку на прокси."))
            return
        dialog = getattr(self, "proxy_link_dialog", None)
        if dialog is not None:
            dialog.raise_()
            dialog.activateWindow()
            return
        dialog = self.proxy_link_dialog = ProxyLinkDialog(self, authority, username)
        dialog.accepted.connect(self.check_music_access)
        dialog.finished.connect(self._proxy_link_closed)
        dialog.open()
        dialog.raise_()
        dialog.activateWindow()

    def _proxy_link_closed(self, _result):
        self.proxy_link_dialog.deleteLater()
        self.proxy_link_dialog = None

    def _cloud_key(self):
        run_dialog(CloudKeyDialog(self))
        self.check_music_access()

    # --- music search: shown once the server confirms the stored key allows it ---

    def check_music_access(self):
        if not cloud.AVAILABLE:
            return

        self.key_job = Job(lambda _job: cloud.key())
        self.key_job.signals.done.connect(self._key_ready)
        QThreadPool.globalInstance().start(self.key_job)

    def _key_ready(self, token):
        from .core import cloud

        if self.sender() is not self.key_job.signals or token != cloud.known_key():
            return
        self.key_read_complete = True
        if link := getattr(self, "waiting_proxy", None):
            self.waiting_proxy = None
            self.open_proxy_link(link)
        self.music_check = token
        if not token:
            self._music_access((None, False))
            return
        job = Job(lambda _job: (token, bool(cloud.me(token).get("music_search"))))
        job.signals.done.connect(self._music_access)
        job.signals.failed.connect(self._music_refused)
        self.music_job = job
        QThreadPool.globalInstance().start(job)

    def _music_access(self, result):
        token, allowed = result
        if token != self.music_check:  # a late answer for a key replaced since
            return
        self.music_token = token if allowed else None
        self.music_b.setVisible(allowed)
        self.music_a.setVisible(allowed)

    def _music_refused(self, _error: str):
        if self.sender() is self.music_job.signals:
            self._music_access((self.music_check, False))

    def _open_music(self):
        if not self.music_token or self.job or self.music_dialog is not None:
            return
        from .music_dialog import MusicDialog

        # open() rather than exec(): PySide6 crashed closing a nested exec() of this dialog
        self.music_dialog = MusicDialog(self, self.music_token, Job)
        self.music_dialog.finished.connect(self._music_closed)
        self.music_dialog.open()

    def _music_closed(self, result):
        dialog, self.music_dialog = self.music_dialog, None
        if result == QDialog.DialogCode.Accepted and dialog.path:
            self.open_files([dialog.path])
        dialog.deleteLater()

    def _about(self):
        QMessageBox.about(self, _("О программе Count-In"), (
            f"<h3>Count-In v{update.current_version()}</h3>"
            f"<p>{_('Барабанный отсчёт перед первой сильной долей и бэктреки без гитары или вокала.')}</p>"
            f'<p><a href="{site_url("changelog/")}">{_("Что нового")}</a> · '
            f'<a href="https://github.com/{update.REPO}">github.com/{update.REPO}</a></p>'
            "<p>beat_this (MIT), BS-RoFormer (MIT), FFmpeg (LGPL), Qt for Python (LGPL), PyTorch (BSD).</p>"))

    def _whats_new(self, seen: str | None):
        """Releases after `seen`, or the latest one, with a link to the full changelog on the site."""
        cur = update.current_version()
        releases = changes.since(seen, cur) if seen else [r for r in changes.RELEASES
                                                          if changes.version_key(r[0]) <= changes.version_key(cur)][:1]
        i = 0 if i18n.language() == "en" else 1
        body = "".join(f"<h3>{v}</h3><ul>" + "".join(f"<li>{changes.rich(it[i])}</li>" for it in items) + "</ul>"
                       for v, _date, items in releases)
        body += f'<p><a href="{site_url("changelog/")}">{_("Все изменения на сайте")}</a></p>'
        d = QDialog(self, windowTitle=_("Что нового в Count-In"))
        d.resize(560, 520)
        v = QVBoxLayout(d)
        text = QTextBrowser(openExternalLinks=True)
        text.setHtml(body)
        v.addWidget(text)
        v.addWidget(studio.close_button(d), 0, Qt.AlignLeft)
        run_dialog(d)

    # --- updates ---

    def _change_update_channel(self, channel: str):
        QSettings().setValue(UPDATE_CHANNEL_KEY, channel)
        if self.staged:
            update.discard(self.staged)
            self.staged = None
        self.release = None
        self._show_version()
        self.check_updates()

    def check_updates(self, manual: bool = False):
        """Asks GitHub in a daemon thread; the answer comes back to the UI thread as a queued signal."""
        if self._update_busy:
            return
        self._update_busy = True
        self._manual_check = manual
        self._checked_channel = QSettings().value(UPDATE_CHANNEL_KEY, update.default_channel())
        self._update_menu(_("Проверка обновлений…"), enabled=False)
        threading.Thread(target=self._check_in_thread, args=(self._checked_channel,), daemon=True).start()

    def _check_in_thread(self, channel: str):
        try:
            release = update.check(channel)
        except Exception as e:  # offline, TLS, rate limit
            log.warning("update check failed: %s", e)
            release = e
        self._emit(self.updateFound, release)

    def _emit(self, signal, value):
        try:
            signal.emit(value)
        except RuntimeError:  # the window closed while the thread worked
            pass

    def _update_menu(self, text: str, enabled: bool = True):
        self.update_a.setText(text)
        self.update_a.setEnabled(enabled)

    def _update_found(self, release):
        self._update_busy = False
        if self._checked_channel != QSettings().value(UPDATE_CHANNEL_KEY, update.default_channel()):
            self.check_updates()
            return
        manual = getattr(self, "_manual_check", False)
        self._update_menu(_("Проверить обновления…"))
        if isinstance(release, Exception):
            if manual:
                self.status.setText(_("Не удалось проверить обновления: {e}", e=release), error=True)
        elif not release:
            if manual:
                self.status.setText(_("Установлена последняя версия, v{version}", version=update.current_version()))
        elif update.can_self_update(release):
            self.release = release
            self._update_busy = True
            if manual:
                QMessageBox.information(self, "Count-In", _(
                    "Доступна новая версия v{version}. Она скачается и установится автоматически.",
                    version=release.version))
            self._update_menu(_("Загрузка обновления…"), enabled=False)
            threading.Thread(target=self._download_in_thread, args=(release,), daemon=True).start()
        else:
            self.release = release
        self._show_version()

    def _download_in_thread(self, release):
        last = -1

        def progress(done, total):
            nonlocal last
            pct = done * 100 // total if total else 0
            if pct != last:
                last = pct
                self._emit(self.updateProgress, pct)

        try:
            result = update.download(release, update.installed_bundle(), progress)
        except Exception as e:
            log.warning("update download failed: %s", e)
            result = e
        self._emit(self.updateReady, (release, result))

    def _update_progress(self, pct: int):
        label = _("Загрузка обновления… {p}%", p=pct)
        self._update_menu(label, enabled=False)
        self.update_b.setText(label)

    def _update_ready(self, response):
        release, result = response
        self._update_busy = False
        if self._checked_channel != QSettings().value(UPDATE_CHANNEL_KEY, update.default_channel()):
            if isinstance(result, Path):
                update.discard(result)
            self.check_updates()
            return
        self.release = release
        if isinstance(result, Exception):
            self._update_menu(_("Проверить обновления…"))
            self.status.setText(_("Не удалось загрузить обновление: {e}", e=result), error=True)

            # The badge falls back to the download page.
            self.release.sha256 = ""
        else:
            self.staged = result
            self._update_menu(_("Перезапустить и обновить до v{version}", version=self.release.version))
        self._show_version()

    def _update_action(self, *_args):
        """Menu item and badge: restart into a ready update, open the download page, or check again."""
        if self.staged:
            if self.job:
                self.status.setText(_("Дождитесь окончания сохранения"))
                return
            update.install_on_exit(update.installed_bundle(), self.staged, relaunch=True)
            self.staged = None
            self.close()
        elif self.release and not update.can_self_update(self.release):
            QDesktopServices.openUrl(QUrl(self.release.installer or self.release.url))
        else:
            self.check_updates(manual=True)

    # --- files ---

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        self.open_files([Path(u.toLocalFile()) for u in e.mimeData().urls()])

    def _open_dialog(self):
        exts = " ".join(f"*{x}" for x in sorted(AUDIO_EXT))
        fs, _sel = QFileDialog.getOpenFileNames(self, _("Трек"), "", _("Аудио ({exts})", exts=exts))
        if fs:
            self.open_files([Path(f) for f in fs])  # several files make a set list

    def _remember(self, path: Path):
        """Most recent first, eight at most; files that are gone drop out."""
        st = QSettings()
        hidden = studio.stored("library_removed", [])
        if str(path) in hidden:
            hidden.remove(str(path))
            studio.save("library_removed", hidden)
        old = [p for p in st.value(RECENT_KEY, []) or [] if isinstance(p, str)]
        st.setValue(RECENT_KEY, [str(path)] + [p for p in old if p != str(path)][:7])
        self._show_recent()

    def _show_recent(self):
        paths = [Path(p) for p in QSettings().value(RECENT_KEY, []) or [] if isinstance(p, str) and Path(p).is_file()]
        self.recent_m.clear()
        for p in paths:
            self.recent_m.addAction(p.name, lambda p=p: self.open_files([p]))
        self.recent_box.paths = [str(p) for p in paths]
        if paths and self.stack.currentIndex() == 0:
            self.recent_box.refresh()
        self.recent_box.setVisible(bool(paths))
        self.recent_m.setEnabled(bool(paths))

    def open_files(self, paths: list[Path]):
        """Opens the first audio file; the app works on one track at a time. Several files at once become a
        set list: N and P go to the next and previous song."""
        songs_in = [p for p in paths if p.is_file() and p.suffix.lower() in AUDIO_EXT]
        if len(songs_in) > 1:
            self.setlist = songs_in
        path = songs_in[0] if songs_in else None
        if not path or self.job:
            if paths and not path:
                self.status.setText(_("Это не аудиофайл. Подходят mp3, FLAC, ALAC, WAV, AIFF, OGG и M4A"))
            return
        self._flush_song()
        self._stop()
        if self.analysis_job:
            self.analysis_job.cancelled.set()
        self.analysis_pool.clear()
        if not ensure_assets(self):
            self.status.setText(_("Без моделей трек не разобрать"))
            return
        if not self.models_warm:
            self.models_warm = True
            threading.Thread(target=audio_devices.driver, name="portaudio", daemon=True).start()
        self._reset_track()
        self.restoring = True
        try:
            self._load_defaults()
        finally:
            self.restoring = False
        t = self.current = Track(path)
        self.stack.setCurrentIndex(1)
        self.fit_timer.start()
        self.cover.hide()
        self.title.setText(path.stem)
        self.title.setToolTip(path.stem)
        self._remember(path)
        self.setWindowTitle(path.name)
        self.setWindowFilePath(str(path))  # the file's icon in the macOS title bar
        self.subtitle.setText("")
        self.bpm_spin.setToolTip(_("Открываю трек…"))
        self.show_busy(_("Открываю трек…"), _(BUSY_WHY["analysis"]), None, _("Пожалуйста, подождите…"))
        upcoming, self.preloaded = self.preloaded, None
        self.analysis_job = Job(_open_song_job, t, self.meter_seg.value(),
                                upcoming if upcoming and upcoming[0] == path else None, self.recent_source)
        self.analysis_job.signals.decoded.connect(self._decoded)
        self.analysis_job.signals.artwork.connect(self._set_artwork)
        self.analysis_job.signals.rhythm_ready.connect(self._analyzed)
        self.analysis_job.signals.done.connect(self._tonal_ready)
        self.analysis_pool.start(self.analysis_job)
        self._enable()

    def _set_artwork(self, track, image):
        if track is self.current:
            self.song_card.setStyleSheet(practice_view.art_color(image))
            self.cover.icon = QIcon(QPixmap.fromImage(image))
            self.cover.update()
            self.cover.show()

    def _show_file(self):
        i = self.info
        tags = i.tags
        if tags.get("title"):
            self.title.setText(tags["title"])
        artist = tags.get("artist", "")
        year = (tags.get("date") or "")[:4]
        album = " · ".join(x for x in (tags.get("album"), year) if x)
        self.subtitle.setText(artist)
        self.subtitle.setVisible(bool(artist))
        self.subtitle.setToolTip(artist)
        self.album_l.setText(album)
        self.album_l.setToolTip(album)
        self.album_l.setVisible(bool(album))
        line = io.describe(i)
        codec, *quality = line.split(" · ")
        self.format_l.setText(codec)
        self.format_l.show()
        self.file_l.setText(" · ".join(quality[:2]))
        self.file_l.setToolTip(line)
        self.length_l.setToolTip("")
        self.length_l.setText(fmt_time(i.duration)[:-4])

    def _decoded(self, result):
        t, pcm, sr, env = result
        if t is not self.current:
            return
        self.wave.set_env(env, len(pcm) / sr)
        self.wave.show_range(0., min(len(pcm) / sr, 12.))
        if not self.conserve_resources:
            self._start_separation(pcm, sr)

    def _tonal_ready(self, result):
        if result and result[0] is self.current:
            self.current.tonal = result[1]
            self._show_detector()

    def _analyzed(self, result):
        t, pcm, sr, env = result
        if t is not self.current:
            return
        self.analysis_job = None
        self.hide_busy()
        if t.error:
            self.bpm_spin.setToolTip("")
            self.warning.setToolTip(t.error)
            self.warning.setText(t.error)
            self.warning.show()

            self._enable()
            return
        self.info = t.info
        if self.info is not None:
            self._show_file()
        t.bpm = 60.0 / an.beat_period(t.analysis, rd.METERS[self.meter_seg.value()][0])[0]
        t.t0 = t.analysis.first_downbeat
        self.pcm, self.sr = pcm, sr
        a = t.analysis
        t.sections = list(t.proposed)
        self._show_detector()
        notes = [translate(n) for n in a.notes]
        if a.manual:
            notes.append(_("Ритм не определён. Выставь BPM и маркер «1» вручную."))
        elif a.confidence < an.LOW_CONFIDENCE:
            notes.insert(0, _("детектор не уверен, проверьте маркер «1» на слух"))
        message = "; ".join(notes)
        self.note_text.setText(message)
        self.beat_note.setToolTip(message)
        self.beat_note.setVisible(bool(message))

        self._restore_song(t)
        studio.history(self)
        for pan in self.pans.values():
            pan.setEnabled(pcm.shape[1] == 2)
        self.player.pans = self._active_pans()
        self.practice_timer.start()
        self.player.suppress_lead = self.suppress_lead.isChecked()
        self._regrid()
        self._show_detector()
        self.wave.markers = t.markers
        self.undo_stack, self.redo_stack, self.undo_base = [], [], self._edit_state()
        self._show_track_values()
        bar = 60.0 / t.bpm * rd.meter_shape(self.settings().meter)[0]
        self.wave.show_range(t.t0 - bar * self.bars_seg.value() - 1.0, t.t0 + 6.0)
        self._enable()
        if isinstance(QApplication.focusWidget(), QAbstractSpinBox):
            QApplication.focusWidget().clearFocus()  # a new track starts with plain numbers, no blinking cursor
        if not self.stem_cache_checked:
            self._start_separation()
        if self._full_stems() is not None:
            self._update_backing()
            self._prepare_lead()
        self._auto_zones()
        self._queue_preview()
        pending, self.resume_library = self.resume_library, None
        if pending and pending[0] == t.path and pending[1] is not None:
            self._go_to(pending[1])

    def _show_detector(self):
        """Tempo, the "1", confidence and the key; with a transposition the key it now plays in."""
        t = self.current
        if not (t and t.analysis):
            return
        a = t.analysis
        text = _("Детектор: {bpm:.2f} BPM · «1» на {t} · уверенность {conf:.0%}",
                 bpm=a.bpm, t=fmt_time(a.first_downbeat), conf=a.confidence)
        if t.sections:
            sec = t.sections[min(self.section_i, len(t.sections) - 1)]
            origin = _("Вручную") if sec.fixed or sec.meter_manual else _("Авто") if sec.certain else _("Темп приблизительный")
            text = _("{origin} · {bpm:.1f} BPM · {meter}", origin=origin, bpm=sec.bpm,
                     meter=sec.meter if sec.meter_known else sec.meter + "?")
        self.bpm_spin.setToolTip(text if t.sections or not a.manual else _("Ввести темп участка в ударах в минуту."))
        key = "—"
        if t.tonal:
            key = an.key_name(*t.tonal[:2])
            if self.semis:
                key += "  →  " + an.key_name(*t.tonal[:2], self.semis)
        self.key_l.setText(key.replace("b", "♭").replace("#", "♯"))
        if t.bars:
            self.length_l.setToolTip(_("{time} · тактов: {n}", time=fmt_time(t.duration)[:-4], n=len(t.bars)))

    def _song_changed(self, *_args):
        if self.current and self.current.analysis and not self.restoring:
            self.song_timer.start()
            self.undo_timer.start()
            if self.take_panel is not None and self._take_mode == "record":
                self.take_panel.warm_record()

    def _edit_state(self) -> tuple:
        """What undo brings back: tempo, the "1", the pauses the user made or edited, removed pauses, markers."""
        t = self.current
        kept = tuple((z.first, z.last, z.bpm, z.beats, z.manual, z.start, z.end, z.free, z.count_in)
                     for z in t.zones or [] if z.kept)
        return (t.bpm, t.bpm_manual, t.t0, kept,
                tuple(t.dismissed_times), tuple(t.markers), tuple(t.sections), t.edits, t.cut_fade_ms, t.saved_loops,
                t.guitar_import, *self._stored_loop(), t.legacy_guitar_import, t.fades)

    def _snap_undo(self):
        if not (self.current and self.current.analysis):
            return
        now = self._edit_state()
        if self.undo_base is not None and now != self.undo_base:
            self.undo_stack.append(self.undo_base)
            self.redo_stack.clear()
        self.undo_base = now

    def _undo(self, redo: bool = False):
        if self.undo_timer.isActive():
            self.undo_timer.stop()
            self._snap_undo()
        src, dst = (self.redo_stack, self.undo_stack) if redo else (self.undo_stack, self.redo_stack)
        if not (self.current and src):
            return
        dst.append(self.undo_base)
        self.undo_base = state = src.pop()
        t = self.current
        t.bpm, t.bpm_manual, t.t0 = state[0], state[1], state[2]
        t.zones = [zn.Zone(*row) for row in state[3]]
        t.dismissed_times, t.sections = list(state[4]), list(state[6])
        t.markers = list(state[5])
        t.edits = state[7]
        t.cut_fade_ms, t.saved_loops = state[8:10]
        t.guitar_import = state[10]
        self.loop, self.loop_rate, self.loop_on = state[11:14]
        t.legacy_guitar_import = state[14]
        t.fades = state[15]
        self.trainer_steps = self.player.laps = 0
        self.wave.markers = t.markers
        self.restoring = True  # the views below report changes that are this very step
        try:
            self._regrid()
            self._show_track_values()
            self._apply_loop()
            self._refresh()
        finally:
            self.restoring = False
        self.song_timer.start()
        self._auto_zones()
        self._restart_preview()

    def _flush_song(self):
        if self.song_timer.isActive():
            self.song_timer.stop()
            self._save_song()

    def _save_song(self):
        t = self.current
        if not (t and t.key):
            return
        kept = [z for z in t.zones or [] if z.kept]
        span, rate, _on = self._stored_loop()
        state = {
            "channel_visibility": self.channel_overrides.copy(),
            "eq": self.player.eq,
            "eq_banks": self.player.eq_banks,
            "trainer": [self.train_step, self.train_limit, self.train_laps, self.train_rest],
            "rhythm_version": 2, "sections": [vars(s) for s in t.sections],
            "automatic_sections": t.sections == t.proposed and not t.guitar_import,
            "dismissed_times": t.dismissed_times,
            "bpm": t.bpm, "bpm_manual": t.bpm_manual, "t0": t.t0,
            "style": self.style_seg.value() if self.style_seg.value() != "midi" else "buildup",
            "count_enabled": self.count_enabled.isChecked(),
            "bars": self.bars_seg.value(), "meter": self.settings().meter, "volume": self.volume.value(),
            COUNT_VOLUME_KEY: self.volume.value(), "count_voice": self.count_voice.currentData(),
            "pans": {k: pan.value() for k, pan in self.pans.items()},
            "parts": self._stored_levels(), "muted": sorted(self._muted_parts()),
            "speed": self.speed, "semis": self.semis,
            "click_all": self.click_all.isChecked(), "click_voice": self.click_voice.value(),
            "click_db": self.click_db.value(), "fill": self.fill.isChecked(),
            "fill_voice": self.fill_voice.currentData(), "fill_db": self.fill_db.value(), "fill_bars": self.fill_bars.value(),
            "fill_build": self.fill_build.value(), "threshold": self.threshold.value(),
            "zones": [{k: v for k, v in vars(z).items() if k != "count_in"} for z in kept],
            "pause_count_ins": [i for i, z in enumerate(kept) if z.count_in], "dismissed": sorted(t.dismissed),
            "loop": list(span) if span else None, "loop_rate": rate,
            "loop_count": self.loop_count_a.isChecked(), "suppress_lead": self.suppress_lead.isChecked(),
            "saved_loops": [vars(loop) for loop in t.saved_loops],
            "cut_fade_ms": t.cut_fade_ms, "markers": [list(m) for m in t.markers],
            "audio_fades": [vars(f) for f in t.fades], "hide_cuts": t.hide_cuts,
            "audio_edits": [vars(e) for e in t.edits], "selection": self.wave.sel,
        }
        if imported := t.guitar_import:
            state["guitar_import"] = {
                "sections": [vars(section) for section in imported.sections],
                "first": imported.first,
                "bpm_manual": imported.bpm_manual,
                "markers": imported.markers,
            }
        elif not t.legacy_guitar_import:
            # Explicit null distinguishes known manual edits from untracked legacy imports.
            state["guitar_import"] = None
        from . import projects
        try:
            projects.archive(t.key, songs.load(t.key), automatic=True)
        except (OSError, ValueError):
            log.warning("Could not back up song settings")
        try:
            songs.save(t.key, state)
        except OSError:
            log.exception("song settings not saved")

    def _restore_song(self, t: Track):
        """Puts back what was set for this song last time; a value that no longer fits is skipped."""
        d = songs.load(t.key) if t.key else None
        if not d:
            return
        self.restoring = True
        try:
            self.player.eq = tone.restore(d.get("eq"), self.parts)
            self.player.eq_banks = tone.restore_banks(d.get("eq_banks"), self.parts)
            self.eq_b.setChecked(bool(self.player.eq))
            config = d.get("trainer")
            if isinstance(config,list) and len(config)==4 and all(
                    type(v) is int and a<=v<=b for v,(a,b) in zip(config,[(1,30),(50,150),(1,100),(0,30)])):
                self.train_step, self.train_limit, self.train_laps, self.train_rest = config
            t.bpm, t.bpm_manual, t.t0 = float(d["bpm"]), bool(d.get("bpm_manual")), float(d["t0"])
            for seg, k in ((self.style_seg, "style"), (self.bars_seg, "bars"), (self.meter_seg, "meter")):
                if d.get(k) in seg.values:
                    seg.set_value(d[k])
            self.volume.setValue(count_volume(d.get(COUNT_VOLUME_KEY), d.get("volume", 0)))
            voice = self.count_voice.findData(d.get("count_voice"))
            if voice >= 0:
                self.count_voice.setCurrentIndex(voice)
            if isinstance(d.get("parts"), dict):
                self._restore_levels(d["parts"], d.get("muted", []))
            if isinstance(d.get("pans"), dict):
                for name, pan in self.pans.items():
                    value = d["pans"].get(name, 0)
                    pan.setValue(value if isinstance(value, int) and -100 <= value <= 100 else 0)
            visibility = d.get("channel_visibility")
            if isinstance(visibility, dict):
                self.channel_overrides = {k: v for k, v in visibility.items() if k in self.mix_visibility and isinstance(v, bool)}
                self._sync_channels()
            self._set_speed(int(d.get("speed", self.speed)))
            self._set_semis(int(d.get("semis", 0)))
            self.count_enabled.setChecked(bool(d.get("count_enabled", self.count_enabled.isChecked())))
            self.click_all.setChecked(bool(d.get("click_all", self.click_all.isChecked())))
            if d.get("click_voice") in rd.VOICES:
                self.click_voice.set_value(d["click_voice"])
            self.click_db.setValue(int(d.get("click_db", self.click_db.value())))
            self.fill.setChecked(bool(d.get("fill", self.fill.isChecked())))
            self.fill_build.set_value(bool(d.get("fill_build", self.fill_build.value())))
            self._restore_fill_sound(d.get("fill_voice"), d.get("fill_db"), d.get("fill_bars"))
            self.threshold.setValue(int(d.get("threshold", self.threshold.value())))
            saved = tempo.from_json(d.get("sections"), t.duration)
            if saved:
                # Older files have no explicit provenance. Require an exact
                # match to the former detector, including every split and shift.
                automatic = (d.get("rhythm_version") == 1 and saved == t.legacy_proposed
                             or d.get("rhythm_version") == 2 and d.get("automatic_sections") is True)
                if (automatic and t.proposed and not d.get("guitar_import")
                        and not t.bpm_manual and t.t0 == t.analysis.first_downbeat):
                    t.sections = list(t.proposed)
                else:
                    t.sections = saved
            else:
                lead = tempo.index(t.sections, t.t0)
                t.sections[lead] = replace(t.sections[lead], anchor=t.t0)
                if t.bpm_manual and 30 <= t.bpm <= 320:
                    t.sections = [tempo.Section(0, t.bpm, self.meter_seg.value(), t.t0, meter_known=True)]
                elif d.get("meter") in rd.METERS:
                    t.sections = [replace(s, meter=d["meter"]) if not s.meter_known else s for s in t.sections]
            old = t.bars  # the detector grid whose indices were used by the legacy file
            t.zones = []
            for i, row in enumerate(d.get("zones") or []):
                z = zn.Zone(**row)
                if i in (d.get("pause_count_ins") or []):
                    z.count_in = True
                if z.start is not None and z.end is not None and 0 <= z.start < z.end <= t.duration + 1e-6:
                    t.zones.append(z)
                elif 0 <= z.first <= z.last < len(old):
                    a, b = zn.bounds(old, z)
                    t.zones.append(replace(z, start=a, end=b))
            if "dismissed_times" in d:
                t.dismissed_times = [(a, b) for a, b in d["dismissed_times"] if 0 <= a < b <= t.duration + 1e-6]
            else:
                t.dismissed_times = [(old[i].start, old[i].end) for i in d.get("dismissed") or [] if 0 <= i < len(old)]
            t.covered = _bars_of(t.zones)
            t.markers = [(float(a), str(b)) for a, b in d.get("markers") or []]
            imported = d.get("guitar_import")
            t.guitar_import = None
            t.legacy_guitar_import = "guitar_import" not in d and bool(
                t.markers or t.sections != t.proposed or t.bpm_manual or t.t0 != t.analysis.first_downbeat)
            if isinstance(imported, dict):
                sections = tempo.from_json(imported.get("sections"), t.duration)
                first = imported.get("first")
                if sections and isinstance(first, (int, float)) and 0 <= first < t.duration:
                    marks = imported.get("markers")
                    owned = tuple(mark for mark in t.markers if isinstance(marks, list) and list(mark) in marks)
                    t.guitar_import = GuitarProImport(tuple(sections), first, bool(imported.get("bpm_manual")), owned)
            t.edits = timeline.from_json(d.get("audio_edits"), t.duration)
            t.fades = timeline.valid_fades(d.get("audio_fades"), t.duration, t.edits)
            t.hide_cuts = d.get("hide_cuts") is True
            fade = d.get("cut_fade_ms")
            if isinstance(fade, (int, float)) and 0 <= fade <= 100:
                t.cut_fade_ms = float(fade)
            saved_loops = []
            for row in d.get("saved_loops") or []:
                try:
                    loop = timeline.Loop(**row)
                    if isinstance(loop.name, str) and loop.name and 0 <= loop.start < loop.end <= t.duration and .5 <= loop.speed <= 1.5:
                        saved_loops.append(loop)
                except (TypeError, ValueError):
                    continue
            t.saved_loops = tuple(saved_loops)
            self.loop_count_a.setChecked(d.get("loop_count") is True)
            self.suppress_lead.setChecked(d.get("suppress_lead") is True)
            selected = d.get("selection")
            if isinstance(selected, (tuple, list)) and len(selected) == 2 and all(isinstance(x, (int, float)) for x in selected):
                a, b = selected
                if 0 <= a < b <= t.duration:
                    self.wave.sel = (a, b)
                    self._span_selected(False)
            if d.get("loop"):
                self.loop, self.loop_on = tuple(d["loop"]), False
                rate = d.get("loop_rate")
                self.loop_rate = float(rate) if isinstance(rate, (int, float)) and .5 <= rate <= 1.5 else None
                self._apply_loop()
            self.status.setText(_("Настройки этой песни восстановлены"))
        except (KeyError, TypeError, ValueError):
            log.exception("remembered song settings skipped")
        finally:
            self.restoring = False

    def _show_track_values(self):
        t = self.current
        self._section_values()
        self._refresh()

    # --- edits ---

    def _section_values(self):
        t = self.current
        if not t or not t.sections:
            return
        self.section_i = min(self.section_i, len(t.sections) - 1)
        section = t.sections[self.section_i]
        self.bpm_spin.blockSignals(True)
        self.bpm_spin.setRange(min(30., section.bpm), max(320., section.bpm))
        self.bpm_spin.setValue(section.bpm)
        self.bpm_spin.blockSignals(False)
        standard = section.meter in self.meter_seg.values
        self.meter_seg.setVisible(standard)
        self.imported_meter_l.setVisible(not standard)
        if standard:
            self.meter_seg.set_value(section.meter)
        else:
            self.imported_meter_l.setText(section.meter)
        overrides = tempo.changed_sections(t.sections, t.proposed, t.duration) if t.proposed else set()
        if t.proposed and t.t0 != t.analysis.first_downbeat:
            overrides.add(tempo.index(t.sections, t.t0))
        self.lane.set_sections(t.sections, self.section_i, overrides)
        self._enable_tempo_reset()

    def _compare_grids(self, t):
        rows = tempo.grid_differences(t.bars, t.proposed_bars) if t.bars is not t.proposed_bars else []
        self.grid_rows = rows
        self.grid_comparison.setVisible(bool(rows))
        note = self.note_text.text()
        self.note_text.setVisible(bool(note))
        self.beat_note.setVisible(bool(note or rows))
        self.beat_note.setText("⚠ BPM" if rows else "⚠ " + _("Доля 1"))
        self.beat_note.setToolTip(_("Сетка отличается от автоматической. Сравнить") if rows else note)
        if self.beat_note.menu().isVisible():
            self._show_grid_comparison()

    def _inspect_beat(self, row=None):
        self.beat_note.menu().close()
        t, w = self.current, self.wave
        if not (t and t.sections and self.pcm is not None) or self.job:
            return
        if row is None:
            at = w.t0 if w.t0 is not None else t.t0
            start = next((c.time for c in w.clicks if c.lane == "count" and c.time < at), at)
        else:
            if not 0 <= row < len(self.grid_rows):
                return
            at = start = self.grid_rows[row][0]
        i = tempo.index(t.sections, at)
        period = t.sections[i].period
        w.show_range(min(start - .25 * period, at - 2 * period), at + 6 * period)
        # Inspecting the grid must not seek or restart an active transport.
        if self.play_start is None and not self.want_play and not (self.take_panel and self.take_panel.busy()):
            w.set_playhead(self._playable(start), snap=False)
        self.section_i, self.tempo_span = i, None
        self._section_values()
        self._show_detector()

    def _show_grid_comparison(self):
        rows = self.grid_rows
        if not rows:
            return
        heading = _("Текущая и автоматическая сетки")
        columns = (_("Время"), _("Сейчас"), _("Авто"), _("Сдвиг"))
        caption = _("Темп в BPM. Сдвиг до ближайшего автоматического клика в мс. Плюс означает, что текущий клик позже.")
        cells = "".join(f"<th>{s}</th>" for s in columns)
        color = "#8ebdff" if is_dark(QApplication.instance()) else "#0759af"
        content = "".join(f'<tr><td><a href="#{i}" style="color:{color}">{fmt_time(at)}</a></td>'
                          f"<td>{p:.1f}</td><td>{q:.1f}</td><td>{delta*1000:+.0f}</td></tr>"
                          for i, (at, p, q, delta) in enumerate(rows))
        self.grid_comparison.setFixedHeight(min(275, 155 + 26 * len(rows)))
        self.grid_comparison.setHtml(f"<b>{heading}</b><p>{caption}</p>"
                                     f"<table width='100%' cellspacing='4'><tr>{cells}</tr>{content}</table>")

    def _regrid(self):
        t = self.current
        kept = [(z, zn.bounds(t.bars, z)) for z in t.zones or [] if z.kept]
        if (t.proposed_bars and t.sections == t.proposed and t.t0 == t.analysis.first_downbeat
                and not t.bpm_manual and not t.guitar_import):
            t.bars = t.proposed_bars
        elif (t.proposed_bars and t.proposed and not t.bpm_manual and not t.guitar_import
              and t.sections == [replace(t.proposed[0], anchor=t.t0), *t.proposed[1:]]
              and any(e.start == 0 and e.speed is None and 0 < t.t0 - e.end <= .0021 for e in t.edits)
              and abs(t.t0 - t.proposed_bars[0].start) <= .03):
            # The attack changes only the first beat. Keep drum corrections throughout the song.
            first = t.proposed_bars[0]
            t.bars = [replace(first, start=t.t0, beats=[t.t0, *first.beats[1:]]), *t.proposed_bars[1:]]
        else:
            t.bars = tempo.bars(t.sections, t.analysis.beats, t.t0, t.duration)
        self._compare_grids(t)
        t.bpm = t.sections[tempo.index(t.sections, t.t0)].bpm
        t.zones = [zn.mapped(z, t.bars, a, b) for z, (a, b) in kept] if t.bars else []
        t.dismissed = {i for i, bar in enumerate(t.bars)
                       if any(a <= (bar.start + bar.end) / 2 < b for a, b in t.dismissed_times)}
        t.covered = _bars_of(t.zones)
        t.zones_key = None
        self.mix_seq += 1
        if t.energy is not None and len(t.energy) > 1:
            scale = self.sr / max(1, self.sr // 100)
            edges = np.clip(np.rint(np.array([b.start for b in t.bars] + [t.duration]) * scale).astype(int),
                            0, len(t.energy) - 1)
            power = np.diff(t.energy[edges]) / np.maximum(1, np.diff(edges))
            t.bar_db = (10 * np.log10(np.maximum(power, 1e-24)) - t.ref_db).tolist()
        self.wave.bars = t.bars
        self.wave.beats = [p for b in t.bars for p in b.beats]
        self.wave.downs = [b.start for b in t.bars if b.accent]
        self.wave.current_zone = None
        self._section_values()

    def _set_map(self, sections, t0=None, markers=None, bpm_manual=None, guitar_import=...):
        t = self.current
        if not sections or (sections == t.sections and (t0 is None or t0 == t.t0)
                            and (markers is None or markers == t.markers)
                            and (bpm_manual is None or bpm_manual == t.bpm_manual)
                            and (guitar_import is ... or guitar_import == t.guitar_import)):
            return
        old_lead = min((c.time for c in self.wave.clicks), default=self.current.t0)
        self._snap_undo()
        if t0 is not None:
            t.t0 = t0
        if markers is not None:
            t.markers = self.wave.markers = markers
        if bpm_manual is not None:
            t.bpm_manual = bpm_manual
        if guitar_import is not ...:
            t.guitar_import = guitar_import
            t.legacy_guitar_import = False
        t.sections = sections
        self._regrid()
        self._show_track_values()
        self._show_detector()
        self._snap_undo()
        self._song_changed()
        self._auto_zones()
        if self.play_start is not None:
            new_lead = min((c.time for c in self.wave.clicks), default=self.current.t0)
            if new_lead < min(old_lead, self.play_start) - .001:
                self._restart_preview()
            else:
                self._swap_clicks()
        else:
            self._queue_preview()

    def _import_guitar_pro(self):
        t = self.current
        if not (t and t.analysis and self.pcm is not None) or self.job:
            return
        title = _("Импорт темпотрека Guitar Pro")
        types = " ".join("*" + ext for ext in sorted(guitar_pro.EXTENSIONS))
        name, _filter = QFileDialog.getOpenFileName(self, title, str(t.path.parent), f"Guitar Pro ({types})")
        if not name:
            return
        try:
            score = guitar_pro.read(Path(name))
        except Exception as e:
            log.warning("Guitar Pro import failed: %s", e)
            QMessageBox.warning(self, title, _("Не удалось прочитать Guitar Pro: {error}", error=e))
            return

        dialog = QDialog(self, windowTitle=title)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(_("Совместите такт табулатуры с нужным местом записи. Можно щёлкнуть по волне или ввести время."),
                                wordWrap=True))
        fields = QGridLayout()
        measure = QSpinBox(minimum=1, maximum=len(score.starts), value=2 if score.pickup else 1)
        at = QDoubleSpinBox(minimum=0, maximum=max(0., t.duration - .001), decimals=3, singleStep=.01,
                            value=max(0., self.wave.play_t if self.wave.play_t is not None else t.t0))
        second = QCheckBox(_("Вторая точка привязки"), enabled=len(score.starts) > 1)
        first_point = QRadioButton(_("Точка 1"), checked=True)
        second_point = QRadioButton(_("Точка 2"), enabled=False)
        last_marker = score.markers[-1][0] if score.markers else score.starts[-1]
        if last_marker <= score.starts[measure.value() - 1]:
            last_marker = score.starts[-1]
        later = QSpinBox(minimum=1, maximum=len(score.starts), value=score.starts.index(last_marker) + 1, enabled=False)
        later_at = QDoubleSpinBox(minimum=0, maximum=at.maximum(), decimals=3, singleStep=.01, enabled=False)
        fields.addWidget(QLabel(_("Такт табулатуры по порядку звучания")), 0, 1)
        fields.addWidget(QLabel(_("Место в записи, секунды")), 0, 2)
        for row, (point, bar, seconds) in enumerate(((first_point, measure, at), (second_point, later, later_at)), 1):
            fields.addWidget(point, row, 0)
            fields.addWidget(bar, row, 1)
            fields.addWidget(seconds, row, 2)
        fields.addWidget(second, 3, 0, 1, 3)
        auto = QCheckBox(_("Подогнать такты по записи"))
        auto.setToolTip(_("Использует найденные сильные доли. Указанные вручную точки остаются на месте."))
        fields.addWidget(auto, 4, 0, 1, 3)
        layout.addLayout(fields)

        class AlignmentWave(Wave):
            def mousePressEvent(wave, event):
                if event.button() == Qt.LeftButton:
                    (later_at if second_point.isChecked() else at).setValue(wave.t_of(event.position().x()))

        wave = AlignmentWave()
        wave.setToolTip(_("Щелчок по волне совмещает с этим местом выбранный такт."))
        wave.setMinimumWidth(620)
        wave.env, wave.peak, wave.duration = self.wave.env, self.wave.peak, t.duration
        lane = wave.lane = TempoLane(wave)
        lane.setAttribute(Qt.WA_TransparentForMouseEvents)
        layout.addWidget(lane)
        layout.addWidget(wave)
        overview = Overview(wave, 46)
        layout.addWidget(overview)
        overview.markerClicked.connect(lambda i: wave.show_range(wave.markers[i][0] - 4, wave.markers[i][0] + 8))
        summary = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        layout.addWidget(summary)
        if score.has_jumps or score.has_ramps:
            details = []
            if score.has_jumps:
                details.append(_("Переходы D.C., D.S. и Coda читаются в порядке записи тактов."))
            if score.has_ramps:
                details.append(_("Плавные изменения темпа импортируются как ступенчатые."))
            layout.addWidget(QLabel(" ".join(details), wordWrap=True))
        buttons = QHBoxLayout()
        buttons.addStretch()
        apply = QPushButton(_("Применить"), objectName="primary", default=True, clicked=dialog.accept)
        add_buttons(buttons, dialog, apply)
        layout.addLayout(buttons)

        def anchors():
            return (later.value() - 1, later_at.value()) if second.isChecked() else None

        alignment = None

        def update_preview(_value=None):
            nonlocal alignment
            other = anchors()
            ordered = other is None or (other[0] > measure.value() - 1 and other[1] > at.value())
            end = 0.
            note = ""
            fit = None
            try:
                bar, time = measure.value() - 1, at.value()
                sections, first, marks = score.aligned(bar, time, t.duration, other)
                offset, scale = score.alignment(bar, time, other)
                end = score.duration * scale + offset
                if auto.isChecked():
                    fit = score.fit_bars(bar, time, t.duration, t.analysis.downbeats, other)
                    if fit is None:
                        note = _("Мало совпадений с записью. Уточните точки или отключите автопривязку.")
                    else:
                        sections, first, marks, end, matched, eligible = fit
                        note = _("Совпали сильные доли: {matched} из {total}.", matched=matched, total=eligible)
            except ValueError:
                sections, first, marks = [], None, []
            alignment = (sections, first, marks)
            bars = tempo.bars(sections, (), first, t.duration) if sections else []
            wave.t0, wave.bars, wave.markers = first, bars, marks
            wave.beats = [beat for bar in bars for beat in bar.beats]
            wave.downs = [bar.start for bar in bars if bar.accent]
            focus_at = later_at.value() if second_point.isChecked() else at.value()
            wave.play_t = focus_at
            lane.set_sections(sections, tempo.index(sections, focus_at) if sections else -1)
            wave.show_range(focus_at - 4, focus_at + 8)
            summary.setText(_("В записи: участков — {sections}, меток — {markers}. Конец табулатуры — {end}.",
                              sections=len(sections), markers=len(marks), end=fmt_short(end)) if bars else
                            _("Выберите привязку, при которой сетка попадает в запись.") if ordered else
                            _("Вторая точка должна быть позже первой и в табулатуре, и в записи."))
            if note:
                summary.setText(f"{summary.text()} {note}")
            apply.setEnabled(bool(bars) and (not auto.isChecked() or fit is not None))

        def enable_second(on):
            for control in (second_point, later, later_at):
                control.setEnabled(on)
            (second_point if on else first_point).setChecked(True)
            update_preview()

        later_at.setValue(at.value() + score.starts[later.value() - 1] - score.starts[measure.value() - 1])
        for control in (measure, at, later, later_at):
            control.valueChanged.connect(update_preview)
        first_point.toggled.connect(update_preview)
        second_point.toggled.connect(update_preview)
        second.toggled.connect(enable_second)
        auto.toggled.connect(update_preview)
        update_preview()
        if run_dialog(dialog) != QDialog.Accepted or t is not self.current:
            return
        sections, first, marks = alignment
        imported = t.guitar_import
        previous = set(imported.markers) if imported else set()
        combined = [mark for mark in t.markers if mark not in previous]
        added = []
        for stamp, label in marks:
            if not any(abs(stamp - old) <= .001 and label == text for old, text in combined):
                combined.append((stamp, label))
                added.append((stamp, label))
        original = imported or GuitarProImport(tuple(t.sections), t.t0, t.bpm_manual)
        self._set_map(sections, t0=first, markers=sorted(combined), guitar_import=replace(original, markers=tuple(added)))
        self.wave.show_range(at.value() - 4, at.value() + 8)
        self.status.setText(_("Темпотрек Guitar Pro импортирован"))

    def _remove_guitar_pro(self):
        t = self.current
        if not (t and t.analysis and t.proposed) or self.job:
            return
        imported = t.guitar_import
        if imported:
            owned = set(imported.markers)
            markers = [mark for mark in t.markers if mark not in owned]
            message = _("Вернём темп, размеры и первую долю к состоянию до импорта. Ручные метки сохранятся.")
        elif t.legacy_guitar_import:
            markers = []
            message = _("Вернём темп, размеры и первую долю по автоанализу.")
            if t.markers:
                message += "\n\n" + _("Старая версия не различала метки Guitar Pro и ручные. Удалятся все метки.")
        else:
            return

        dialog = QDialog(self, windowTitle="Guitar Pro")
        dialog.setFixedWidth(440)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(12)
        heading = QLabel(_("Удалить импорт Guitar Pro?"))
        heading.setStyleSheet("font-size: 18px; font-weight: 600")
        layout.addWidget(heading)
        body = QLabel(message, dialog, wordWrap=True)
        layout.addWidget(body)
        body.ensurePolished()
        body.setMinimumHeight(body.heightForWidth(dialog.width() - layout.contentsMargins().left()
                                                  - layout.contentsMargins().right()))
        count = len(t.markers) - len(markers)
        if count:
            layout.addWidget(QLabel(_("Будет удалено меток: {n}", n=count), objectName="field"))
        layout.addSpacing(4)
        buttons = QHBoxLayout()
        buttons.addStretch()
        remove = QPushButton(_("Удалить импорт"), objectName="primary", clicked=dialog.accept, autoDefault=False)
        remove.setStyleSheet("QPushButton#primary {background: #ba343b; color: white;}"
                             "QPushButton#primary:pressed {background: #95282e;}")
        cancel = add_buttons(buttons, dialog, remove)
        cancel.setDefault(True)
        layout.addLayout(buttons)
        cancel.setFocus()
        if run_dialog(dialog) != QDialog.Accepted or t is not self.current or self.job:
            return
        if not imported and t.key and t.markers:
            try:
                songs._write(songs.folder() / "recovery" / f"{t.key}-{time.time_ns()}.json",
                             {"markers": t.markers, "sections": [vars(x) for x in t.sections], "t0": t.t0})
            except OSError as exc:
                QMessageBox.warning(self, "Guitar Pro", str(exc))
                return
        self.section_i, self.tempo_span = 0, None
        self._set_map(list(imported.sections if imported else t.proposed),
                      t0=imported.first if imported else t.analysis.first_downbeat,
                      bpm_manual=imported.bpm_manual if imported else False, markers=markers, guitar_import=None)

    def _select_section(self, i):
        self.section_i = i
        self.tempo_span = self._section_bounds()
        self._section_values()
        self._show_detector()
        self._speed_bpm()

    def _edit_tempo_section(self, i, position, span=None):
        t = self.current
        if not t or not 0 <= i < len(t.sections):
            return
        self._select_section(i)
        sections = t.sections
        section = sections[i]
        a, b = span or self._section_bounds()

        popup = QDialog(self, Qt.Popup)
        popup.setAttribute(Qt.WA_DeleteOnClose)
        popup.setWindowTitle(_("Темп и размер"))
        studio.decorate(popup, 672, reusable=True)
        popup.setStyleSheet(popup.styleSheet() + """
            QPushButton { padding:6px 11px; min-height:22px; font-size:14px; }
            QPushButton[seg] { border-radius:9px; padding:6px 10px; }
            QPushButton#tempoTap { background:rgba(40,148,245,50); }
            QPushButton#tempoTap:pressed { background:rgba(40,148,245,100); }
        """)
        layout = QVBoxLayout(popup)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(11)
        scope = Segmented([(_("Участок"), False), (_("Вся песня"), True)], False, stretch=True, rounded=True)
        scope.layout().setSpacing(4)
        scope.setMaximumWidth(285)
        bounds = QLabel(objectName="secondary")
        studio.row(layout, scope, None, bounds)
        preview = PauseWave(self.wave.env, a, b)
        layout.addWidget(preview)
        bpm = TempoSpin(minimum=min(30., section.bpm), maximum=max(320., section.bpm), decimals=2,
                        singleStep=.1, value=section.bpm, alignment=Qt.AlignCenter, accessibleName="BPM")
        bpm.setButtonSymbols(QAbstractSpinBox.NoButtons)
        bpm.setFixedSize(144, 46)
        bpm.setStyleSheet("QDoubleSpinBox { font-size:29px; font-weight:650; border:0;"
                          " border-radius:9px; padding:0; background:rgba(118,145,176,30) }")
        initial_bpm = bpm.value()
        unit = QLabel(objectName="secondary")
        half = QPushButton("÷2", toolTip=_("Уменьшить темп вдвое"), clicked=lambda: bpm.setValue(bpm.value()/2))
        double = QPushButton("×2", toolTip=_("Удвоить темп"), clicked=lambda: bpm.setValue(bpm.value()*2))
        meters = list(dict.fromkeys([*rd.METERS, section.meter]))
        meter = Segmented([(m, m) for m in meters], section.meter, stretch=True)
        meter.layout().setSpacing(5)
        meter.setAccessibleName(_("Размер участка"))
        meter_touched = False

        def tap():
            popup.reject()
            QTimer.singleShot(0, self, lambda: self._tap_span(t, (a, b))
                              if self.current is t and t.sections is sections else None)

        tap_button = QPushButton(_("Темп на слух"), objectName="tempoTap", clicked=tap,
                                 toolTip=_("Настучать темп участка"))
        controls = studio.row(layout, half, bpm, unit, double, tap_button)
        controls.setStretch(4, 1)
        screen = QApplication.screenAt(position) or self.screen()
        area = screen.availableGeometry()
        if len(meters) > 3 or area.width() < 720:
            layout.addWidget(meter)
        else:
            controls.addSpacing(8)
            controls.addWidget(meter)
        actions = QHBoxLayout()
        layout.addLayout(actions)
        restore = None
        if span is None and t.proposed:
            original = self._restored_section(t, i)

            def reset():
                popup.reject()
                if t is self.current and t.sections is sections:
                    self.section_i = i
                    self._reset_tempo()

            restore = QPushButton(_("Сбросить участок"), clicked=reset)
            actions.addWidget(restore)
        actions.addStretch()
        ok = QPushButton(_("Готово"), objectName="go", clicked=popup.accept)
        actions.addWidget(QPushButton(_("Отмена"), clicked=popup.reject))
        actions.addWidget(ok)
        for button in popup.findChildren(QPushButton):
            button.setAutoDefault(False)
        ok.setDefault(True)

        def proposed():
            if scope.value():
                return tempo.constant_tempo(sections, t.t0, bpm.value())
            value = bpm.value() if bpm.value() != initial_bpm else None
            signature = meter.value() if meter_touched else None
            if value is None and signature is None:
                return sections
            return tempo.edit_span(sections, a, b, t.duration, bpm=value, meter=signature, grid=t.bars)

        def redraw():
            candidate = proposed()
            bars = t.bars if candidate is sections else tempo.bars(candidate, t.analysis.beats, t.t0, t.duration)
            preview.marks = [(at, j == 0 and bar.accent) for bar in bars
                             if bar.end > a and bar.start < b for j, at in enumerate(bar.beats) if a <= at < b]
            preview.update()

        refresh = QTimer(popup, singleShot=True, interval=65, timeout=redraw)

        def changed():
            whole = scope.value()
            half.setEnabled(bpm.value()/2 >= bpm.minimum())
            double.setEnabled(bpm.value()*2 <= bpm.maximum())
            signature = section.meter if whole else meter.value()
            unit.setText("♩. BPM" if rd.meter_shape(signature)[1] == 3 else "BPM")
            meter.setEnabled(not whole)
            tap_button.setEnabled(not whole)
            if restore:
                restore.setEnabled(not whole and original != sections)
            bounds.setText(_("Размеры сохранятся") if whole else f"{fmt_short(a)} – {fmt_short(b)}")
            refresh.start()

        def choose_meter(_value):
            nonlocal meter_touched
            meter_touched = True
            changed()

        scope.changed.connect(changed)
        meter.changed.connect(choose_meter)
        bpm.valueChanged.connect(changed)
        changed()
        refresh.stop()
        redraw()

        def apply():
            if t is not self.current or sections is not t.sections:
                return
            bpm.interpretText()
            candidate = proposed()
            if candidate is not sections:
                if scope.value():
                    self._set_map(candidate, bpm_manual=True)
                else:
                    self._set_map(candidate)

        popup.accepted.connect(apply)
        popup.adjustSize()
        x = min(max(position.x() - popup.width()//2, area.left()), max(area.left(), area.right() - popup.width() + 1))
        y = self.lane.mapToGlobal(QPoint(0, self.lane.height())).y() + 5 if self.lane.isVisible() else position.y() + 8
        if y + popup.height() > area.bottom():
            y = position.y() - self.lane.height() - popup.height()
        popup.move(x, max(area.top(), y))
        popup.show()
        bpm.setFocus()
        bpm.selectAll()

    def _split_section(self, at):
        t = self.current
        if t and t.sections and 0 < at < t.duration:
            sections = tempo.split(t.sections, at, t.duration)
            self.section_i, self.tempo_span = tempo.index(sections, at), None
            self._set_map(sections)
            self.tempo_span = self._section_bounds()

    def _move_section(self, i, at):
        t = self.current
        if not t or not 0 < i < len(t.sections):
            return
        end = t.sections[i + 1].start if i + 1 < len(t.sections) else t.duration
        at = float(np.clip(at, t.sections[i - 1].start + .02, end - .02))
        if t.sections[i - 1].start < at < end:
            self._set_map([*t.sections[:i], replace(t.sections[i], start=at), *t.sections[i + 1:]])
            self._select_section(i)

    def _join_sections(self, first, last):
        t = self.current
        if t and 0 <= first < last < len(t.sections):
            self.section_i = first
            self._set_map([*t.sections[:first + 1], *t.sections[last + 1:]])
            self._select_section(first)

    def _shift_section(self, i, dt):
        t = self.current
        if t and t.sections and abs(dt) > 1e-6:
            s = t.sections[i]
            self._select_section(i)
            shift = float(np.clip(s.shift + dt, -t.duration, t.duration))
            self._set_map([*t.sections[:i], replace(s, shift=shift), *t.sections[i + 1:]])

    def _wave_phase(self, at, dt):
        if self.current and self.current.sections:
            self._shift_section(tempo.index(self.current.sections, at), dt)

    def _section_bounds(self):
        t, i = self.current, self.section_i
        return t.sections[i].start, t.sections[i + 1].start if i + 1 < len(t.sections) else t.duration

    def _bpm_edited(self, v: float):
        t = self.current
        if t and t.sections and not self.restoring:
            a, b = self._section_bounds()
            self._set_map(tempo.edit_span(t.sections, a, b, t.duration, bpm=v, grid=t.bars))

    def _scale_bpm(self, k: float):
        self._bpm_edited(float(np.clip(self.bpm_spin.value() * k, 30, 320)))

    def _tap(self):
        """Opens the tap window over the playing song; Apply sets the tempo."""
        t = self.current
        if not (t and t.analysis and self.pcm is not None):
            return
        span = self.wave.sel or (self.loop if self.loop_on else None)
        if not span and self.lane.selection is not None:
            group = sorted(self.lane.selection)
            if group and group[-1] - group[0] + 1 != len(group):
                self.status.setText(_("Для Tap Tempo выберите соседние участки"))
                return
            if group and group[-1] < len(t.sections):
                span = (t.sections[group[0]].start, t.sections[group[-1]+1].start
                        if group[-1]+1 < len(t.sections) else t.duration)
        elif not span:
            span = self.tempo_span
        if not span:
            at = self._here()
            at = t.t0 if at is None else max(0, at)
            i = self.wave._bar_at(at)
            if i is None:
                span = (at, min(t.duration, at + 8 * t.sections[tempo.index(t.sections, at)].period))
            else:
                span = (t.bars[i].start, t.bars[min(len(t.bars) - 1, i + 3)].end)
        self._tap_span(t, span)

    def _tap_span(self, t: Track, span: tuple[float, float]):
        if t is not self.current or not t.sections or self.pcm is None:
            return
        a, b = max(0.0, span[0]), min(t.duration, span[1])
        if b - a < .02:
            return
        sections = t.sections
        settings = self._playback_settings()
        speed, clock = settings.speed, None
        if t.edits or settings.practice or settings.training:
            clock = edit_clock(t, settings)
            lo, hi = round(a * self.sr), round(b * self.sr)
            length = clock.output_at(hi / self.sr) - clock.output_at(lo / self.sr)
            if length < .02:
                return
            audible = sum(end - start for start, end, _ in clock.slices(lo / self.sr, hi / self.sr))
            speed = audible / length
        self._stop()
        if clock or speed != 1.:
            self._run(tap_audio_job, t, self.pcm, self.sr, a, b, clock, speed, on_done=self._tap_ready)
            return
        self._show_tap(t, sections, a, b, speed, None)

    def _tap_ready(self, result):
        self._finish()
        t, sections, a, b, speed, prepared = result
        if t is self.current and sections is t.sections:
            self._show_tap(*result)

    def _show_tap(self, t, sections, a, b, speed, prepared):
        s = t.sections[tempo.index(t.sections, a)]
        d = TapDialog(self, self.pcm, self.sr, a, b, s.bpm, speed, prepared)
        if run_dialog(d) == QDialog.Accepted and d.valid and t is self.current and t.sections is sections:
            updated = tempo.edit_span(sections, a, b, t.duration, bpm=d.bpm, grid=t.bars)
            self.section_i = tempo.index(updated, a)
            self.tempo_span = (a, b)
            self._set_map(updated)

    def _meter_changed(self, meter: str):
        t = self.current
        if t and t.sections and not self.restoring:
            a, b = self._section_bounds()
            self._set_map(tempo.edit_span(t.sections, a, b, t.duration, meter=meter, grid=t.bars))

    def _marker_moved(self, t0: float):
        t = self.current
        if t and t.sections:
            at = float(np.clip(t0, 0, max(0, t.duration - .001)))
            i = tempo.index(t.sections, at)
            sec = replace(t.sections[i], anchor=at, shift=0)
            self._set_map([*t.sections[:i], sec, *t.sections[i + 1:]], t0=at)

    @staticmethod
    def _restored_section(t, i):
        marker = t.t0 if t.t0 != t.analysis.first_downbeat else None
        return tempo.restore_section(t.sections, t.proposed, i, t.duration, marker=marker)

    def _reset_tempo(self):
        """Restore the detected grid in the selected tempo section."""
        t = self.current
        if t and t.sections and t.proposed:
            i = self.section_i
            restored = self._restored_section(t, i)
            if restored != t.sections:
                self.section_i = tempo.index(restored, t.sections[i].start)
                self.tempo_span = None
                self._set_map(restored)
                self._song_changed()

    def _enable_tempo_reset(self):
        t = self.current
        ready = bool(t and t.analysis and t.proposed and not self.job)
        changed = ready and (t.sections != t.proposed or t.bpm_manual or t.t0 != t.analysis.first_downbeat)
        self.reset_tempo_map_b.setEnabled(bool(changed))
        removable = ready and bool(t.guitar_import or (t.legacy_guitar_import and (changed or t.markers)))
        self.remove_gp_a.setEnabled(removable)
        self.remove_gp_b.setVisible(removable)
        self.remove_gp_b.setEnabled(removable)

    def _reset_tempo_map(self):
        t = self.current
        if not (t and t.analysis and t.proposed) or self.job:
            return
        self.section_i, self.tempo_span = 0, None
        self._set_map(list(t.proposed), t0=t.analysis.first_downbeat, bpm_manual=False)
        self._song_changed()

    def _reset_t0(self):
        """The first downbeat the detector found."""
        t = self.current
        if t and t.analysis:
            self._marker_moved(t.analysis.first_downbeat)

    def _enable_click_panels(self):
        # Keep the layout intact. Disable direct children so that composite
        # controls retain their internal state, including a manual MIDI choice.
        for panel, switch in zip(self.click_panels, (self.count_enabled, self.click_all, self.fill), strict=True):
            for control in panel.findChildren(QWidget, options=Qt.FindDirectChildrenOnly):
                if control not in (switch, self.bars_seg, self.gap_b):
                    control.setEnabled(switch.isChecked())
        self.bars_seg.setEnabled(self.count_enabled.isChecked() and self.style_seg.value() != "midi")

    def _count_toggled(self, _on):
        self._enable_click_panels()
        if not self.restoring:
            self._refresh()
            self._restart_preview()

    def _reset_metro(self):
        self.gap = None
        self.gap_b.setChecked(False)
        st = QSettings()
        with QSignalBlocker(self.click_voice), QSignalBlocker(self.click_db), QSignalBlocker(self.click_all):
            self.click_all.setChecked(pref_bool(DEFAULTS + "click_all", False))
            self.click_voice.set_value(st.value(DEFAULTS + "click_voice", METRONOME_VOICE_DEFAULT))
            self.click_db.setValue(count_volume(st.value(DEFAULTS + "click_db", 0)))
        self._labels()
        self._click_all_toggled(self.click_all.isChecked())

    def _reset_pauses(self):
        st = QSettings()
        with QSignalBlocker(self.fill), QSignalBlocker(self.fill_voice), QSignalBlocker(self.fill_db):
            self.fill.setChecked(pref_bool(FILL_KEY, True))
            self.fill_build.set_value(default_pause_build())
            self._restore_fill_sound(st.value(DEFAULTS + "fill_voice"), st.value(DEFAULTS + "fill_db", 0),
                                     st.value(DEFAULTS + "fill_bars", -1, type=int))
        try:
            self.threshold.setValue(int(st.value(THRESHOLD_KEY, zn.QUIET_DB)))
        except (TypeError, ValueError):
            self.threshold.setValue(int(zn.QUIET_DB))
        self._labels()
        self._fill_toggled(self.fill.isChecked())

    def _reset_count(self):
        """The count-in from the saved defaults, or the factory one when none are saved."""
        st = QSettings()
        saved = st.value(DEFAULTS + "style") is not None
        for seg, key, cast, factory in ((self.style_seg, "style", str, "buildup"), (self.bars_seg, "bars", int, 2)):
            try:
                v = cast(st.value(DEFAULTS + key)) if saved else factory
            except (TypeError, ValueError):
                v = factory
            seg.set_value(v if v in seg.values else factory)
        with QSignalBlocker(self.count_enabled), QSignalBlocker(self.volume), QSignalBlocker(self.count_voice):
            self.count_enabled.setChecked(pref_bool(DEFAULTS + "count_enabled", True))
            self.volume.setValue(count_volume(st.value(DEFAULTS + COUNT_VOLUME_KEY), st.value(DEFAULTS + "volume", 0))
                                 if saved else 0)
            voice = self.count_voice.findData(st.value(DEFAULTS + "count_voice", COUNT_VOICE_DEFAULT))
            self.count_voice.setCurrentIndex(voice if voice >= 0 else self.count_voice.findData(COUNT_VOICE_DEFAULT))
        self.pattern = None
        self.style_seg.group.button(2).setToolTip(_("Выбрать MIDI-файл для отсчёта."))
        self._labels()
        self._count_toggled(self.count_enabled.isChecked())

    def _use_alt(self):
        if self.current and self.current.analysis.alt_downbeat is not None:
            self._marker_moved(self.current.analysis.alt_downbeat)

    def _style_changed(self, style: str):
        if style == "midi":
            f, _sel = QFileDialog.getOpenFileName(self, _("MIDI-шаблон"), "", "MIDI (*.mid *.midi)")
            if f:
                self.pattern = Path(f)
                self.style_seg.group.button(2).setToolTip(self.pattern.name)
            elif not self.pattern:
                self.style_seg.set_value("buildup")
        self._enable_click_panels()
        self._refresh()

    def _sync_gains(self):
        self.player.routing = (
            {k: 0. if self.mute_b[k].isChecked() else keep(s.value()) for k, s in self.parts.items()},
            {k for k, b in self.solo_b.items() if b.isChecked()},
        )

    def _gains(self, name, value):
        if value == MUTE:
            self.bottomed.add(name)
            self.mute_b[name].setChecked(True)
        else:
            self.last_levels[name] = value
            if name in self.bottomed:
                self.bottomed.discard(name)
                self.mute_b[name].setChecked(False)
        self._sync_gains()
        self._song_changed()
        if name == "click" or value == MUTE:
            return

        # A preview started with all parts as they are has no stems to turn down: rebuild it with them. With
        # the pause fill on, the pause search separates the whole song anyway and rebuilds the preview after,
        # so a second, excerpt-only separation would only cost time.
        if (not self.conserve_resources and self.play_start is not None and not self.player.src[1].keys() - {"click"}
                and any(g < 1 for k, g in self.player.gains.items() if k != "click")
                and not (self._filling() and self._full_stems() is None) and not cloud_on()):
            self._restart_preview(separate=True)

    def _labels(self):
        self.volume_l.setText(_("{v:+d} дБ", v=self.volume.value()))
        self.click_db_l.setText(_("{v:+d} дБ", v=self.click_db.value()))
        self.fill_db_l.setText(_("{v:+d} дБ", v=self.fill_db.value()))
        self.threshold_l.setText(_("{v:+d} дБ", v=self.threshold.value()))
        for name, slider in self.parts.items():
            slider.show_level(self.mute_b[name].isChecked(), self.part_l[name], self.meters[name])

    def settings(self) -> Settings:
        levels = {}
        muted = self._muted_parts()
        for name, s in self.parts.items():
            if name != "click" and (s.value() != 0 or name in muted):
                levels[name] = float("-inf") if name in muted or s.value() == MUTE else float(s.value())
        out_root, group = output_prefs()
        t = self.current
        lead_meter = t.sections[tempo.index(t.sections, t.t0)].meter if t and t.sections else self.meter_seg.value()
        return Settings(
            style=self.style_seg.value(), bars=self.bars_seg.value(), meter=lead_meter,
            eq=self.player.eq.copy(), train_step=self.train_step, train_limit=self.train_limit,
            pattern=self.pattern, volume_db=float(self.volume.value()),
            levels=levels, pans=self.player.pans, pre_roll="trim" if self.trim.isChecked() else "keep", fmt=export_format(),
            click_bus_db=float("-inf") if "click" in muted else self.parts["click"].value(),
            click_pan=self.player.click_pan,
            out_root=out_root, group=group, fill=self._filling(), click_all=self.click_all.isChecked(),
            fill_voice=self.fill_voice.currentData(), fill_db=self.fill_db.value(), fill_bars=self.fill_bars.value(),
            click_voice=self.click_voice.value(), click_db=float(self.click_db.value()), fill_build=self.fill_build.value(),
            threshold=float(self.threshold.value()), speed=self.speed / 100, semis=float(self.semis),
            split=pref_bool(EXPORT_SPLIT, False), normalize=pref_bool(EXPORT_NORM, False),
            limit_click=pref_bool(EXPORT_LIMIT, True), output_bits=export_value(EXPORT_BITS, (16, 24), 0),
            mp3_kbps=export_value(EXPORT_KBPS, io.BITRATES, 320),
            output_rate=export_value(EXPORT_RATE, io.RATES, 0),
            count_voice=self.count_voice.currentData(), count_enabled=self.count_enabled.isChecked(),
            suppress_lead=self.suppress_lead.isChecked(),
        )

    def _playback_settings(self) -> Settings:
        s = self.settings()
        s.gap = self.gap
        if self.loop_on and self.loop and self.audition_end is None:
            s.loop_span = self.loop
            if self.loop_rate is not None:
                s.practice = timeline.Edit(*self.loop, self.loop_rate)
            if self.trainer_steps:
                s.training = (*self.loop, self.trainer_steps)
        return s

    def _show_trainer(self):
        # Only Start and Stop change the active state, never the click that opens the dialog.
        self._sync_trainer()
        studio.trainer(self)

    def _sync_trainer(self, clock=None):
        active = self.trainer_a.isChecked() and self.loop_on and self.loop is not None
        self.trainer_b.setChecked(active)
        if active:
            if clock is None:
                clock = edit_clock(self.current, self._playback_settings())
            speed = round(clock.rate_at(self.loop[0]) * 100)
            self.trainer_b.setText(f"{speed} → {self.train_limit}%")
        else:
            self.trainer_b.setText(_("Тренажёр"))

    def _reset_trainer(self, _on: bool = False):
        self.player.laps = 0
        if self.trainer_steps:
            self.trainer_steps = 0
            self._refresh()
            self._restart_preview()
        else:
            if self.loop_on and self.play_start is not None and self.train_rest:
                self._apply_loop()
            self._sync_trainer()

    def _routine_step(self):
        if not self.routine:
            return
        self.routine_advancing = True
        try:
            self._stop()
            a, b, speed = self.routine[0]
            self._activate_loop((a,b), speed / 100)
        finally:
            self.routine_advancing = False
        if not self.want_play and self.play_start is None:
            self._end_routine()

    def _stored_loop(self):
        return self.routine_saved[:3] if self.routine_saved else (self.loop, self.loop_rate, self.loop_on)

    def _end_routine(self):
        if self.routine_saved is None:
            return
        self.loop, self.loop_rate, self.loop_on, trainer = self.routine_saved
        self.routine_saved = None
        self.routine.clear()
        self.player.single_lap = False
        self.trainer_a.setChecked(trainer)
        self._apply_loop()
        self._refresh()

    def _advance_trainer(self):
        self.player.laps = 0
        t = self.current
        before = edit_clock(t, self._playback_settings())
        if not any(rate < self.train_limit / 100 - 1e-8 for _, _, rate in before.slices(*self.loop)):
            return
        self.trainer_steps += 1
        self._refresh()
        self._restart_preview()
        after = edit_clock(t, self._playback_settings())
        rates = [round(rate * 100) for _, _, rate in after.slices(*self.loop)]
        shown = str(min(rates)) if min(rates) == max(rates) else f"{min(rates)}–{max(rates)}"
        self.status.setText(_("Тренажёр: скорость {pct}%", pct=shown))

    def _refresh(self, *_args):
        self._song_changed()
        self._refresh_waveform()

    def _refresh_waveform(self):
        t = self.current
        if not t or not t.analysis:
            return
        s = self._playback_settings()
        clock = None
        try:
            if audible_edits(t, s):
                clock = edit_clock(t, s)
                clicks = [replace(c, time=clock.source_at(c.time)) for c in edited_clicks(t, s, clock)]
            else:
                clicks = clicks_for(t, s)
            if clicks != self.wave.clicks:  # a new list redraws the cached click layer
                self.wave.clicks = clicks
        except Exception as e:  # unreadable or empty MIDI pattern
            self.wave.clicks = []
            self.status.setText(str(e), error=True)
        # The overview always reserves the count-in, even while it is silent.
        # Keep display-only hits out of the waveform's audible click list.
        preview = self.wave.clicks
        if not self.count_enabled.isChecked():
            try:
                enabled = replace(s, count_enabled=True)
                if clock is not None:
                    preview = [replace(c, time=clock.source_at(c.time)) for c in edited_count(t, enabled, clock)]
                else:
                    preview = count_clicks(t, enabled)
            except (ValueError, OSError, EOFError):
                preview = []  # missing or invalid MIDI must not disable playback
        lead, times = [], []
        for c in preview:
            if c.lane != "count":
                break
            times.append(c.time)
            lead.append(c.gain * (1.22 if c.accent else 1.))
        peak = max(lead, default=0)
        positions = ()
        if len(times) > 1 and times[-1] > times[0]:
            positions = tuple((x - times[0]) / (times[-1] - times[0]) for x in times)
        self.count_strip.show_beats(tuple(g / peak for g in lead) if peak else (), positions=positions)
        self.wave.overview.start = min(0., times[0]) if times else 0.
        self.wave.t0 = entry_beat(t, clock) if clock else t.t0
        self.wave.zones = t.zones or []
        self._sync_edits(t)
        self.wave.fill = self._filling()
        self.wave.fill_bars = self.fill_bars.value()
        self.wave.threshold_db = float(self.threshold.value())
        self.wave.ref_db = t.ref_db
        if self.trainer_a.isChecked():
            self._sync_trainer(clock)
        if self.wave.current_zone is not None and self.wave.current_zone >= len(self.wave.zones):
            self.wave.current_zone = None
        self._nav_changed()
        self.wave.update()

    def _threshold_moved(self, v):
        # Only the band on the waveform follows the slider; the pauses get searched again once it stops
        self.wave.threshold_db = float(v)
        self.wave.threshold_full = True
        self.wave.update()
        self.threshold_timer.start()

    def _threshold_shown(self):
        if self.threshold.isSliderDown():
            return  # sliderReleased starts the timer again
        self.wave.threshold_full = False
        self.wave.update()

    # --- jobs ---

    def _enable(self):
        busy = self.job is not None
        ready = bool(self.current and self.current.analysis and self.pcm is not None)
        self.stage_a.setEnabled(ready and not busy)
        self.play_b.setEnabled(ready and (not busy or self.play_start is not None))
        self.play_a.setEnabled(self.play_b.isEnabled())
        self._sync_transport_loop()
        self.save_b.setEnabled(ready and not busy)
        self._enable_click_panels()
        self.quick_actions.setEnabled(ready and not busy)
        self.save_a.setEnabled(ready and not busy)
        self.reset_song_a.setEnabled(ready and not busy and bool(self.current.key))
        self.select_end_a.setEnabled(ready)
        for button in (self.in_button, self.out_button):
            button.setEnabled(ready and not busy)
        self.import_gp_a.setEnabled(ready and not busy)
        self.import_gp_b.setEnabled(self.import_gp_a.isEnabled())
        self._enable_tempo_reset()
        self.add_marker_b.setEnabled(ready and not busy)
        self.trainer_b.setEnabled(ready and not busy)
        self.eq_b.setEnabled(ready and not busy)
        self.open_b.setEnabled(not busy)
        self.library_b.setEnabled(not busy)
        self.library_a.setEnabled(not busy)
        self.close_b.setEnabled(self.current is not None)
        self.close_a.setEnabled(self.current is not None)
        self.open_a.setEnabled(not busy)
        self.music_b.setEnabled(not busy)
        self.music_a.setEnabled(not busy)
        self.reveal_a.setEnabled(self.last_saved is not None)
        self.match_b.setEnabled(ready)
        self.match_a.setEnabled(ready)
        self.prog_panel.setVisible(busy and self.job_shown)
        self._nav_changed()
        self._show_tips()
        self.wave.update()

    def _show_job(self):
        self.job_shown = self.job is not None
        self._enable()

    def _interactive(self, job):
        job.interactive = True
        job.signals.question.connect(self._audio_question)

    def _audio_question(self, request):
        subject, message, ready, answer, cancelled = request
        try:
            if cancelled.is_set():
                return
            if subject == "models":
                answer.append(ensure_assets(self, "separator"))
            else:
                box = QMessageBox(QMessageBox.Question, "Count-In",
                                  _("Облако недоступно. Разделить на этом компьютере?"), parent=self)
                box.setDetailedText(message)
                local = box.addButton(_("Разделить локально"), QMessageBox.AcceptRole)
                box.setDefaultButton(box.addButton(QMessageBox.Cancel))
                run_dialog(box)
                answer.append(box.clickedButton() is local)
        finally:
            ready.set()

    def _run(self, fn, *args, on_done):
        self.reveal_b.hide()
        self.job_shown = False
        self.show_timer.start()
        track = args[0]
        snapshot = replace(track, zones=[replace(z) for z in track.zones] if track.zones is not None else None,
                           markers=list(track.markers))
        if self.conserve_resources:
            self._stop()
            self._cancel_preview()
        self.job = Job(fn, snapshot, *args[1:], work=self._local_work(), stage=_("Готовлю воспроизведение…"), priority=0)
        self._interactive(self.job)
        self.job.track_source = track
        self.job.signals.progress.connect(self._progress)
        self.job.signals.done.connect(on_done)
        self.job.signals.failed.connect(self._failed)
        self.job.signals.cancelled.connect(self._cancelled)
        self.progress.setRange(0, 0)
        self._stage = None
        self.prog_label.setText("")
        self.prog_why.setText(_(JOB_WHY.get(fn.__name__, "")))
        self.prog_eta.setText("")
        self._next_tip()
        self.tip_timer.start()
        self.job_pool.start(self.job)
        self._enable()

    def _progress(self, text: str, done: int, total: int):
        if text != self._stage:
            self._stage, self._stage_start, self._stage_done = text, time.monotonic(), done
        if self.current:
            text = text.replace(self.current.path.name + ": ", "")  # the title already names the file
        self.prog_label.setText(text[:1].upper() + text[1:])
        if not total:
            self.progress.setRange(0, 0)
            self.prog_eta.setText("")
            return
        self.progress.setRange(0, 1000)
        frac = done / total
        self.progress.setValue(int(frac * 1000))

        # Rate from the chunks finished since this stage began; the first one carries model loading.
        rate = (done - self._stage_done) / max(time.monotonic() - self._stage_start, 1e-6)
        left = (total - done) / rate if done > self._stage_done else None
        rest = (_("осталось ~{m}:{s:02d}", m=int(left // 60), s=int(left % 60)) if left is not None
                else _("считаю время…"))
        self.prog_eta.setText(f"{frac:.0%} · {rest}")

    def _finish(self):
        self.job = None
        if not self.sep_job:
            self.tip_timer.stop()
        self._enable()
        if self.zones_pending:
            self.zones_pending = False
            QTimer.singleShot(0, self._auto_zones)

    def _failed(self, msg: str):
        self._finish()
        self.resume_at = None
        self.audition_end = None
        self.status.setText(msg, error=True)
        QMessageBox.warning(self, "Count-In", msg)

    def _cancelled(self):
        self._finish()
        self.resume_at = None
        self.audition_end = None
        self.status.setText(_("Отменено"))

    def _reset_track(self):
        self._close_studio()
        self.player.eq = {}
        self.player.eq_banks = {}
        self.eq_b.setChecked(False)
        self.train_step, self.train_limit, self.train_laps, self.train_rest = 5, 100, TRAINER_LAPS, 0
        self.routine = []
        self.routine_saved = None
        self.routine_advancing = False
        """Forgets the current track: its audio, stems, waveform and pauses."""
        for editor in self.findChildren(GainEdit):
            editor.hide()
        self._practice_clear()
        self.song_card.setStyleSheet("")
        self.beat_note.hide()
        self.beat_note.menu().hide()
        self.grid_rows = []
        self.grid_comparison.clear()
        self.grid_comparison.hide()
        self.note_text.clear()
        self.beat_note.setToolTip("")
        self.warning.hide()
        self.warning.setToolTip("")
        self._cancel_preview()
        if self.mix_task:
            self.mix_task.cancelled.set()
            self.mix_task = None
        self.player.stop()
        self.preview_audio = {}
        self.stem_cache_checked = False
        self.mix_pending = None
        self.mix_audio = {}
        self.hidden_parts = set()
        self.channel_overrides.clear()
        self._sync_channels()
        self._cancel_lead()
        self.current, self.pcm, self.info, self.stem_cache, self.last_saved = None, None, None, None, None
        self.suppress_lead.setChecked(False)
        self.player.suppress_lead = False
        self.ready_preview = None
        self.player.src = np.zeros((0, 2), np.float32), {}
        self.resume_at, self.zones_pending = None, False
        self.song_timer.stop()
        self.undo_timer.stop()
        self.zone_timer.stop()
        self.threshold_timer.stop()
        self.undo_base, self.undo_stack, self.redo_stack = None, [], []
        self.mix_seq += 1
        self.mix_pool.clear()
        self.mix_wanted = (None, None, None)
        self._set_speed(100)
        self._set_semis(0)
        for pan in self.pans.values():
            pan.setValue(0)
        self.ab.setChecked(False)
        self._restore_levels(dict.fromkeys(self.parts, 0), ())
        self.pattern = None
        self.style_seg.set_value("buildup")
        self.bars_seg.set_value(2)
        self.meter_seg.set_value("4/4")
        self.meter_seg.show()
        self.imported_meter_l.hide()
        self.trim.setChecked(False)
        self.zone_timer.stop()
        self.wave.play_t, self.wave.current_zone, self.wave.hover_edge = None, None, None
        self.wave.selection_scroll.stop()
        self.wave.drag = self.wave.selection_pointer = self.wave.loop_preview = None
        self.wave.sel = self.wave.pending = None
        self._sync_edits(None)
        self._span_selected(False)
        self.loop, self.loop_on = None, False
        self.loop_count_a.setChecked(False)
        self.loop_rate = None
        self.trainer_steps = 0
        self.audition_end = None
        self.section_i, self.tempo_span = 0, None
        self.lane.drag = None
        self.lane.set_sections([], 0)
        self._apply_loop()
        self._cancel_separation()
        self.backing_key, self.wave_source = None, None
        self.wave.env, self.wave.t0, self.wave.beats, self.wave.downs, self.wave.clicks = None, None, [], [], []
        self._speed_stamp = None
        self.speed_bpm_l.clear()
        self.bpm_spin.setToolTip("")
        self.count_strip.show_beats(())
        self.wave.overview.start = 0.
        self.wave.bars, self.wave.zones, self.wave.ref_db, self.wave.markers = [], [], None, []
        self.wave._cache = (None, None)
        self.wave.update()
        for label in (self.subtitle, self.album_l, self.format_l, self.warning, self.status):
            label.setText("")
        self.subtitle.hide()
        self.album_l.hide()
        self.format_l.hide()
        for label in (self.subtitle, self.album_l, self.file_l, self.length_l):
            label.setToolTip("")
        for label in (self.key_l, self.file_l, self.length_l):
            label.setText("—")
        self.reveal_b.hide()

    def _close_track(self):
        """Back to the drop page; the app keeps running and the models stay loaded. A running job is cancelled
        and cut loose at once, so a new file can open right away instead of waiting for its next step."""
        if self.current is None:
            return
        self._flush_song()
        self._stop()
        for j in (self.job, self.analysis_job):
            if j:
                j.cancelled.set()
                for sig in (j.signals.progress, j.signals.done, j.signals.failed, j.signals.cancelled):
                    try:
                        sig.disconnect()
                    except (RuntimeError, TypeError):  # nothing connected
                        pass
        self.job = self.analysis_job = None
        if not self.sep_job:
            self.tip_timer.stop()
        # While open, the editor already owns this PCM. On Close, retain only
        # what fits comfortably in the current memory budget.
        if self.pcm is None or self.pcm.nbytes > rd._dsp_budget(False, False)[1] // 2:
            self.recent_source = {}
        self._reset_track()
        self.warning.hide()
        self.cover.icon = QIcon()
        self.cover.hide()
        self.title.setText("Count-In")
        self.title.setToolTip("")
        self.setWindowTitle(update.app_name(update.current_version()))
        self.setWindowFilePath("")
        self.stack.setCurrentIndex(0)
        self._show_recent()
        self.library_index.start()
        self._enable()

    def _cancel(self):
        if self.job:
            self.job.cancelled.set()
            self.status.setText(_("Отменяю…"))

    def _play(self):
        if self.play_start is not None or self.want_play:
            self._stop()
            return
        if self.take_panel is not None and self._take_mode == "reamp":
            if self.take_panel.can_play():
                self.take_panel.toggle_play()
            else:
                self.status.setText(_("Выберите дубль для реампинга."))
            return
        self._play_song()

    def _play_song(self):
        if self.take_panel is not None:
            self.take_panel.cancel_prepare()
            if self.take_panel.capturing():
                self.take_panel.finish()
                return
            if self.take_panel.busy():
                self.take_panel.finish()
        if self.job or not (self.current and self.current.analysis and self.pcm is not None):
            return
        metrics.play = time.monotonic()
        if self.loop_on and self.loop:
            return self._play_at(self.loop[0], preroll=True)
        if self.wave.play_t is not None:
            return self._play_at(self.wave.play_t, preroll=True)
        s = self._playback_settings()
        if self._reuse_preview(s):
            return
        self.want_play = True
        self._queue_preview()

    def _local_work(self):
        return self.audio_work if self.conserve_resources else None

    def _prioritize_play(self):
        if self.practice_task:
            self.practice_task.cancelled.set()
            self.practice_task = None
        if self.lead_job and not self.suppress_lead.isChecked():
            self.lead_job.cancelled.set()
            self.lead_job = None
        if self.playback_cache_job:
            if self.playback_cache_pending is None:
                self.playback_cache_pending = self.playback_cache_job.args
            self.playback_cache_job.cancelled.set()

    def _wait_for_audio(self):
        self._prioritize_play()
        if not self.resource_timer.isActive():
            self.wait_began = time.monotonic()
            self.resource_timer.start()

    def _clear_audio_wait(self):
        was_visible = self.resource_timer.isActive() and self.wait_began is not None
        self.resource_timer.stop()
        self.pending_buffer = self.wait_began = self.wait_progress = None
        if was_visible:
            self.hide_busy()

    def _release_audio(self):
        if self.audio_reserved:
            self.audio_reserved = False
            self.audio_work.lock.release()

    def _resource_progress(self, text, done, total):
        if not (self.want_play and self.resource_timer.isActive() and total):
            return
        stage = self.audio_work.stage
        if all(job is None or self.sender() is not job.signals for job in (self.sep_job, self.preview_task)):
            return
        now = time.monotonic()
        previous = self.wait_progress
        if previous and previous[:2] == (stage, text) and done >= previous[3]:
            _, _, started, first, *_ = previous
        else:
            started, first = now, done
        left = (total - done) * (now - started) / (done - first) if done > first else None
        self.wait_progress = stage, text, started, first, done / total, left, now

    def _resource_wait_tick(self):
        if self.pending_buffer is not None and not self.audio_work.lock.locked():
            self._start_buffer(*self.pending_buffer)
            if not self.resource_timer.isActive():
                return
        if not self.want_play:
            self._clear_audio_wait()
            return
        elapsed = int(time.monotonic() - self.wait_began)
        stage = self.audio_work.stage
        title, fraction, remaining = stage or (self.sep_stage if self.sep_job else None) or _("Готовлю воспроизведение…"), None, None
        if self.wait_progress and self.wait_progress[0] == stage:
            title = self.wait_progress[1]
            fraction, remaining, updated = self.wait_progress[-3:]
            if remaining is not None and fraction < 1:
                remaining = max(1, remaining - (time.monotonic() - updated))
        eta = (_("осталось ~{m}:{s:02d}", m=int(remaining // 60), s=int(remaining % 60))
               if remaining is not None else _("Прошло {m}:{s:02d}", m=elapsed // 60, s=elapsed % 60))
        self.show_busy(title, _("Воспроизведение начнётся после подготовки звука."), fraction, eta)

    def _cancel_prefetch(self):
        if self.prefetch is not None:
            self.prefetch.cancelled.set()
            self.prefetch = None

    def _prefetch_next(self):
        t = self.current
        if (self.conserve_resources or self.prefetch or self.preview_task or self.job or self.sep_job
                or self.play_start is None or not t or self.player.dry or self.ready_preview.starter):
            return
        if self.loop_on and self.loop and self.trainer_a.isChecked():
            if t.extra is not None or self.suppress_lead.isChecked():
                return
            settings = preview_settings(self._playback_settings())
            before = edit_clock(t, settings)
            if not any(rate < self.train_limit/100 - 1e-8 for _,_,rate in before.slices(*self.loop)):
                return
            seconds = (self.loop[1]-self.loop[0]+6)*2
            signals = 1+len(self._full_stems() or {})
            if seconds*self.sr*self.pcm.shape[1]*4*signals > STARTER_CACHE_LIMIT:
                return
            settings.training = (*self.loop, self.trainer_steps+1)
            snapshot = replace(t, zones=[replace(z) for z in t.zones] if t.zones is not None else None)
            memo = {}
            task = Job(preview_job, snapshot, settings, self.pcm, self.sr, self.stem_cache, False, None, memo,
                       work=AudioWork(), stage="trainer", priority=6)
        elif not self.loop_on and t.path in self.setlist and self.preloaded is None:
            i = self.setlist.index(t.path)+1
            if i >= len(self.setlist):
                return
            task = Job(preload_song, self.setlist[i])
        else:
            return
        self.prefetch = task
        task.signals.done.connect(self._prefetch_done)
        task.signals.failed.connect(self._prefetch_done)
        self.preview_pool.start(task, -1)

    def _prefetch_done(self, result):
        task = self.prefetch
        if not task or self.sender() is not task.signals:
            return
        self.prefetch = None
        if not result or isinstance(result, str):
            return
        if task.fn is preload_song:
            self.preloaded = result
        elif task.args[2] is self.pcm and task.args[4] is self.stem_cache:
            # Only share complete immutable audio. The usual cache key rechecks edits and rate.
            entries = task.args[7].get("loops")
            if entries and not self.preview_task:
                self.preview_audio["loops"] = entries
                metrics.record("trainer-ready")

    def _cancel_preview(self):
        self._cancel_prefetch()
        self.full_preview_timer.stop()
        self.playback_cache_timer.stop()
        self.playback_cache_pending = None
        if self.playback_cache_job is not None:
            self.playback_cache_job.cancelled.set()
            self.playback_cache_job = None
        self.playback_cache_pool.clear()
        if self.preview_task is not None:
            self.preview_task.cancelled.set()
            self.preview_task = None
        self.preview_pool.clear()

    def _prepare_full_preview(self):
        state = self.ready_preview
        if state is not None and state.starter and self.preview_task is None:
            if self.play_start is not None and self.conserve_resources and not state.prefix:
                base, stems = self.player.src
                # The click is generated live. Count the residual in its place.
                remaining = (len(base) - self.player.pos) / self.sr
                if full_render_seconds(len(self.pcm) / self.sr, len(stems)) > remaining - 3.:
                    return  # _tick will request the next window instead.
            self._queue_preview(full=True, continuation=True)

    def _write_playback_cache(self):
        if self.conserve_resources and (self.play_start is not None or self.want_play):
            return
        pending, self.playback_cache_pending = self.playback_cache_pending, None
        if pending is None:
            return
        job = self.playback_cache_job = Job(cache_playback_job, *pending,
                                            work=self._local_work(), stage=_("Сохранение звука в кэш"))
        job.signals.done.connect(self._playback_cache_finished)
        job.signals.failed.connect(self._playback_cache_finished)
        job.signals.cancelled.connect(self._playback_cache_finished)
        self.playback_cache_pool.start(job)

    def _playback_cache_finished(self, *_args):
        if self.playback_cache_job is not None and self.sender() is self.playback_cache_job.signals:
            self.playback_cache_job = None

    def _preview_published(self, state, *, rolling=False):
        if state.cache_write is not None:
            self.playback_cache_pending, state.cache_write = state.cache_write, None
            if not self.conserve_resources or self.play_start is None:
                self.playback_cache_timer.start()
        if state.starter and (state.input_span[1] < len(self.pcm) - 1 or self.suppress_lead.isChecked()):
            # Once a whole-song pass has missed its deadline, keep rendering
            # overlapping windows instead of restarting that pass each time.
            if not rolling:
                self.full_preview_timer.start()
        else:
            self._prepare_lead()

    def _preview_matches(self, task, settings):
        track, saved_settings, _, _, cached, *_ = task.args
        t = self.current
        return (t is not None and task.track_source is t and cached is self.stem_cache and saved_settings == settings
                and not (task.args[11] and self._needs_parts(self.settings()))
                and track.sections is t.sections and track.t0 == t.t0 and track.edits == t.edits
                and track.fade_key == t.fade_key and track.extra is t.extra and track.zones == t.zones)

    def _queue_preview(self, separate=False, *, full=False, cursor=None, continuation=False):
        t = self.current
        if self.job or self.restoring or not (t and t.analysis and self.pcm is not None):
            return
        playing = self.play_start is not None
        if self._take_mode == "record" and self.take_panel is not None and not (playing or self.want_play):
            # Only one idle render. An original-only preview would evict the stems Record needs.
            self.take_panel.warm_record()
            return
        settings = self._playback_settings()
        needs_parts = self._needs_parts(settings)
        if self.conserve_resources and not continuation:
            if playing:
                if not self.want_play and cursor is None:
                    return
                # Separation still needs exclusive access. A speed change with
                # available audio can swap buffers on the running stream.
                if needs_parts and self._full_stems() is None:
                    resume, preroll, end = self.resume_at, self.preroll, self.audition_end
                    self._stop()
                    self.resume_at, self.preroll, self.audition_end = resume, preroll, end
                    self.want_play = True
                    playing = False
            if self.want_play and not playing:
                self.pending_buffer = None
                self._wait_for_audio()
        if self.want_play and needs_parts and not self.sep_job and self._full_stems() is None:
            self._start_separation(requested=True)
        if self.sep_job and (needs_parts or (not playing and not self.stem_cache_checked)):
            if self.want_play and self.play_start is None:
                self.status.setText(_("Готовлю воспроизведение…"))
            return
        separate = bool(self.want_play and not self.sep_job and (separate or self._separate_now(settings))
                        and self._full_stems() is None)
        original_only = bool(self.conserve_resources and not separate and self._full_stems() is not None
                             and not needs_parts
                             and (settings.speed != 1.0 or settings.semis or audible_edits(t, settings)))
        settings = preview_settings(settings)
        at = self.resume_at if separate else None  # a full buffer can serve any seek
        starter_at = None
        starter_from_count = False
        prefix_at = None
        edits = audible_edits(t, settings)
        if continuation:
            original_only = self.ready_preview.original_only
        if (not full and not separate and not settings.loop_span
                and (settings.speed != 1.0 or settings.semis or edits)):
            starter_at = cursor
            if starter_at is None:
                starter_at = self.resume_at if self.want_play else self.wave.play_t
            if starter_at is None or starter_at <= 0:
                starter_at = 0.
                starter_from_count = True
            if cursor is None and not edits and t.extra is None and not self.suppress_lead.isChecked():
                prefix_at = starter_at
        if self.want_play and self.play_start is None:
            self.status.setText(_("Готовлю воспроизведение…"))
        if (self.preview_task is not None and self._preview_matches(self.preview_task, settings)
                and self.preview_task.args[5:7] == (separate, at)
                and self.preview_task.args[8:10] == (starter_at, starter_from_count)
                and self.preview_task.args[12] in (None, prefix_at)):
            return
        if metrics.enabled:
            old = self.ready_preview
            reason = "open" if old is None else "speed" if old.sound[0] != settings.speed else (
                "pitch" if old.sound[1] != settings.semis else "parts" if old.stem_cache is not self.stem_cache
                else "loop" if settings.loop_span else "edit/seek")
            metrics.record("preview-" + reason)
        self._cancel_preview()
        old = self.ready_preview
        if (self.conserve_resources and self.play_start is None and old is not None
                and old.sound[:2] != (settings.speed, settings.semis)):
            # Retire the old render before allocating another full set of stretched stems.
            self.ready_preview = self.lead_preview = self.player.lead = None
            self.player.src = np.zeros((0, 2), np.float32), {}
            self.preview_audio = {"starters": list(self.preview_audio.get("starters", ()))}
            self.pending_buffer = None
        if self.lead_job is not None:
            self.lead_job.cancelled.set()
            self.lead_job = None
            self.lead_pool.clear()
        snapshot = replace(t, zones=[replace(z) for z in t.zones] if t.zones is not None else None)
        # The transport owns audio_work during playback. Use the single preview
        # worker with its own limited DSP budget so it never waits on that lock.
        work = AudioWork() if continuation or (playing and self.conserve_resources) else self._local_work()
        task = self.preview_task = Job(preview_job, snapshot, settings, self.pcm, self.sr,
                                       self.stem_cache, separate, at, self.preview_audio, starter_at,
                                       starter_from_count, (self.lead_estimate or True) if self.suppress_lead.isChecked() else None,
                                       original_only, prefix_at, work=work,
                                       stage=_("Сборка отрывка"))
        self._interactive(task)
        task.priority = 0 if self.want_play else 1
        task.track_source = t
        task.signals.progress.connect(self._resource_progress)
        task.signals.done.connect(self._preview_ready)
        task.signals.failed.connect(self._preview_failed)
        self.preview_pool.start(task)

    def _preview_failed(self, msg: str):
        task = self.preview_task
        if task is None or self.sender() is not task.signals:
            return
        self.preview_task = None
        if not self._preview_matches(task, preview_settings(self._playback_settings())):
            self._queue_preview()
            return
        if self.want_play:
            self.want_play, self.resume_at, self.preroll = False, None, False
            self._clear_audio_wait()
            if self.ready_preview is not None and task.args[1].training:
                self.trainer_steps = self.ready_preview.training[2] if self.ready_preview.training else 0
                self._refresh()
            self.status.setText(msg, error=True)
        self._prepare_lead()

    def _preview_ready(self, result):
        task = self.preview_task
        if task is None or self.sender() is not task.signals or result[0] is not task.track_source:
            return
        self.preview_task = None
        _track, base, stems, sr, _source_start, new_cache, clipped, state = result
        if (not self._preview_matches(task, preview_settings(self._playback_settings()))
                or state.sound[4] != task.args[0].fade_key):
            self._queue_preview(full=not self.want_play and task.args[8] is None)
            return
        if new_cache:
            self.stem_cache = new_cache
        old = self.ready_preview
        if state.estimate is not None:
            self.lead_estimate = state.estimate
        lead = (state.lead, stems["guitar"][1], stems["guitar"][0]) if state.lead is not None else None
        if self.play_start is not None and old is not None:
            extending = (old.starter and (not state.starter or state.input_span[1] > old.input_span[1])
                         and (old.sound[:2], old.sound[3:]) == (state.sound[:2], state.sound[3:]))
            if not self.want_play and not extending:
                return

            def map_sample(sample):
                return round(state.seconds_at(old.source_at(sample / sr)) * sr)

            if self.player.replace_buffer(base, stems, map_sample, source_clock=state, lead=lead,
                                          reset_laps=old.training != state.training,
                                          continuous=old.prefix and extending and not state.starter and old.sound == state.sound):
                self.want_play, self.resume_at, self.preroll = False, None, False
                self.ready_preview, self.play_start = state, state.source_at(0.0)
                self.lead_preview = state if lead is not None else None
                self._apply_loop()
                self._preview_published(state, rolling=extending and state.starter)
                self._prefetch_next()
                return
            if state.starter:
                self._queue_preview(full=True)
            else:
                self.want_play, self.resume_at, self.preroll = False, None, False
            return
        resume, self.resume_at = self.resume_at, None
        preroll, self.preroll = self.preroll, False
        self.player.lead = lead
        self.lead_preview = state if lead is not None else None
        self.ready_preview = state
        if self.want_play:
            self.status.setText(clip_note(clipped) or (_("Уровни дорожек можно менять на ходу") if len(stems) > 1 else
                                _("Пока дорожки разделяются, играет оригинал") if self.sep_job else ""))
            self._start_buffer(base, stems, sr, resume, preroll)
        else:
            self.player.src, self.player.sr = (base, stems), sr
        if self.ready_preview is state:
            self._preview_published(state)

    def _start_buffer(self, base, stems, sr, resume, preroll):
        if self.take_panel is not None and (self.take_panel.busy() or self.take_panel.preparing()):
            self.want_play = False
            self._clear_audio_wait()
            return
        state = self.ready_preview
        # A queued buffer can outlive an edit while waiting for the device.
        if self.current is None or state is None:
            self._clear_audio_wait()
            self.want_play = False
            return
        if state.sound[4] != self.current.fade_key:
            self.pending_buffer = None
            self.resume_at, self.preroll, self.want_play = resume, preroll, True
            self._queue_preview()
            return
        self._sync_gains()
        sample = 0 if resume is None else state.sample_at(resume, sr, len(base))
        if sample is None:
            if state.starter:
                self.resume_at, self.preroll, self.want_play = resume, preroll, True
                self._queue_preview(full=True)
            else:
                self.want_play = False
                self._clear_audio_wait()
                self.status.setText(_("Вне фрагмента"))
            return
        if self.conserve_resources:
            self._prioritize_play()
            if not self.audio_work.lock.acquire(blocking=False):
                self.pending_buffer = (base, stems, sr, resume, preroll)
                self.want_play = True
                self._wait_for_audio()
                return
            self.audio_reserved = True
        self.want_play = False
        self._clear_audio_wait()
        try:
            self.player.single_lap = bool(self.routine)
            self.player.play(base, stems, sr, start=sample, source_clock=state)
        except Exception as e:  # no output device, unsupported channel count
            log.exception("audio output failed")
            self.status.setText(_("Не удалось воспроизвести: {e}", e=e), error=True)
            self.ready_preview = None
            self._release_audio()
            self._end_routine()
            return
        if self.player.output_notice:
            self._show_output_notice(self.player.output_notice)
        self.play_start = state.source_at(0.0)
        self.started_at = time.monotonic()
        self.started_rate = round((self.loop_rate or self.speed/100)*100)
        metrics.record("play", metrics.play)
        metrics.play = metrics.last = None
        if resume is not None and preroll:
            self._jump(resume, preroll)
        self._apply_loop(start_intro=bool(preroll and resume is not None and self.loop
                                         and abs(resume - self.loop[0]) < .001))
        self._dry_at_check = self._late_frames = 0
        self._frame_at = time.monotonic()
        self.play_timer.start(80 if self.isMinimized() and self.audition_end is None else 16)
        self.midi_out.start()
        self._prefetch_next()
        self._enable()
        self._prepare_lead()

    def _tint_channels(self):
        dark = is_dark(QApplication.instance())
        colors = ({"guitar": "#48c9c1", "vocals": "#ba9aee", "bass": "#67abfb", "drums": "#f29968"}
                  if dark else {"guitar": "#28b895", "vocals": "#a582ee", "bass": "#529bdf", "drums": "#ea9260"})
        colors["piano"] = "#dc77a2"
        colors["click"] = "#efbe61" if dark else "#bc8318"
        for name, (icon, symbol, badge) in self.channel_icons.items():
            color = QColor(colors[name])
            for label, size, radius in ((symbol, 17, 6), (badge, 18, 8)):
                if label is None:
                    continue
                label.setPixmap(part_icon(icon, color, size))
                label.setStyleSheet(f"background:rgba({color.red()},{color.green()},{color.blue()},.15);border-radius:{radius}px")
            self.minis[name].colour = color
            self.minis[name].image = None
            self.parts[name].setStyleSheet(f"QSlider::sub-page:horizontal {{background:{color.name()};border-radius:2px}}")
        for meter in (*self.meters.values(), self.output_meter):
            meter.green = MINT if dark else Meter.GREEN
            meter.update()

    def _sync_channels(self):
        for name, row in self.mix_rows.items():
            if name == "click":
                continue
            # Never hide a live edit automatically, even for a nearly silent part.
            active = (self.parts[name].value() != 0 or self.solo_b[name].isChecked()
                      or self.mute_b[name].isChecked() or self.pans[name].value() != 0 or name in self.player.eq)
            visible = self.channel_overrides.get(name, name not in self.hidden_parts or active)
            row.setVisible(visible)
            self.mix_visibility[name].setChecked(visible)
            self.channel_status[name].setVisible(name in self.hidden_parts)
        total = len(self.mix_visibility)
        count = sum(a.isChecked() for a in self.mix_visibility.values())
        self.stem_count.setText(f"{count} / {total}")
        self.tracks.setText(f"{_('Дорожки')}   {count}/{total}  ▾")

    def _auto_channels(self):
        self.channel_overrides.clear()
        self._sync_channels()
        self._song_changed()

    def _set_channel_visible(self, name, visible):
        self.channel_overrides[name] = visible
        self._sync_channels()
        self._song_changed()

    def _practice_toggle(self, key, on):
        QSettings().setValue("view/" + key, on)
        if not on and self.practice_task and self.practice_task.args[0] == key:
            self.practice_task.cancelled.set()
            self.practice_task = None
        self._practice_display()
        if key == "stems" and on and self._full_stems() is None:
            self._request_parts()
        self._practice_next()

    def _practice_next(self):
        if self.practice_task or self.pcm is None or self.current is None:
            return
        if self.conserve_resources and (self.play_start is not None or self.want_play):
            return
        if self.conserve_resources and (self.playback_cache_pending or self.playback_cache_job or self.preview_task):
            self.practice_timer.start()
            return
        stems = self._full_stems()
        for kind in ("stems", "chords", "colour"):
            if not self.views[kind].isChecked() or kind in self.practice_data:
                continue
            source = self.pcm
            if kind == "stems":
                if not stems:
                    continue
                source = stems
            key = self.current.key
            task = self.practice_task = Job(practice.analyze, kind, source, self.sr, key,
                                            work=self._local_work(), stage=_("Анализ для репетиции"), priority=5)
            task.signals.done.connect(self._practice_ready)
            task.signals.failed.connect(self._practice_failed)
            self.analysis_pool.start(task)
            return

    def _practice_failed(self, error):
        if self.practice_task and self.sender() is self.practice_task.signals:
            kind = self.practice_task.args[0]
            self.practice_task = None
            self.practice_data[kind] = None
            self.status.setText(_("Анализ для репетиции") + " · " + error, error=True)
            self._practice_next()

    def _practice_ready(self, result):
        if not self.practice_task or self.sender() is not self.practice_task.signals:
            return
        self.practice_task = None
        kind, data = result
        self.practice_data[kind] = data
        self._practice_display()
        self._practice_next()

    def _practice_clear(self):
        self.practice_timer.stop()
        if self.practice_task:
            self.practice_task.cancelled.set()
            self.practice_task = None
        if self.stage_view:
            self.stage_view.close()
        self.practice_data.clear()
        self.wave.chords.reset()
        self.wave.spectrum = None
        self.wave._cache = (None, None)
        for mini in self.minis.values():
            mini.set_data(None)
            mini.hide()
        self.ab.setChecked(False)
        for pan in self.pans.values():
            with QSignalBlocker(pan):
                pan.setValue(0)
        self.player.pans = {}
        self.player.click_pan = 0

    def _practice_display(self):
        w = self.wave
        w.chords.setVisible(self.views["chords"].isChecked())
        w.chords.rows = self.practice_data.get("chords") or []
        w.chords.update()
        spectrum = self.practice_data.get("colour") if self.views["colour"].isChecked() else None
        if w.spectrum is not spectrum:
            w.spectrum = spectrum
            w._cache = (None, None)
            w.update()
        for name, mini in self.minis.items():
            data = (self.practice_data.get("stems") or {}).get(name)
            if mini.data is not data:
                mini.set_data(data)
            mini.setVisible(data is not None and self.views["stems"].isChecked())
        self._nav_changed()

    def _practice_clock(self, t, bar):
        w = self.wave
        beat = (4, -1)
        if bar is not None:
            beat = practice_view.pulse_at(w.bars[bar], t)
        elif self.current and self.current.sections:
            section = self.current.sections[0]
            pulses, sub = rd.meter_shape(section.meter)
            count = pulses * sub
            # Preview padding rounds the start down to the preceding audio sample.
            # Match the count-in grid, which is anchored at the song's first downbeat.
            delta = t - self.current.t0
            if delta < 0:
                sample = 1 / self.sr if self.sr else 0.
                index = min(-1, math.floor((delta + sample) * sub / section.period))
                beat = count, index % count
            else:
                beat = count, -1
        before = bar is None and self.count_enabled.isChecked() and t < (w.bars[0].start if w.bars else 0.)
        label = _("отсчёт") if before else "—"
        if self.session_status:
            label = self.session_status[0]
            if label == "● REC":
                label = '<b style="color:#ff435d">● REC</b>'
        elif bar is not None:
            label = _("такт {n}", n=bar + 1)
        if self.lcd_bar.text() != label:
            self.lcd_bar.setText(label)
        self.lcd_pulse.follow((beat[0], beat[1] if bar is not None or before else -1, before))
        self.pulse.follow(beat if self.click_all.isChecked() else (beat[0], -1))
        chord = w.chords.follow(t, self.semis) if self.views["chords"].isChecked() else ""
        if self.stage_view and self.stage_view.isVisible() and self.current:
            self.stage_view.follow(self, t, beat, chord)
        if self.views["stems"].isChecked() and w.duration:
            for mini in self.minis.values():
                if mini.isVisible():
                    mini.follow(t / w.duration)

    def _seek_mini(self, fraction):
        if self.current and self.current.analysis:
            self._go_to(fraction * self.wave.duration)

    def _rehearse(self):
        if self.stage_view is None:
            self.stage_view = practice_view.Rehearsal(self)
        self.stage_view.showFullScreen()
        self.stage_view.activateWindow()
        self._nav_changed()

    def _compare(self, original):
        self.ab.setText(_("A · Оригинал") if original else _("B · Микс"))
        self.player.original = original
        self._dim_channels()

    def _preset(self, target):
        self.player.eq = {}
        self.player.eq_banks = {}
        self.eq_b.setChecked(False)
        self.ab.setChecked(False)
        self._clear_mixer()
        self.suppress_lead.setChecked(False)
        for name, slider in self.parts.items():
            if name == "click":
                continue
            self.pans[name].setValue(0)
            slider.setValue(MUTE if target == name else 0)
        self._sync_channels()
        self._song_changed()

    def _active_pans(self):
        stereo = self.pcm is not None and self.pcm.shape[1] == 2
        return {k: v.value() for k, v in self.pans.items() if k != "click" and stereo and v.value()}

    def _pan_changed(self, *_args):
        self.player.pans = self._active_pans()
        self.player.click_pan = self.pans["click"].value()
        if not self.restoring and self.pcm is not None:
            self._song_changed()
            if self.sender() is not self.pans["click"]:
                self.zone_timer.start()

    def _clear_mixer(self):
        if self.take_panel is not None:
            self.take_panel.clear_mix()
        self._set_switches(set())

    def _dim_channels(self):
        from PySide6.QtWidgets import QGraphicsOpacityEffect
        solo = self.player.solo if not self.player.original else set()
        own_solo = self.take_panel is not None and self.take_panel.solo_active()

        def dim_row(row, dim):
            if dim and row.graphicsEffect() is None:
                effect = QGraphicsOpacityEffect(row)
                effect.setOpacity(.55)
                row.setGraphicsEffect(effect)
            elif not dim and row.graphicsEffect() is not None:
                row.setGraphicsEffect(None)

        for name, row in self.mix_rows.items():
            dim_row(row, bool(solo or own_solo) and name not in solo)
        if self.take_panel is not None:
            dim_row(self.take_panel.mix_strip, bool(solo) and not own_solo)
            self.take_panel.sync_spread()

    def _show_peaks(self, now):
        player = self.player
        self.output_meter.show_level(player.master_peak, now)
        if not self.mixer.isVisible():
            return
        stems = player.src[1]
        solo = set() if player.original else player.solo & stems.keys()
        pos = player.pos
        if self.ready_preview is not None and self.ready_preview.original_only:
            source_pos = round(self.ready_preview.source_at(pos / self.sr) * self.sr)
            stems = {**stems, **{name: (audio, pos - source_pos) for name, audio in (self._full_stems() or {}).items()}}
        for name in self.parts:
            meter = self.meters[name]
            if not meter.isVisible():
                continue
            if name == "click":
                if player._click_gain(solo, 2) is None:
                    meter.clear()
                else:
                    meter.show_level(player.click_peak, now)
                continue
            gain = 1. if player.original else player.gains.get(name, 1.)
            if not gain or name not in stems or (solo and name not in solo) or player.loop_intro_pos is not None:
                meter.clear()
                continue
            data, offset = stems[name]
            stop = pos - offset
            peaks = (0., 0.)
            if 0 < stop <= len(data):
                start = max(0, stop - 2048)
                eq = None if player.original else (player.eq_preview or (player.eq, None))[0].get(name)
                if eq:
                    from .core.tone import filtered
                    part = filtered(data, self.sr, eq, start, stop)
                else:
                    part = data[start:stop]
                if (not player.original and name == "guitar" and player.suppress_lead and (lead := player.lead) is not None
                        and lead[2] is data and lead[1] == offset and stop <= len(lead[0])):
                    part = part - (filtered(lead[0], self.sr, eq, start, stop) if eq else lead[0][start:stop])
                left, right = stereo_peak(part)
                pan = None if player.original else player.pans.get(name)
                if pan:
                    left_gain, right_gain = balanced(gain, pan, 2)
                    peaks = left * left_gain, right * right_gain
                else:
                    peaks = left * gain, right * gain
            meter.show_level(peaks, now)

    def _tick(self):
        from . import reliability
        pos = self.wave.cursor_t if self.wave.cursor_t is not None else self.wave.play_t or 0.
        reliability.sample(pos)
        if self.player.disconnected:
            self._stop()
            self.wave.play_t = pos
            key = audio_devices.Route.load().output
            if key:
                t = self.current
                token = self._retry_token
                QTimer.singleShot(1500, self, lambda: reliability.retry(self, t, pos, key, token))
            self.status.setText(_("Аудиопоток остановлен. Проверьте интерфейс."), error=True)
            return
        if self.isMinimized():
            metrics.last = None
        else:
            metrics.tick(time.monotonic())
        state = self.ready_preview
        if (state.starter and not self.want_play and not self.job
                and state.input_span[1] < len(self.pcm) - 1 and not self.loop_on
                and len(self.player.src[0]) - self.player.pos < 3 * self.sr
                and (self.preview_task is None
                     or (self.preview_task.args[8] is None
                         and self._preview_matches(self.preview_task, preview_settings(self._playback_settings()))))):
            # Some CPUs cannot render the whole track within the starter's playing time.
            # Give the next overlapping excerpt precedence over the speculative full render.
            self._queue_preview(cursor=self._playable((state.input_span[1] - self.sr) / self.sr))
        if self.routine and self.loop_on and self.player.laps and not self.want_play:
            self.routine.pop(0)
            if self.routine:
                self._routine_step()
            else:
                self._stop()
                self.status.setText(_("Репетиция завершена"))
            return
        if self.player.finished:
            if (self.ready_preview.starter and self.preview_task is not None
                    and self.ready_preview.input_span[1] < len(self.pcm) - 1):
                return
            self._stop()
            return
        if (self.audition_end is None and self.trainer_a.isChecked() and self.loop_on and self.loop
                and self.player.laps >= self.train_laps and not self.job and not self.want_play
                and not self.preview_task
                and (state.training[2] if state.training else 0) == self.trainer_steps):
            self._advance_trainer()
        w = self.wave
        w.cursor_t = self.player.source_position(state)
        if self.audition_end is not None and w.cursor_t >= self.audition_end:
            self._stop()
            return

        if self.isMinimized():
            return
        # The view pages along with the playhead, as in a DAW, unless the user is moving it by hand
        span = w.v1 - w.v0
        if w.drag is None and w.overview.grab_dt is None and not w.v0 <= w.cursor_t <= w.v1 - 0.03 * span:
            w.show_range(w.cursor_t - 0.05 * span, w.cursor_t + 0.95 * span)
        else:
            w.playhead_layer.sync()
        now = time.monotonic()
        if self.conserve_resources and not self.isMinimized() and self.audition_end is None:
            if now - getattr(self, "_budget_check", 0) >= 2:
                self._budget_check = now
                dry = self.player.dry
                slow = dry > getattr(self, "_dry_at_check", 0) or getattr(self, "_late_frames", 0) >= 3
                self._dry_at_check, self._late_frames = dry, 0
                if slow:
                    self._ease_until = now + 12
                interval = 33 if now < getattr(self, "_ease_until", 0) else 16
                if interval != self.play_timer.interval():
                    self.play_timer.setInterval(interval)
            if now - getattr(self, "_frame_at", now) > .055:
                self._late_frames = getattr(self, "_late_frames", 0) + 1
            self._frame_at = now
        if now - getattr(self, "_last_meter", 0) >= (.10 if self.conserve_resources else .05):
            self._last_meter = now
            self._show_peaks(now)
        if now - self.last_transport_paint >= .030:
            self.last_transport_paint = now
            self._nav_changed()

    def _stop(self):
        self._retry_token = object()
        if self.take_panel is not None:
            self.take_panel.cancel_prepare()
            if self.take_panel.busy():
                self.take_panel.finish()
        self._cancel_prefetch()
        if self.play_start is not None:
            if self.started_at is not None:
                studio.history(self)
            if metrics.enabled:
                metrics.underruns += self.player.dry
                metrics.record(f"underruns={self.player.dry}")
            self.output_meter.clear()
            for meter in self.meters.values():
                meter.clear()
        if self.want_play and self.status.text() == _("Готовлю воспроизведение…"):
            self.status.clear()
        self.want_play, self.resume_at, self.preroll = False, None, False
        self._clear_audio_wait()
        self.audition_end = None
        if self.click_job is not None:
            self.click_job.cancelled.set()
            self.click_job = None
            self.click_pool.clear()
        if self.play_start is None:
            if not self.routine_advancing:
                self._end_routine()
            return
        self._clear_output_notice()
        self.midi_out.stop()
        self.player.stop()
        self._release_audio()
        self.play_start = None
        if not self.routine_advancing:
            self._end_routine()
        self.play_timer.stop()
        self.practice_timer.start()
        self.wave.cursor_t = None
        self.wave.update()
        self._enable()
        if self.conserve_resources:
            if self.playback_cache_pending is not None:
                self.playback_cache_timer.start(100)
            self._prepare_lead()
            if self.zones_pending:
                track = self.current
                QTimer.singleShot(0, self, lambda: self._resume_zones(track))

    def _resume_zones(self, track):
        if track is self.current and self.zones_pending:
            self.zones_pending = False
            self._auto_zones()

    def _save(self):
        if not self.save_b.isEnabled():
            return
        self._stop()
        s, info, song = self.settings(), self.info or io.probe(self.current.path), self.current.path
        d = ExportDialog(self, lambda fmt, multi, split: (multitrack_dir if multi else target_path)(
            song, replace(s, fmt=fmt, split=split, out_root=None, group=None), info), has_eq=bool(s.eq), source=info)
        if run_dialog(d) != QDialog.Accepted:
            return
        self.export = d.choice(), d.apply_eq.isChecked(), d.destination, d.open_after.isChecked()
        self._write()

    def _write(self):
        """Writes what the export dialog chose; waits for the background separation when it needs the stems."""
        what, apply_eq, out, open_after = self.export
        s = self.settings()
        if what is None and (s.fmt or getattr(self.info, "format", None)) == "mp3":
            s.output_rate = export_value("export/mp3_rate", io.MP3_RATES, 0)
        if not apply_eq:
            s.eq = {}
        if self._wait_for_stems(self._write, s.needs_stems or s.fill or bool(what and what["parts"])):
            return
        source = self.current.path.resolve()
        if out.resolve() == source or (what is not None and (out.is_symlink() or out.resolve() in source.parents)):
            QMessageBox.warning(self, "Count-In", _("Выберите имя, отличное от исходного файла."))
            return
        if out.exists() and (out.is_dir() != (what is not None)):
            QMessageBox.warning(self, "Count-In", _("Это имя уже занято. Выберите другое."))
            return
        ask = _("Файл {name} уже есть. Заменить?") if what is None else _("Папка {name} уже есть. Заменить файлы в ней?")
        if out.exists():
            box = QMessageBox(QMessageBox.Question, "Count-In", ask.format(name=out.name), parent=self)
            replace_b = box.addButton(_("Заменить"), QMessageBox.AcceptRole)
            box.setDefaultButton(box.addButton(QMessageBox.Cancel))
            run_dialog(box)
            if box.clickedButton() is not replace_b:
                return
        self.export_reveal = open_after
        if what is None:
            self._run(save_job, self.current, s, self.stem_cache, None, out, self.pcm, self.lead_estimate,
                      self.preview_audio.get("audio"), on_done=self._saved)
        else:
            self._run(export_job, self.current, s, self.stem_cache, what, self.pcm, self.lead_estimate, out, on_done=self._saved)

    def _saved(self, result):
        track, out, full, clipped = result
        self._finish()
        if track is not self.current:
            return
        if full is not None and (self.stem_cache is None or not self._full_stems()):
            self.stem_cache = full
            self._update_backing()
        self._refresh()
        self.last_saved = out
        self.status.setText(" · ".join(x for x in (_("Сохранено: {name}", name=out.name), clip_note(clipped)) if x))
        self.reveal_b.show()
        self._enable()
        if self.export_reveal:
            reveal(out)

    # --- volume and defaults ---

    def _output_volume(self, v: int):
        QSettings().setValue(OUTPUT_VOLUME_KEY, v)
        self.player.volume = v / 100
        self.out_pct.setText(f"{v}%")

    def _speaker_icon(self):
        muted = self.speaker.isChecked()
        self.speaker.setIcon(QIcon(part_icon("muted" if muted else "speaker", self.palette().text().color(), 20)))
        self.speaker.setToolTip(_("Вернуть громкость прослушивания {level}%", level=self.speaker.level)
                                if muted else _("Выключить звук при прослушивании. Громкость сохранённого файла не изменится."))

    def song_options(self):
        return {"speed": self.speed, "count_enabled": self.count_enabled.isChecked(),
                "click_all": self.click_all.isChecked(), "fill": self.fill.isChecked(),
                "part/click": self.parts["click"].value(), "pan/click": self.pans["click"].value()}

    def apply_song_option(self, key, value):
        setters = {"speed": self._set_speed, "count_enabled": self.count_enabled.setChecked,
                   "click_all": self.click_all.setChecked, "fill": self.fill.setChecked,
                   "part/click": self.parts["click"].setValue, "pan/click": self.pans["click"].setValue}
        setters[key](value)

    def _save_defaults(self):
        """The current count-in, part levels and pause settings become the start for every track."""
        st = QSettings()
        st.setValue(DEFAULTS + "style", self.style_seg.value() if self.style_seg.value() != "midi" else "buildup")
        st.setValue(DEFAULTS + "bars", self.bars_seg.value())
        st.setValue(DEFAULTS + "speed", self.speed)
        st.setValue(DEFAULTS + "count_enabled", self.count_enabled.isChecked())
        st.setValue(DEFAULTS + "meter", self.settings().meter)
        st.setValue(DEFAULTS + "volume", self.volume.value())
        st.setValue(DEFAULTS + COUNT_VOLUME_KEY, self.volume.value())
        st.setValue(DEFAULTS + "count_voice", self.count_voice.currentData())
        st.setValue(DEFAULTS + "click_voice", self.click_voice.value())
        st.setValue(DEFAULTS + "click_db", self.click_db.value())
        st.setValue(DEFAULTS + "fill_voice", self.fill_voice.currentData())
        st.setValue(DEFAULTS + "fill_db", self.fill_db.value())
        st.setValue(DEFAULTS + "fill_bars", self.fill_bars.value() if self.fill_bars.value() is not None else -1)
        for name, level in self._stored_levels().items():
            st.setValue(DEFAULTS + "part/" + name, level)
            st.setValue(DEFAULTS + "mute/" + name, self.mute_b[name].isChecked())
            st.setValue(DEFAULTS + "pan/" + name, self.pans[name].value())
        st.setValue(DEFAULTS + "trim", self.trim.isChecked())
        st.setValue(FILL_KEY, self.fill.isChecked())
        st.setValue(FILL_BUILD_KEY, self.fill_build.value())
        st.setValue(DEFAULTS + "click_all", self.click_all.isChecked())
        st.setValue(THRESHOLD_KEY, self.threshold.value())
        self.status.setText(_("Настройки сохранены как настройки по умолчанию"))

    def _icon_button(self, kind: str, tip: str, slot) -> QPushButton:
        b = GlyphButton(objectName="iconButton", clicked=slot, toolTip=tip, accessibleName=tip)
        b.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        b.setIcon(QIcon(part_icon(kind, QColor(127, 127, 127), 18)))
        b.setIconSize(QSize(18, 18))
        b.setFixedSize(28, 28)
        b.setFocusPolicy(Qt.TabFocus)
        b.setCursor(Qt.PointingHandCursor)
        return b

    def _reset_song(self):
        t = self.current
        if not (t and t.key and t.analysis and not self.job):
            return False
        if self.take_panel and (self.take_panel.busy() or self.take_panel.preparing()):
            self.status.setText(_("Сначала остановите запись или реампинг."))
            return False
        message = _("Сбросить настройки «{name}»? Будут удалены правки темпа, паузы, обрезки, метки, петли и настройки микшера. Исходный файл и дубли сохранятся.", name=t.path.name)
        if QMessageBox.question(self, _("Сбросить все настройки песни…"), message,
                                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return False
        if self.current is not t or self.job or not t.path.is_file() or not ensure_assets(self):
            return False
        try:
            # An empty record also masks the older settings directories.
            songs.save(t.key, {})
        except OSError as exc:
            QMessageBox.warning(self, "Count-In", str(exc))
            return False
        self.song_timer.stop()
        self.undo_timer.stop()
        self.resume_library = None
        self.open_files([t.path])
        return True

    def _reset_settings(self):
        """Back to the saved defaults, or to the factory settings when none are saved."""
        self._clear_mixer()
        if QSettings().value(DEFAULTS + "style") is not None:
            self._load_defaults()
            self.status.setText(_("Настройки по умолчанию восстановлены"))
            return
        self.style_seg.set_value("buildup")
        self.bars_seg.set_value(2)
        if not (self.current and self.current.sections):
            self.meter_seg.set_value("4/4")
        self.volume.setValue(0)
        self.count_voice.setCurrentIndex(self.count_voice.findData(COUNT_VOICE_DEFAULT))
        self.click_voice.set_value(METRONOME_VOICE_DEFAULT)
        for pan in self.pans.values():
            pan.setValue(0)
        for s in self.parts.values():
            s.setValue(0)
        self.trim.setChecked(False)
        for key, value in song_defaults().items():
            self.apply_song_option(key, value)
        self.fill_build.set_value(False)
        self.click_db.setValue(0)
        self._restore_fill_sound(None, 0, None)
        self.threshold.setValue(int(zn.QUIET_DB))
        self.status.setText(_("Настройки сброшены"))

    def _restore_fill_sound(self, voice, gain, bars):
        i = self.fill_voice.findData(voice)
        self.fill_voice.setCurrentIndex(i if i >= 0 else self.fill_voice.findData("hihat"))
        self.fill_db.setValue(count_volume(gain if gain is not None else 0))
        self.fill_bars.set_value(bars if bars in (0, 1, 2) else None)

    def _load_defaults(self):
        """Saved defaults; a value that no longer fits (an old meter) is skipped."""
        st = QSettings()
        self.volume.setValue(count_volume(st.value(DEFAULTS + COUNT_VOLUME_KEY), st.value(DEFAULTS + "volume", 0)))
        voice = self.count_voice.findData(st.value(DEFAULTS + "count_voice", COUNT_VOICE_DEFAULT))
        self.count_voice.setCurrentIndex(voice if voice >= 0 else self.count_voice.findData(COUNT_VOICE_DEFAULT))
        self.click_voice.set_value(st.value(DEFAULTS + "click_voice", METRONOME_VOICE_DEFAULT))
        self.click_db.setValue(count_volume(st.value(DEFAULTS + "click_db", 0)))
        self._restore_fill_sound(st.value(DEFAULTS + "fill_voice"), st.value(DEFAULTS + "fill_db", 0),
                                 st.value(DEFAULTS + "fill_bars", -1, type=int))
        for key, value in song_defaults().items():
            self.apply_song_option(key, value)
        self.fill_build.set_value(default_pause_build())
        if st.value(DEFAULTS + "style") is None:
            return

        def num(key, default=0):
            try:
                return int(st.value(DEFAULTS + key, default))
            except (TypeError, ValueError):
                return default

        for seg, key, cast in ((self.style_seg, "style", str), (self.bars_seg, "bars", int), (self.meter_seg, "meter", str)):
            if seg is self.meter_seg and self.current and self.current.sections:
                continue
            try:
                v = cast(st.value(DEFAULTS + key))
            except (TypeError, ValueError):
                continue
            if v in seg.values:
                seg.set_value(v)
        self._restore_levels({k: num("part/" + k) for k in self.parts},
                             [k for k in self.parts if pref_bool(DEFAULTS + "mute/" + k, False)])
        for name in self.parts:
            if name != "click":
                self.pans[name].setValue(num("pan/" + name))
        self.trim.setChecked(st.value(DEFAULTS + "trim", False) in (True, "true"))

    # --- pauses ---

    def _filling(self) -> bool:
        return self.fill.isChecked()

    def _click_sound(self, *_args):
        if not self.restoring:
            self._refresh()
            if self.play_start is not None and self.loop_on and self.loop_count_a.isChecked():
                self._apply_loop()
            self._swap_clicks()

    def _lead_toggled(self, _on):
        if self.current and not self.restoring:
            self.player.suppress_lead = self.suppress_lead.isChecked()
            self._song_changed()
            if self.player.suppress_lead:
                if not self._activate_mix() and not self._request_parts():
                    if self.conserve_resources and self.play_start is not None and self.player.lead is None:
                        self._stop()
                    self._prepare_lead()
            elif self.status.text() in (_("Готовлю приглушение соло…"), _("Приглушение соло готово"),
                                       _("Приглушение соло включится, когда будет готова гитарная дорожка.")):
                self.status.clear()

    def _cancel_lead(self):
        if self.lead_job is not None:
            self.lead_job.cancelled.set()
            self.lead_job = None
        self.lead_pool.clear()
        self.lead_estimate, self.lead_preview = None, None
        self.player.lead = None
        self.player.suppress_lead = False

    def _prepare_lead(self):
        enabled = self.suppress_lead.isChecked()
        self.player.suppress_lead = enabled
        if self.conserve_resources and (self.play_start is not None or self.want_play):
            return
        if not enabled or not self.current or self.lead_job is not None or self.preview_task is not None:
            return
        state = self.ready_preview if "guitar" in self.player.src[1] else None
        cache = state.stem_cache if state is not None else self.stem_cache
        if cache is None:
            self.status.setText(_("Приглушение соло включится, когда будет готова гитарная дорожка."))
            return
        guitar = cache[1]["guitar"]
        prepared = self.lead_estimate[1] if self.lead_estimate and self.lead_estimate[0] is guitar else None
        if (state is not None and self.lead_preview is state) or (state is None and prepared is not None):
            return
        self.lead_job = Job(prepare_lead_job, guitar, self.sr, prepared, state,
                            work=self._local_work(), stage=_("Готовлю приглушение соло…"))
        self.lead_job.signals.done.connect(self._lead_ready)
        self.lead_job.signals.failed.connect(self._lead_failed)
        self.status.setText(_("Готовлю приглушение соло…"))
        self.lead_pool.start(self.lead_job)

    def _lead_ready(self, result):
        job = self.lead_job
        if job is None or self.sender() is not job.signals:
            return
        self.lead_job = None
        guitar, _sr, _prepared, state = job.args
        estimate, mapped = result
        self.lead_estimate = guitar, estimate
        if mapped is not None and state is self.ready_preview:
            rendered_guitar, offset = self.player.src[1]["guitar"]
            self.player.lead, self.lead_preview = (mapped, offset, rendered_guitar), state
        if self.suppress_lead.isChecked():
            self.status.setText(_("Приглушение соло готово"))
            self._prepare_lead()

    def _lead_failed(self, error):
        if self.lead_job is not None and self.sender() is self.lead_job.signals:
            self.lead_job = None
            if self.suppress_lead.isChecked():
                self.status.setText(error, error=True)

    def _click_all_toggled(self, _on: bool):
        self._refresh()
        self._enable()
        self._swap_clicks()

    def _swap_clicks(self):
        """Render click changes off the Qt thread and discard outdated results."""
        if self.restoring:
            return
        if self.ready_preview is None or self.preview_task or self.want_play:
            self._restart_preview()
            return
        source = self.player.src
        if "click" not in source[1]:
            self._restart_preview()
            return
        state = self.ready_preview
        settings = self._playback_settings()
        track = self.current
        if state.sound[3:] != (audible_edits(track, settings), track.fade_key):
            self._restart_preview()
            return
        if self.click_job:
            self.click_job.cancelled.set()
        self.click_pool.clear()
        snapshot = replace(track, zones=[replace(z) for z in track.zones or []])
        click_job = self.click_job = Job(render_live_clicks, snapshot, settings, replace(state),
                                        source, self.player.sr)

        def ready(result):
            if self.click_job is not click_job:
                return
            self.click_job = None
            if (self.ready_preview is state and self.current is track
                    and self.player.src is source):
                new_source, clicks = result
                self.player.src = new_source
                state.sound = (*state.sound[:2], clicks, *state.sound[3:])

        def failed(error):
            if self.click_job is click_job:
                self.click_job = None
                self.status.setText(error, error=True)

        click_job.signals.done.connect(ready)
        click_job.signals.failed.connect(failed)
        self.click_pool.start(click_job)

    def _fill_toggled(self, on: bool):
        if self.restoring:
            return
        self._refresh()
        self._enable()
        if on:
            self._auto_zones()
        self._swap_clicks()

    def _levels_settled(self):
        """Guitar, vocals or the threshold stopped moving: show the backing and search the pauses again."""
        self._activate_mix()
        if (self.settings().levels or self.player.pans) and self._full_stems() is None and self.conserve_resources:
            self._request_parts()
        self._update_backing()
        self._auto_zones()
        if self.sep_job:
            self._next_tip()  # says at once that the pauses wait for the separation

    # --- background separation ---

    def _activate_mix(self):
        # A stretched neutral preview holds only the original. The first real edit
        # upgrades it once, at the same cursor position, without another separation.
        if (not self.restoring and self.ready_preview is not None and self.ready_preview.original_only
                and self._needs_parts(self.settings())):
            self._restart_preview()
            return True
        return False

    def _needs_parts(self, settings):
        return bool(settings.needs_stems or self.player.solo - {"click"}
                    or (self.player.eq_preview and tone.needs_stems(self.player.eq_preview[0])))

    def _request_parts(self):
        if self.restoring or self.pcm is None or self._full_stems() is not None or self.job:
            return False
        if self.conserve_resources and self.play_start is not None:
            self._stop()
        if self.sep_job and self.sep_job.args[-1] is True:
            self._cancel_separation()
        self._start_separation(requested=True)
        return True

    def _start_separation(self, pcm=None, sr=None, *, requested=False):
        if self.sep_job or self._full_stems() is not None:
            return
        pcm = self.pcm if pcm is None else pcm
        sr = self.sr if sr is None else sr
        cache_only = self.conserve_resources and not requested and not cloud_on()
        self.sep_job = Job(separate_job, self.current, pcm, sr, cache_only, work=self._local_work())
        self._interactive(self.sep_job)
        self.sep_job.signals.cache_miss.connect(self._stem_cache_missed)
        self.sep_job.signals.progress.connect(self._sep_progress)
        self.sep_job.signals.done.connect(self._separated)
        self.sep_job.signals.failed.connect(self._sep_failed)
        self.sep_started, self.sep_stage = None, None
        self.sep_pool.start(self.sep_job)

    def _stem_cache_missed(self, track):
        if track is self.current and self.sep_job is not None and self.sender() is self.sep_job.signals:
            self.stem_cache_checked = True
            self._queue_preview()

    def _cancel_separation(self):
        j, self.sep_job, self.after_sep = self.sep_job, None, []
        if j:
            j.cancelled.set()
            for sig in (j.signals.progress, j.signals.done, j.signals.failed):
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass
        self.hide_busy()

    def _sep_progress(self, text: str, done: int, total: int):
        if self.analysis_job is not None or self.sep_job is None or self.sender() is not self.sep_job.signals:
            return
        if self.want_play and self.conserve_resources:
            self.sep_stage = text
            self._resource_progress(text, done, total)
            return
        # The cloud goes through stages (upload, queue, separation, download), each named and counted from zero.
        local = text == _("Разделение на дорожки")
        title = _("Разделяю на дорожки") if local else text
        if text != self.sep_stage:
            self.sep_stage, self.sep_started = text, None
        if not total:
            if not local:
                self.show_busy(title, _(BUSY_WHY["separation"]), None, "", self.busy_docked)
            return
        # Time left from the chunks after the first; the first one carries model loading.
        if self.sep_started is None:
            self.sep_started = (time.monotonic(), done)
        t0, d0 = self.sep_started
        left = (total - done) * (time.monotonic() - t0) / (done - d0) if done > d0 else None
        rest = (_("осталось ~{m}:{s:02d}", m=int(left // 60), s=int(left % 60)) if left is not None
                else _("считаю время…"))
        self.show_busy(title, _(BUSY_WHY["separation"]), done / total, rest, self.busy_docked)

    def _separated(self, result):
        t, full, cached = result
        if t is not self.current or self.sep_job is None or self.sender() is not self.sep_job.signals:
            return
        self.sep_job = None
        self.stem_cache_checked = True
        if full is None:
            if (self.after_sep or self.player.solo - {"click"} or self.suppress_lead.isChecked()
                    or self._needs_parts(self.settings())):
                self._start_separation(requested=True)
                return
            self._queue_preview()
            return
        self.stem_cache = full
        self.practice_timer.start()
        if self.take_panel is not None:
            self.take_panel.stems_ready()
        if self.analysis_job is not None:
            return
        self.hide_busy()
        self._update_backing()
        from .core import worker

        if cached:
            self.status.setText(_("Дорожки взяты из кэша, эту песню уже разделяли"))
        elif worker.separator().last:
            sec, name = worker.separator().last
            log.info("parts ready in %.1f s with %s", sec, name)
            self.status.setText(_("Дорожки готовы за {m}:{s:02d} · {how}", m=int(sec // 60), s=int(sec % 60), how=name))
        todo, self.after_sep = self.after_sep, []
        for fn in todo:
            fn()
        self._auto_zones()
        if not (self.conserve_resources and self.play_start is not None):
            self._restart_preview()
        self._prepare_lead()

    def _sep_failed(self, msg: str):
        if self.sep_job is None or self.sender() is not self.sep_job.signals:
            return
        self.sep_job, self.after_sep = None, []
        self.stem_cache_checked = True
        if self.analysis_job is None:
            self.hide_busy()
        if self.want_play and self._needs_parts(self._playback_settings()):
            self._stop()
        self.status.setText(msg, error=True)
        self._queue_preview()

    def _wait_for_stems(self, fn, needed: bool = True) -> bool:
        """While the background separation runs, an action that needs stems waits for it instead of separating
        on its own. True when fn got queued."""
        if not (needed and self.sep_job) or self._full_stems() is not None:
            return False
        if fn not in self.after_sep:
            self.after_sep.append(fn)
        # The waiting action shows in the centred card, which unfolds for a few seconds.
        self.wave.busy.wait.setText(_("Начнётся сразу, как только дорожки будут готовы"))
        self.wave.busy.wait.show()
        self._undock_busy()
        return True

    def _pedal_eq(self):
        from .guitarmatch import pedal_levels
        if self.job or self.pcm is None:
            return
        if self._full_stems() is None:
            self._request_parts()
            if self._wait_for_stems(self._pedal_eq):
                return
            self.status.setText(_("Сначала подготовьте дорожки в микшере."))
            return
        a,b = self.wave.sel or (0.,self.current.duration)
        self._run(pedal_levels, self.current, self.pcm, self._full_stems()["guitar"], self.sr,
                  round(a*self.sr), round(b*self.sr), on_done=self._pedal_ready)

    def _pedal_ready(self, levels):
        from .guitarmatch import graphic_dialog
        track = self.job.track_source
        self._finish()
        if track is self.current:
            graphic_dialog(self, levels, self.sr)

    def _guitar_match(self):
        """Opens the take-vs-original window once the whole-song stems exist."""
        from .guitarmatch import GuitarMatchDialog

        if self.pcm is None:
            return
        if self.conserve_resources and self.sep_job is not None and self.sep_job.args[-1] is True:
            self._cancel_separation()
        if self._full_stems() is None and self.conserve_resources and self.sep_job is None:
            self._stop()
            self._start_separation(requested=True)
        if self._wait_for_stems(self._guitar_match):
            return
        st = self._full_stems()
        if st is None:
            self.status.setText(_("Дорожки ещё не разделены, попробуйте через минуту"))
            return
        GuitarMatchDialog(self, self.pcm, self.sr, st, self.current.path.stem).show()

    def _full_stems(self):
        return self.stem_cache[1] if self.pcm is not None and _covers(self.stem_cache, 0, len(self.pcm)) else None

    def _update_backing(self):
        """The waveform shows what will be heard: the song minus the turned-down stems, once they exist. With
        the fill on, the pauses get searched in the same mix. All of it runs in mix_job off the UI thread; a
        newer request makes an older result stale."""
        t, s = self.current, self.settings()
        if self.pcm is None or t is None:
            return
        st = self._full_stems()
        t.search_levels = search_levels(t, s)
        levels = dict(s.levels) if st is not None else {}
        sl = search_levels(t, s) if st is not None else {}
        search = None
        if t.analysis and s.fill and t.zones_key != search_key(t, s) and (st is not None or not search_levels(t, s)):
            search = (t.bars, s.threshold, sl, bool(sl) and not t.auto_done, t.ref_db)
        wave_key = (id(st) if st is not None else None, tuple(sorted(levels.items())), tuple(sorted(s.pans.items())))
        if wave_key == self.backing_key and search is None and self.mix_pending is None:
            self.wave.update()
            return
        pending = (t, wave_key, id(st) if search else None,
                   (id(search[0]), search[1], tuple(sorted(sl.items())), search[3:]) if search else None)
        if self.mix_pending == pending:
            return
        self.mix_pending = pending
        self.mix_seq += 1
        self.mix_wanted = (t, wave_key, tuple(sorted(sl.items())))
        self.mix_pool.clear()
        if self.mix_task:
            self.mix_task.cancelled.set()
        j = self.mix_task = Job(mix_job, self.mix_seq, self.pcm, self.sr, st, levels, search, self.mix_audio, s.pans,
                work=self._local_work(), stage=_("Подготовка волны и пауз"))
        j.signals.done.connect(self._mixed)
        j.signals.failed.connect(self._mix_failed)
        self.mix_pool.start(j)

    def _mix_failed(self, error):
        if self.mix_task and self.sender() is self.mix_task.signals:
            self.mix_task = self.mix_pending = None
            self.status.setText(error, error=True)

    def _mixed(self, result):
        seq, frames, env, found, used, quiet = result
        if seq != self.mix_seq or self.mix_wanted[0] is not self.current:
            return  # the levels moved again or the track changed
        t, key, sl = self.mix_wanted
        self.mix_task = self.mix_pending = None
        self.backing_key = key
        if quiet != self.hidden_parts:
            self.hidden_parts = quiet
            self._sync_channels()
        self.wave.set_env(env, frames / self.sr)
        if found is None:
            return
        threshold, fit = used
        if fit:
            t.auto_done = True
            if threshold != self.threshold.value():
                self.threshold.blockSignals(True)  # the search already ran with it; no second one
                self.threshold.setValue(int(threshold))
                self.threshold.blockSignals(False)
                self._labels()
                self.status.setText(_("Порог тишины подобран по разделённому треку: {v:+d} дБ", v=int(threshold)))
        self._set_found(t, found, (sl, float(threshold)))

    def _auto_zones(self):
        """With the fill on, pauses follow the levels and the threshold; nothing to press."""
        t, s = self.current, self.settings()
        if t:
            t.search_levels = search_levels(t, s)
        if not (t and t.analysis and self.pcm is not None and s.fill) or self.restoring or t.zones_key == search_key(t, s):
            return
        if self.conserve_resources and self.play_start is not None:
            self.zones_pending = True
            return
        if self.job:
            self.zones_pending = True
            return
        st = self._full_stems()
        if st is None and search_levels(t, s) and self.sep_job:
            return  # _separated searches again
        if st is not None or not search_levels(t, s):
            self._update_backing()  # the search runs with the mix, off the UI thread
            return
        self._run(zones_job, t, s, self.pcm, self.sr, self.stem_cache, on_done=self._zones_found)

    def _set_found(self, t: Track, found: list, key: tuple):
        """Found pauses replace the earlier found ones; pauses the user made or edited stay, and one the user
        removed never comes back. The search always runs without the parts last turned down (search_levels), so
        turning the guitar back on keeps the pauses while a threshold change rebuilds them."""
        found = [z for z in found if not any(i in t.dismissed for i in range(z.first, z.last + 1))]
        zones = zn.merge([z for z in (t.zones or []) if z.kept], found)
        t.covered = _bars_of(zones)
        changed = zones != t.zones
        t.zones, t.zones_key = zones, key
        self._refresh()
        if changed:
            self._swap_clicks()

    def _zones_found(self, result):
        track, zones, key, full = result
        snapshot = self.job.args[0]
        self._finish()
        if track is not self.current:
            return
        self.stem_cache = full
        self._update_backing()
        if snapshot.bars is track.bars:
            self._set_found(track, zones, key)
        self._enable()
        self._auto_zones()  # the levels may have moved during the search
        self._restart_preview()  # a preview that played without stems picks them up now

    def _zones_edited(self, zones: list):
        if self.current:
            t, now = self.current, _bars_of(zones)
            t.dismissed = (t.dismissed | (t.covered - now)) - now
            # Persist the original source times. Only newly removed/restored bars affect old dismissals.
            added = now - t.covered
            spans = t.dismissed_times + [(t.bars[i].start, t.bars[i].end) for i in t.covered - now]
            for i in added:
                a, b = t.bars[i].start, t.bars[i].end
                spans = [(x, y) for lo, hi in spans for x, y in ((lo, min(hi, a)), (max(lo, b), hi)) if x < y]
            t.dismissed_times = sorted(set(spans))
            t.covered = now
            t.zones = [zn.mapped(z, t.bars, *zn.bounds(t.bars, z)) if z.kept else z for z in zones]
            self._refresh()
            self._swap_clicks()

    def _mark_boundary(self, side):
        if self.current and self.current.analysis and not self.job:
            self.wave.mark_boundary(side, self._here() or 0.)

    def _sync_edits(self, t):
        self.wave.set_edits(t.edits if t else (), t.fades if t else (), bool(t and t.hide_cuts))
        self.fold_button.setToolTip(_("Показать вырезы") if self.wave.fold else _("Скрыть вырезы"))
        for control in (self.fold_action, self.fold_button):
            control.setEnabled(bool(self.wave.cuts))
            control.setChecked(bool(t and t.hide_cuts))

    def _fold_cuts(self, hidden):
        if t := self.current:
            t.hide_cuts = hidden
            self._sync_edits(t)
            self.wave.update()
            self._song_changed()

    def _set_fade(self, fade):
        t = self.current
        if not t or self.job:
            return
        kept = tuple(f for f in t.fades if (f.edge, f.incoming) != (fade.edge, fade.incoming))
        updated = timeline.valid_fades((*kept, fade), t.duration, t.edits)
        if t.fades != updated:
            self._snap_undo()
            t.fades = updated
            self._refresh()
            self._snap_undo()
            self._restart_preview()

    def _selection_mode(self, on: bool):
        self.wave.selection_mode = on
        self.wave.setCursor(Qt.CrossCursor if on else Qt.OpenHandCursor)

    def _span_selected(self, show_menu: bool):
        span = self.wave.sel
        self.selection_actions.setEnabled(span is not None)
        self._sync_transport_loop()
        self.wave.place_selection_bar()
        self.zoom_selection_a.setEnabled(span is not None)
        self.selection_time.setText(f"{fmt_short(span[0])} – {fmt_short(span[1])}" if span else "")
        self.selection_actions.setToolTip(self.selection_time.text() or _("Изменить темп, скорость или границы выделенного участка."))
        self.wave.update()
        self._song_changed()
        if show_menu:
            self._selection_menu()

    def _zoom_selection(self):
        if self.wave.sel:
            a, b = self.wave.sel
            pad = max(.05, (b - a) * .06)
            self.wave.show_range(a - pad, b + pad)

    def _select_to_end(self):
        w = self.wave
        if not (self.current and self.current.analysis):
            return
        here = self._here()
        start = max(0., self.current.t0 if here is None else here)
        if start < w.duration:
            w.sel = (start, w.duration)
            self._span_selected(False)

    def _nudge_selection(self, end: bool, direction: int):
        w = self.wave
        span = list(w.sel)
        side = int(end)
        choices = [x for x in (0., *w.beats, w.duration) if direction * (x - span[side]) > 1e-8]
        if choices:
            span[side] = min(choices, key=lambda x: abs(x - span[side]))
            if span[0] < span[1]:
                w.sel = tuple(span)
                self._span_selected(False)

    def _edit_selection_bounds(self):
        w = self.wave
        original = w.sel
        if original is None:
            return
        dialog = QDialog(self, windowTitle=_("Границы выделения"))
        box = QVBoxLayout(dialog)
        note = QLabel(_("Введите секунды (12.500) или такт:долю (5:2). Shift+←/→ двигает начало, Option/Alt+Shift+←/→ — конец."),
                      wordWrap=True)
        box.addWidget(note)
        grid = QGridLayout()
        fields = [QLineEdit(f"{at:.3f}") for at in original]
        for i, (label, edit) in enumerate(zip((_("Начало"), _("Конец")), fields)):
            grid.addWidget(QLabel(label), i, 0)
            grid.addWidget(edit, i, 1)
        box.addLayout(grid)
        error = QLabel(objectName="warning")
        box.addWidget(error)

        def read(edit, old):
            value = edit.text().strip()
            if value == f"{old:.3f}":
                return old
            if ":" in value:
                bar, beat = (int(n) for n in value.split(":"))
                if not 1 <= bar <= len(w.bars) or not 1 <= beat <= len(w.bars[bar - 1].beats):
                    raise ValueError
                return w.bars[bar - 1].beats[beat - 1]
            return float(value.replace(",", "."))

        def apply():
            try:
                a, b = (read(edit, old) for edit, old in zip(fields, original))
                if not 0 <= a < b <= w.duration:
                    raise ValueError
            except ValueError:
                error.setText(_("Проверьте начало и конец выделения."))
                return
            w.sel = (a, b)
            self._span_selected(False)
            dialog.accept()

        buttons = QHBoxLayout()
        buttons.addStretch()
        add_buttons(buttons, dialog,
                    QPushButton(_("Применить"), objectName="primary", default=True, clicked=apply))
        box.addLayout(buttons)
        run_dialog(dialog)

    def _export_selection(self, span, *, apply_eq=False):
        if self.job:
            return
        t, s = self.current, self._playback_settings()
        if not apply_eq:
            s.eq = {}
        base = target_path(t.path, replace(s, fmt="wav"), self.info or io.probe(t.path))
        filters = {"WAV (*.wav)": ".wav", "FLAC (*.flac)": ".flac", "MP3 (*.mp3)": ".mp3", "ALAC (*.m4a)": ".m4a"}
        name, selected = QFileDialog.getSaveFileName(self, _("Экспортировать выделение"),
                                                     str(base.with_name(f"{t.path.stem}_selection.wav")), ";;".join(filters))
        if not name:
            return
        out = Path(name)
        if not out.suffix:
            out = out.with_suffix(filters.get(selected, ".wav"))
        try:
            if io.format_of(out) == "mp3":
                s.output_rate = export_value("export/mp3_rate", io.MP3_RATES, 0)
        except ValueError as e:
            QMessageBox.warning(self, "Count-In", str(e))
            return
        self._stop()
        def save_selection():
            if t is self.current and not self.job:
                self.export_reveal = pref_bool(OUT_REVEAL, True)
                self._run(save_job, t, s, self.stem_cache, span, out, self.pcm, self.lead_estimate, on_done=self._saved)

        if not self._wait_for_stems(save_selection, s.needs_stems):
            save_selection()

    def _selection_speed(self, span=None):
        t, span = self.current, span or self.wave.sel
        if not t or not span or self.job:
            return
        a, b = span
        rate = timeline.Timeline(t.duration, self.speed / 100, t.edits).rate_at(a)
        value, ok = QInputDialog.getInt(self, _("Скорость участка"), _("Процент от исходной скорости"),
                                        round(rate * 100), 50, 150)
        if ok and t is self.current:
            self._set_audio_edits(timeline.with_edit(t.edits, a, b, value / 100))

    def _selection_menu(self, *, include_loop=False, command=None):
        t, span = self.current, self.wave.sel
        if not (t and t.analysis and span):
            return
        a, b = span
        clock = timeline.Timeline(t.duration, self.speed / 100, t.edits)
        audible = clock.output_at(b) - clock.output_at(a) >= .02
        menu = QMenu()
        menu.setStyleSheet("QMenu::item { font-size: 16px; min-width: 240px; padding: 8px 16px; }")
        if include_loop:
            self._add_current_loop_actions(menu)
            menu.addSeparator()
        loop = menu.addAction(_("Играть по кругу"))
        named_loop = menu.addAction(_("Сохранить именованную петлю…"))
        tap = menu.addAction(_("Настучать темп выделения"))
        tempo_edit = menu.addAction(_("Изменить темп и размер…"))
        pause = menu.addAction(_("Сделать паузой с хай-хэтом"))
        menu.addSeparator()
        cut = menu.addAction(_("Вырезать выделение"))
        speed = menu.addAction(_("Скорость участка…"))
        uncut = menu.addAction(_("Вернуть вырезанное"))
        reset_speed = menu.addAction(_("Сбросить скорость участка"))
        menu.addSeparator()
        exact = menu.addAction(_("Границы выделения…"))
        to_end = menu.addAction(_("Выделить до конца песни"))
        zoom = menu.addAction(_("Масштаб по выделению"))
        save = menu.addAction(_("Экспортировать выделение…"))
        save_eq = menu.addAction(_("Экспортировать выделение с EQ…"))
        save_eq.setVisible(bool(self.player.eq))
        save_eq.setEnabled(audible)
        joins = [end for (_, end, *_), (start, *_) in zip(clock.pieces, clock.pieces[1:])
                 if end < start and a < start and end < b]
        audition = menu.addAction(_("Прослушать стык"))
        fade = menu.addAction(_("Сглаживание стыков…"))
        audition.setEnabled(bool(joins))
        fade.setEnabled(any(e.speed is None for e in t.edits))
        clear = menu.addAction(_("Снять выделение"))
        for action in (loop, named_loop, tap, cut, save):
            action.setEnabled(audible)
        tempo_edit.setEnabled(bool(t.sections))
        pause.setEnabled(bool(t.bars))
        overlaps = [e for e in t.edits if e.start < b and a < e.end]
        uncut.setEnabled(any(e.speed is None for e in overlaps))
        reset_speed.setEnabled(any(e.speed is not None for e in overlaps))
        if command is None:
            chosen = menu.exec(QCursor.pos())
        else:
            chosen = {"loop": loop, "speed": speed, "tap": tap, "pause": pause,
                      "cut": cut, "save": save, "clear": clear}[command]
            if not chosen.isEnabled() or self.job:
                return
        if chosen is loop:
            self._activate_loop(span)
        elif chosen is named_loop:
            self._name_loop(span)
        elif chosen is pause:
            self._make_pause(a, b)
        elif chosen is tap:
            self._tap_span(t, span)
        elif chosen is tempo_edit:
            self._edit_tempo_section(tempo.index(t.sections, a), QCursor.pos(), span)
        elif chosen is cut:
            self._set_audio_edits(timeline.with_edit(t.edits, a, b, None))
        elif chosen is speed:
            self._selection_speed()
        elif chosen is uncut or chosen is reset_speed:
            self._set_audio_edits(timeline.without_edit(t.edits, a, b, cutting=chosen is uncut))
        elif chosen is exact:
            self._edit_selection_bounds()
        elif chosen is to_end:
            self._select_to_end()
        elif chosen is zoom:
            self._zoom_selection()
        elif chosen is save or chosen is save_eq:
            self._export_selection(span, apply_eq=chosen is save_eq)
        elif chosen is audition:
            seam = clock.output_at(min(joins, key=lambda at: abs(at - (a + b) / 2)))
            self._play_at(clock.source_at(max(0., seam - 1)), audition_end=clock.source_at(min(clock.length, seam + 1)))
        elif chosen is fade:
            value, ok = QInputDialog.getInt(self, _("Сглаживание стыков"), _("Миллисекунд с каждой стороны"),
                                            round(t.cut_fade_ms), 0, 100)
            if ok and value != t.cut_fade_ms:
                self._snap_undo()
                t.cut_fade_ms = value
                self._song_changed()
                self._snap_undo()
                self._restart_preview()
        elif chosen is clear:
            self.wave.clear_selection()

    def _loop_menu(self):
        badge = self.wave.loop_badge
        badge.setChecked(self.loop_on)
        if self.current and self.loop and not self.job:
            menu = QMenu()
            self._add_current_loop_actions(menu)
            menu.exec(badge.mapToGlobal(badge.rect().bottomLeft()))

    def _lane_menu(self, at, pos):
        t = self.current
        if not t or self.job:
            return
        menu = QMenu()
        edit = next((e for e in (*self.wave.cuts, *t.edits) if e.start <= at <= e.end), None)
        if edit is None:
            return
        reveal = audition = None
        if edit.speed is None:
            reveal = menu.addAction(_("Показать вырезы") if t.hide_cuts else _("Скрыть вырезы"))
            audition = menu.addAction(_("Прослушать стык"))
        change = menu.addAction(_("Скорость участка…")) if edit.speed is not None else None
        reset = menu.addAction(_("Вернуть вырезанное") if edit.speed is None else _("Сбросить скорость участка"))
        chosen = menu.exec(pos)
        if t is not self.current or chosen is None:
            return
        if chosen is reveal:
            self._fold_cuts(not t.hide_cuts)
        elif chosen is audition:
            clock = timeline.Timeline(t.duration, self.speed / 100, t.edits)
            seam = clock.output_at(edit.start)
            self._play_at(clock.source_at(max(0., seam - 1)), audition_end=clock.source_at(min(clock.length, seam + 1)))
        elif chosen is reset:
            self._set_audio_edits(timeline.without_edit(t.edits, edit.start, edit.end, cutting=edit.speed is None))
        elif chosen is change:
            self._selection_speed((edit.start, edit.end))

    def _wave_menu(self, at: float, pos: QPoint):
        w, t = self.wave, self.current
        if t is None or t.analysis is None:
            return
        inside_loop = self.loop is not None and self.loop[0] <= at <= self.loop[1]
        if w.sel is not None and w.sel[0] <= at <= w.sel[1]:
            self._selection_menu(include_loop=inside_loop)
            return
        menu = QMenu()
        if w._near_marker(w.x_of(at)):
            menu.addAction(_("Вернуть «1», найденную детектором"), self._reset_t0)
            if t.analysis.alt_downbeat is not None:
                menu.addAction(_("Другая «1»"), self._use_alt)
            menu.addSeparator()
        if inside_loop:
            self._add_current_loop_actions(menu)
            menu.addSeparator()
        speed_edit = next((edit for edit in t.edits if edit.speed is not None and edit.start <= at < edit.end), None)
        if speed_edit is not None:
            def reset_speed():
                if self.current is t:
                    self._set_audio_edits(timeline.without_edit(t.edits, speed_edit.start, speed_edit.end, cutting=False))

            menu.addAction(_("Сбросить скорость участка"), reset_speed).setEnabled(self.job is None)
            menu.addSeparator()
        index = w._zone_at_time(at)
        bar = w._bar_at(at)
        if index is not None:
            edit = menu.addAction(_("Настроить паузу…"))
            remove = menu.addAction(_("Убрать паузу"))
            chosen = menu.exec(pos)
            index = w._zone_at_time(at)
            if index is not None and chosen is edit:
                self._edit_zone(index)
            elif index is not None and chosen is remove:
                w._set_zones(w.zones[:index] + w.zones[index + 1:])
        elif bar is not None:
            add = menu.addAction(_("Сделать такт паузой"))
            if menu.exec(pos) is add and (bar := w._bar_at(at)) is not None:
                w.add_zone(bar)
        else:
            go = menu.addAction(_("Перейти к такту…"))
            if menu.exec(pos) is go:
                self._goto_bar()

    def _activate_loop(self, span: tuple[float, float], rate: float | None = None):
        t = self.current
        clock = edit_clock(t, self.settings())
        if clock.output_at(span[1]) - clock.output_at(span[0]) < .02:
            self.status.setText(_("В выделении нет аудио для петли."))
            return
        self._snap_undo()
        self.loop, self.loop_on, self.loop_rate = span, True, rate
        self._snap_undo()
        self.trainer_steps = self.player.laps = 0
        self._apply_loop()
        self._refresh()
        self._play_at(span[0], preroll=True)

    def _resize_loop(self, span: tuple[float, float]):
        t = self.current
        if t is None or self.loop is None or self.job:
            return
        clock = edit_clock(t, self.settings())
        if clock.output_at(span[1]) - clock.output_at(span[0]) < .02:
            self.status.setText(_("В выделении нет аудио для петли."))
            return
        self._snap_undo()
        self.loop = span
        self.trainer_steps = self.player.laps = 0
        self._apply_loop(clamp_position=True)
        self._refresh()
        self._snap_undo()
        if (self.loop_on and self.play_start is not None and self.audition_end is None
                and (self.player.loop is None
                     or self.ready_preview.sound[3] != audible_edits(t, self._playback_settings()))):
            self._restart_preview()

    def _name_loop(self, span: tuple[float, float]):
        t = self.current
        name, ok = QInputDialog.getText(self, _("Сохранить именованную петлю"), _("Название"))
        name = name.strip()
        if not ok or not name:
            return
        rate = edit_clock(t, self._playback_settings()).rate_at(span[0])
        speed, ok = QInputDialog.getInt(self, _("Скорость петли"), _("Процент от исходной скорости"), round(rate * 100), 50, 150)
        if ok:
            self._snap_undo()
            others = tuple(loop for loop in t.saved_loops if loop.name.casefold() != name.casefold())
            t.saved_loops = (*others, timeline.Loop(name, *span, speed / 100))
            self._song_changed()
            self._snap_undo()

    def _show_saved_loops(self):
        menu, t = self.saved_loops_menu, self.current
        menu.clear()
        loops = t.saved_loops if t else ()
        if t and self.loop is not None:
            self._add_current_loop_actions(menu)
            if loops:
                menu.addSeparator()
        for loop in loops:
            label = f"{loop.name.replace('&', '&&')}  ·  {fmt_short(loop.start)}–{fmt_short(loop.end)}  ·  {round(loop.speed * 100)}%"
            menu.addAction(label, lambda loop=loop: self._activate_loop((loop.start, loop.end), loop.speed))
        if loops:
            menu.addSeparator()
            menu.addAction(_("Удалить сохранённую петлю…"), self._remove_saved_loop)
        elif menu.isEmpty():
            menu.addAction(_("Сохранённых петель пока нет")).setEnabled(False)

    def _loop_speed_pct(self, track: Track, span: tuple[float, float]) -> int:
        rate = (self.loop_rate if span == self.loop and self.loop_rate is not None
                else edit_clock(track, self.settings()).rate_at(span[0]))
        return round(rate * 100)

    def _add_current_loop_actions(self, menu: QMenu):
        speed = self._loop_speed_pct(self.current, self.loop)
        repeat = (_("Текущая петля · {speed}% · повтор включён", speed=speed) if self.loop_on else
                  _("Текущая петля · {speed}% · повтор выключен", speed=speed))
        menu.addAction(repeat).setEnabled(False)
        toggle = _("Выключить повтор") if self.loop_on else _("Включить повтор")
        menu.addAction(toggle, self._toggle_loop).setEnabled(self.job is None)
        menu.addAction(_("Скорость текущей петли…"), self._change_loop_speed).setEnabled(self.job is None)
        menu.addAction(_("Удалить текущую петлю"), self._remove_current_loop).setEnabled(self.job is None)

    def _change_loop_speed(self):
        track, span = self.current, self.loop
        if track is None or span is None or self.job:
            return
        speed, ok = QInputDialog.getInt(self, _("Скорость петли"), _("Процент от исходной скорости"),
                                        self._loop_speed_pct(track, span), 50, 150)
        if ok and track is self.current and span == self.loop and self.loop_rate != speed / 100:
            self._snap_undo()
            self.loop_rate = speed / 100
            self._snap_undo()
            self.trainer_steps = self.player.laps = 0
            self._refresh()
            if self.loop_on:
                self._restart_preview()

    def _remove_current_loop(self):
        if self.loop is None or self.job:
            return
        self._snap_undo()
        rebuild = self.loop_on and (self.loop_rate is not None or self.trainer_steps or (self.ready_preview and self.ready_preview.loop_span))
        self.loop, self.loop_on, self.loop_rate = None, False, None
        self.trainer_steps = self.player.laps = 0
        self._apply_loop()
        self._refresh()
        self._snap_undo()
        if rebuild:
            self._restart_preview()

    def _remove_saved_loop(self):
        t = self.current
        name, ok = QInputDialog.getItem(self, _("Удалить сохранённую петлю"), _("Название"),
                                        [loop.name for loop in t.saved_loops], 0, False)
        if ok:
            self._snap_undo()
            t.saved_loops = tuple(loop for loop in t.saved_loops if loop.name != name)
            self._song_changed()
            self._snap_undo()

    def _trim_to_attack(self):
        t = self.current
        if not t or not t.analysis or not t.sections or self.pcm is None or self.job:
            return
        if self.play_start is not None or self.want_play or (self.take_panel and self.take_panel.busy()):
            self.status.setText(_("Сначала остановите воспроизведение или запись."))
            return
        if (not t.proposed or t.guitar_import or t.legacy_guitar_import or t.bpm_manual or t.t0 != t.analysis.first_downbeat
                or t.sections[0] != t.proposed[0] or t.sections[0].pickup_start is not None
                or any(e.speed is None and e.start <= t.t0 + .03 for e in t.edits)):
            self.status.setText(_("В начале уже есть правки. Для обрезки выделите фрагмент вручную."))
            return
        attack = an.first_attack(self.pcm, self.sr, t.analysis)
        if attack is None:
            self.status.setText(_("Нет уверенной атаки у первой доли. Вступление сохранено."))
            return
        cut = (round(attack * self.sr) - round(.002 * self.sr)) / self.sr
        w = self.wave
        previous = w.sel, w.v0, w.v1
        w.sel = (0., cut)
        w.show_range(-.04, max(.35, attack + .2))
        w.update()
        text = _("Убрать первые {ms} мс? Отсчёт закончится на атаке в {at} мс. "
                 "До неё останется 2 мс. Исходный файл сохранится.").format(ms=f"{cut*1000:.2f}", at=f"{attack*1000:.2f}")
        choice = QMessageBox.question(self, _("Обрезать до первой атаки…"), text,
                                      QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        if self.current is not t:
            return
        if choice != QMessageBox.Yes:
            w.sel = previous[0]
            w.show_range(*previous[1:])
            w.update()
            return
        w.sel = None
        self._span_selected(False)
        self._set_audio_edits(timeline.with_edit(t.edits, 0., cut, None), attack=attack)
        self._to_start()
        w.show_range(-.04, max(.35, attack + .2))
        self.status.setText(_("Убрано {ms} мс. Вернуть начало можно через «Отменить».").format(ms=f"{cut*1000:.2f}"))

    def _set_audio_edits(self, edits: tuple[timeline.Edit, ...], *, attack=None):
        t = self.current
        if not t or t.edits == edits:
            return
        clock = timeline.Timeline(t.duration, self.speed / 100, edits)
        if clock.length < .02:
            self.status.setText(_("После подрезки должен остаться хотя бы один фрагмент аудио."))
            return
        self._snap_undo()
        t.edits = edits
        t.fades = timeline.valid_fades(t.fades, t.duration, edits)
        if attack is not None:
            t.t0 = attack
            t.sections = [replace(t.sections[0], anchor=attack), *t.sections[1:]]
            self._regrid()
            self._show_detector()
        if self.loop_on and self.loop and clock.output_at(self.loop[1]) - clock.output_at(self.loop[0]) < .02:
            self.loop_on = False
            self._apply_loop()
        self._refresh()
        self._snap_undo()
        self._restart_preview()

    def _make_pause(self, start: float, end: float):
        """A span becomes a pause (replacing the ones it overlaps); its tempo and meter open at once."""
        t = self.current
        z = zn.mapped(zn.Zone(0, 0, manual=True, free=True), t.bars, start, end)
        if self._edit_pause(z) != "keep":
            return
        kept = [old for old in t.zones or [] if (bounds := zn.bounds(t.bars, old))[1] <= start or end <= bounds[0]]
        self._zones_edited(sorted([*kept, z], key=lambda q: zn.bounds(t.bars, q)[0]))

    def _edit_zone(self, i: int) -> bool:
        """Tempo and meter of pause i; False when the dialog was cancelled."""
        t = self.current
        if not (t and t.zones and i < len(t.zones)):
            return False
        z = t.zones[i]
        action = self._edit_pause(z)
        if action == "cancel":
            return False
        if action == "remove":
            t.zones.pop(i)
        self._zones_edited(t.zones)
        return True

    def _edit_pause(self, z):
        t = self.current
        a, b, bpm, n = zn.describe(t.bars, z)
        d = ZoneDialog(self, a, b, bpm, n, z.count_in, zone=z)
        if self.fill_bars.value() is not None:
            d.count_in.setEnabled(False)
            d.count_label.setText(_("Для отдельных отсчётов выберите «По каждой паузе»"))
        result = run_dialog(d)
        if d.removed:
            return "remove"
        elif d.reset:
            z.bpm = z.beats = None
            z.manual = True
        elif result == QDialog.Accepted:
            # Only what changed becomes an override; untouched fields keep following the song
            if abs(d.bpm.value() - bpm) > 0.05:
                z.bpm = d.bpm.value()
            if d.meter != n:
                z.beats = d.meter
            z.manual = True
        else:
            return "cancel"
        z.count_in = d.count_in.isChecked()
        return "keep"

    # --- preview while editing ---

    def _restart_preview(self, separate: bool = False):
        """Rebuilds the playing preview after an edit and carries on from the same song position."""
        if self.job or self.restoring:
            return
        if self.play_start is not None:
            self.resume_at = self._playable(self.ready_preview.source_at(self.player.pos / self.sr))
            if self.loop_on and self.loop and not self.loop[0] <= self.resume_at < self.loop[1]:
                self.resume_at = self.loop[0]
            self.preroll, self.want_play = False, True  # the old buffer plays until the new one replaces it
        elif self.want_play and self.pending_buffer is not None:
            # A pause search may change the click grid while the rendered buffer
            # is waiting for exclusive playback. Preserve its pending seek.
            self.resume_at, self.preroll = self.pending_buffer[3:5]
        self._queue_preview(separate)

    def _play_from(self, t: float):
        """Double-click on the waveform: plays from the bar before that point, so a pause can be heard in place."""
        if self.job or not (self.current and self.current.analysis and self.pcm is not None):
            return
        bars = self.current.bars
        i = next((k for k, b in enumerate(bars) if b.start <= t < b.end), None)
        self._play_at(bars[max(i - 1, 0)].start if i is not None else max(0.0, t - 2.0))

    def _seek(self):
        """A click sets the local tempo selection and seeks during playback."""
        if self.wave.play_t is not None and self.wave.play_t < 0:
            self.wave.play_t = self._playable(self.wave.play_t)
            self._nav_changed()
        if self.current and self.current.sections and self.wave.play_t is not None:
            self.section_i = tempo.index(self.current.sections, self.wave.play_t)
            self.tempo_span = None
            self._section_values()
            self._show_detector()
            self._speed_bpm()
        if (self.play_start is not None or self.want_play) and self.wave.play_t is not None:
            self._play_at(self.wave.play_t)

    def _play_at(self, start: float, preroll: bool = False, audition_end: float | None = None):
        """Plays from the song time start, at once when the playing buffer holds it; with preroll a bar of
        clicks in the local tempo leads in."""
        if self.take_panel is not None:
            if self.take_panel.capturing():
                return
            self.take_panel.cancel_prepare()
            if self.take_panel.busy():
                self.take_panel.finish()
        if self.job or not (self.current and self.current.analysis and self.pcm is not None):
            return
        if self.loop_on and self.loop and audition_end is None and not self.loop[0] <= start < self.loop[1]:
            self.loop_on = False
            self._apply_loop()
        start = self._playable(start)
        preroll = (preroll and self.count_enabled.isChecked() and start >= self.wave.t0
                   and start > self.wave.first_click())
        s = self._playback_settings()
        if (self.play_start is not None and audition_end is None and self.audition_end is None
                and (not self.ready_preview.loop_span or self.ready_preview.loop_span == s.loop_span)
                and not (self.ready_preview.prefix and s.loop_span and self.player.loop is None)
                and self.ready_preview.sound[3:] == (audible_edits(self.current, s), self.current.fade_key)
                and self._jump(start, preroll)):
            if self.ready_preview.sound[:2] != (s.speed, s.semis):
                self.resume_at, self.preroll, self.want_play = start, False, True
                self._queue_preview()
            return
        self._stop()
        self.audition_end = audition_end
        s = self._playback_settings()
        if self._reuse_preview(s, start, preroll):
            return
        self.resume_at, self.preroll, self.want_play = start, preroll, True
        self._queue_preview()

    def _reuse_preview(self, settings: Settings, start: float | None = None, preroll: bool = False) -> bool:
        state = self.ready_preview
        t = self.current
        if state is None or state.stem_cache is not self.stem_cache or state.extra is not t.extra:
            return False
        base, stems = self.player.src
        if settings.suppress_lead and self.player.lead is None:
            return False
        if state.loop_span and state.loop_span != settings.loop_span:
            return False
        if len(stems) <= 1 and self._needs_parts(settings):
            return False
        try:
            clicks = clicks_for(t, settings)
        except (OSError, ValueError, EOFError):  # the normal worker path reports a missing or invalid MIDI pattern
            return False
        if state.sound != (settings.speed, settings.semis, clicks, audible_edits(t, settings), t.fade_key):
            return False
        sr = self.player.sr
        if start is not None:
            sample = state.sample_at(start, sr, len(base))
        elif not settings.count_enabled or not clicks:
            sample = state.sample_at(0., sr, len(base))
        elif state.clock:
            first_click = min((c.time for c in edited_clicks(t, settings, state.clock)), default=0.)
            sample = round((first_click - state.origin) * sr)
        else:
            sample = state.sample_at(min(c.time for c in clicks), sr, len(base))
        if sample is None or not 0 <= sample < len(base):
            return False
        if self.loop_on and self.loop and self.audition_end is None:
            a, b = (round(state.seconds_at(at) * sr) for at in self.loop)
            if not 0 <= a < b <= len(base):
                return False
        if warning := clip_note(state.clipped):
            self.status.setText(warning, error=True)
        self._start_buffer(base, stems, sr, start, preroll)
        return True

    def _playable(self, at: float) -> float:
        t = self.current
        if at < 0:
            # The waveform includes an empty margin before the first click.
            return max(at, min(0., self.wave.first_click())) if self.count_enabled.isChecked() else 0.
        at = min(at, (len(self.pcm) - 1) / self.sr)
        if t.edits:
            clock = edit_clock(t, self._playback_settings())
            if not clock.contains(at):
                return clock.source_at(min(clock.output_at(at), clock.length - 1 / self.sr))
        return at

    def _out(self, t: float) -> int:
        """Output sample of song time t in the playing buffer."""
        return round(self.ready_preview.seconds_at(t) * self.player.sr)

    def _jump(self, t: float, preroll: bool = False) -> bool:
        """Moves playback to song time t inside the playing buffer; False when the buffer does not hold it."""
        i = self.ready_preview.sample_at(t, self.player.sr, len(self.player.src[0]))
        if i is None:
            return False
        if (preroll and self.loop_on and self.loop and self.player.loop_intro is not None and self.loop_count_a.isChecked() and
                self.player.loop == (i, self._out(self.loop[1])) and self.audition_end is None):
            self.player.set_loop(self.player.loop, self.player.loop_intro, start_intro=True)
            return True
        ticks = []
        if preroll and self.count_enabled.isChecked() and self.preroll_cb.isChecked() and self.current.bars:
            bars = self.current.bars
            bar = min(bars, key=lambda b: abs(b.start - t) if b.start <= t + 0.05 else 1e9)
            section = self.current.sections[tempo.index(self.current.sections, t)]
            n, period = rd.meter_shape(section.meter)[0], bar.pulse or bar.period
            state = self.ready_preview
            speed = state.clock.rate_at(t) if state.clock else state.sound[0]
            lead = [i - round(k * period / speed * self.player.sr) for k in range(n, 0, -1)]
            if lead[0] >= 0:
                hi, lo = rd.voice_samples(self.count_voice.currentData(), self.player.sr)
                g = 10 ** (self.volume.value() / 20)
                ticks = [(at, (hi if k == 0 else lo) * g) for k, at in enumerate(lead)]
                i = ticks[0][0]
        self.player.seek(i, ticks)
        return True

    def _apply_loop(self, _checked=False, *, start_intro=False, clamp_position=False):
        playing = self.play_start is not None
        loop = (self._out(self.loop[0]), self._out(self.loop[1])) if playing and self.loop_on and self.loop and self.audition_end is None else None
        if not loop or not 0 <= loop[0] < loop[1] <= len(self.player.src[0]):
            loop = None
        intro = None
        if loop and self.loop_count_a.isChecked():
            start = self.loop[0]
            rate = self.ready_preview.clock.rate_at(start) if self.ready_preview.clock else self.ready_preview.sound[0]
            t = self.current
            section = t.sections[tempo.index(t.sections, start)]
            sr = self.player.sr
            beats = rd.meter_shape(section.meter)[0]
            period = section.period / rate
            lead = np.zeros(max(1, round(beats * period * sr)), np.float32)
            hi, lo = rd.voice_samples(self.count_voice.currentData(), sr)
            gain = 10 ** (self.volume.value() / 20)
            for i in range(beats):
                at = round(i * period * sr)
                hit = (hi if i == 0 else lo)[:len(lead) - at]
                lead[at:at + len(hit)] += gain * hit
            intro = lead
        if loop and self.trainer_a.isChecked() and self.train_rest:
            intro = np.pad(intro if intro is not None else np.empty(0, np.float32),
                           (self.train_rest*self.player.sr, 0))
        self.player.set_loop(loop, intro, start_intro, clamp_position=clamp_position)
        self.wave.loop = (*self.loop, self.loop_on) if self.loop else None
        if not self.loop_on and self.trainer_a.isChecked():
            self.trainer_steps = 0
            self.trainer_a.setChecked(False)
        self._song_changed()
        self._sync_transport_loop()
        self.wave.update()

    def _sync_transport_loop(self):
        take = self._take_mode == "reamp" and self.take_panel is not None
        self.loop_b.setChecked(self.take_panel.repeat.isChecked() if take else self.loop_on)
        self.loop_b.setEnabled(self.take_panel.repeat.isEnabled() if take else
                               bool(self.current and self.current.analysis and not self.job))
        if take:
            tip = _("Повторять выбранный дубль (L)")
        elif self.wave.sel and self.wave.sel != self.loop:
            tip = _("Зациклить выделение (L)")
        elif self.loop:
            tip = _("Петля") + " (L)"
        else:
            tip = _("Выделить фрагмент для повтора (L)")
        self.loop_b.setToolTip(tip)
        self.loop_b.setAccessibleName(tip)

    def _transport_loop(self):
        if self._take_mode == "reamp" and self.take_panel is not None:
            self.take_panel.repeat.click()
        else:
            self._song_loop()
        self._sync_transport_loop()

    def _song_loop(self):
        if self.current and self.current.analysis and not self.job:
            if self.wave.sel and self.wave.sel != self.loop:
                self._activate_loop(self.wave.sel)
            elif self.loop:
                self._toggle_loop()
            else:
                self.selection_b.setChecked(True)
                self.status.setText(_("Протяните по волне и нажмите L для повтора."))

    def _toggle_loop(self):
        if not self.loop:
            return
        self.loop_on = not self.loop_on
        self.trainer_steps = 0
        self.player.laps = 0
        self._apply_loop()
        self._refresh()
        if (self.loop_on and self.play_start is not None
                and not self.loop[0] <= self.player.source_position(self.ready_preview) < self.loop[1]):
            self._play_at(self.loop[0], preroll=True)
        elif (self.play_start is not None
              and ((self.loop_on and self.player.loop is None) or (self.ready_preview.loop_span and not self.loop_on)
                   or self.ready_preview.sound[3] != audible_edits(self.current, self._playback_settings()))):
            self._restart_preview()

    def _separate_now(self, s) -> bool:
        """Whether a preview separates its own excerpt: whenever a part is turned down. During the whole-song
        separation the excerpt goes ahead of it in the separation process, so playback starts in seconds."""
        return bool(s.levels or s.pans or tone.needs_stems(s.eq)) and not cloud_on()

    def _reveal(self):
        if self.last_saved:
            reveal(self.last_saved)

    def closeEvent(self, e):
        if hasattr(self, "remote_panel"):
            self.remote_panel.shutdown()
        self._close_studio()
        self.library_index.cancel_batch()
        self.library_index.stop()
        self.controls.close()
        self._flush_song()
        self.preloaded = None
        self._practice_clear()
        QSettings().setValue(GEOMETRY_KEY, self.saveGeometry())
        if self.manual_split:
            QSettings().setValue(EDITOR_SPLIT_KEY, self.editor_split.saveState())
        # A ready update installs on quit too, like Sparkle does; it just does not relaunch.
        if self.staged:
            update.install_on_exit(update.installed_bundle(), self.staged, relaunch=False)
            self.staged = None
        self._stop()
        self._cancel()
        if self.mix_task:
            self.mix_task.cancelled.set()
        self._cancel_separation()
        if self.analysis_job:
            self.analysis_job.cancelled.set()
        self.analysis_pool.clear()
        self.recent_source = {}
        self.job_pool.clear()
        self.sep_pool.clear()
        self.mix_pool.clear()
        if self.click_job:
            self.click_job.cancelled.set()
        self.click_pool.clear()
        self._cancel_lead()
        self._cancel_preview()
        super().closeEvent(e)


class App(QApplication):
    """Receives file and URL events from macOS."""

    window: Window | None = None
    pending_proxy_link: str | None = None
    dev_links = False

    def event(self, e):
        if e.type() == QEvent.FileOpen:
            url = e.url()
            if self.dev_links and url.scheme() == "countin-dev":
                self.receive_proxy_link(bytes(url.toEncoded()).decode("ascii"))
                return True
            if self.window and e.file():
                self.window.open_files([Path(e.file())])
                return True
        return super().event(e)

    def receive_proxy_link(self, link: str):
        if self.window is None:
            self.pending_proxy_link = link
        else:
            QTimer.singleShot(0, lambda: self.window.open_proxy_link(link))


def register_windows_proxy_links():
    import winreg

    # The ZIP build has no installer. Register the current executable for this Windows user.
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\countin-dev") as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:Count-In Dev")
        winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKey(key, r"shell\open\command") as command:
            winreg.SetValueEx(command, "", 0, winreg.REG_SZ, f'"{sys.executable}" --proxy-link "%1"')


def style_sheet(app: QApplication) -> str:
    """STYLE with colors for the system light or dark appearance."""
    dark = is_dark(app)
    colors = ({"@WINDOW@": window_color(True).name(), "@SIDEBAR@": "#1b2129", "@CARD@": "#222831", "@SEP_CARD@": "rgba(34,40,49,0.94)", "@BORDER@": "#3b414a",
               "@FIELD@": "#b4b9c3", "@WARN@": "#f9b858", "@TIP_CARD@": "rgba(34,40,49,0.94)"} if dark else
              {"@WINDOW@": "#f5f5f7", "@SIDEBAR@": "#ececee", "@CARD@": "#ffffff", "@SEP_CARD@": "rgba(255,255,255,0.9)", "@BORDER@": "#d8d8dc",
               "@FIELD@": "#6e6e73", "@WARN@": "#a35a00", "@TIP_CARD@": "rgba(255,255,255,0.82)"})

    colors["@CHEVRON@"] = resource("assets", "icons", "chevron.svg").as_posix()
    colors["@INK@"] = "#eff5fc" if dark else "#192637"
    colors["@CHOICE@"] = "#75c6ff" if dark else "#cbe7ff"
    colors["@CHOICE_INK@"] = "#0b253b"
    colors["@HOVER@"] = "#334459" if dark else "#e7f1fb"
    colors["@ACCENT@"] = accent_color(app).name()
    colors["@LINK@"] = "#8ebdff" if dark else colors["@ACCENT@"]
    colors["@ACCENT_TEXT@"] = on_accent(app).name()
    out = STYLE
    if dark:
        out += """
QFrame#songCard { background:#2e3844; border-left:4px solid #a3d9ff; }
QFrame#songCard QLabel#artist { color:#a3d9ff; }
QFrame#songCard QLabel#title, QFrame#console QLabel#cardTitle, QLabel#channelTitle,
QLabel#lcdTime, QLabel#mixGain, QLabel#leadTitle { color:#f0f5ff; }
QFrame#lcd { background:@WINDOW@; }
QToolButton#fileTile[accent="true"]:enabled, QPushButton#recentMore { color:@LINK@; }
"""
    for k, v in colors.items():
        out = out.replace(k, v)
    return out


def migrate_dev_settings():
    settings = QSettings()
    marker = "migration/dev-profile-v1"
    if settings.value(marker, False, type=bool):
        return

    def copy_missing(profile: str, keys=None):
        source = QSettings(settings.format(), QSettings.UserScope, "Count-In", profile)
        source.setFallbacksEnabled(False)
        for key in source.allKeys() if keys is None else keys:
            if source.contains(key) and not settings.contains(key):
                settings.setValue(key, source.value(key))

    copy_missing("Count-In Tempo Dev")
    if sys.platform == "win32":
        copy_missing("Count-In", (CLOUD_KEY, CLOUD_OVERLAP))
    settings.setValue(marker, True)
    settings.sync()


def main() -> int:
    name = update.app_name(update.current_version())
    App.dev_links = name == "Count-In Dev"
    pct = str(QSettings("Count-In", name).value(SCALE_KEY, "100"))
    if pct != "100" and pct in map(str, SCALES):
        os.environ.setdefault("QT_SCALE_FACTOR", str(int(pct) / 100))
    app = App(sys.argv)
    if os.environ.get("COUNTIN_SMOKE"):
        from . import smoke
        return smoke.run(app)
    app.setOrganizationName("Count-In")
    app.setApplicationName(name)
    app.setApplicationDisplayName(name)
    if App.dev_links:
        migrate_dev_settings()
    configure_stem_cache()
    apply_icon(app)
    metrics.enable(pref_bool("performance/metrics", False))

    setup_log()
    i18n.set_language(QSettings().value(LANG_KEY, "system"))
    if app.dev_links and sys.platform == "win32" and getattr(sys, "frozen", False):
        try:
            register_windows_proxy_links()
        except OSError:
            log.warning("Could not register Count-In dev links")

    # The window restyles with the system appearance.
    app.styleHints().colorSchemeChanged.connect(lambda _scheme: app.setStyleSheet(style_sheet(app)))
    app.setStyleSheet(style_sheet(app))
    w = app.window = Window()
    # Size and place from the last session; the first start fills the screen.
    if not w.restoreGeometry(QSettings().value(GEOMETRY_KEY, b"")):
        w.showMaximized()
    else:
        w.show()
    # Prompt before opening files or starting background work, so a scale restart is safe.
    args = sys.argv[1:]
    if app.dev_links and args and args[0] == "--proxy-link":
        if len(args) == 2:
            app.receive_proxy_link(args[1])
    else:
        files = [path for path in map(Path, args) if path.is_file()]
        if app.pending_proxy_link is None and offer_scale(w, QSettings(), w.screen().availableGeometry(), files):
            w.close()
            return 0
        w.open_files(files)
    if app.pending_proxy_link is not None:
        app.receive_proxy_link(app.pending_proxy_link)
        app.pending_proxy_link = None

    def start_background_work():
        w.library_index.start()
        if sys.platform == "darwin":
            def warm_idle():
                from .core import worker
                if Player.streams or w.job or w.sep_job or worker.separator().waiting:
                    QTimer.singleShot(5000, warm_idle)
                elif "final0.ckpt" not in assets.missing("analysis"):
                    threading.Thread(target=an.warm_beats, name="beat-warm", daemon=True).start()
            QTimer.singleShot(8000, warm_idle)
        w.check_updates()
        QTimer.singleShot(400, lambda: ensure_assets(w))

        # What's New opens once after an update; a fresh install has nothing to compare with
        st, cur = QSettings(), update.current_version()
        seen = st.value(SEEN_KEY) or ("0" if st.contains(GEOMETRY_KEY) else None)
        if seen and changes.version_key(seen) < changes.version_key(cur):
            QTimer.singleShot(800, lambda: w._whats_new(seen if seen != "0" else None))
        st.setValue(SEEN_KEY, cur)
        w.check_music_access()
    start_background_work()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
