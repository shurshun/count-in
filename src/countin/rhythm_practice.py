"""Gap click schedules are computed on the preparation thread in source bars."""
from bisect import bisect_right
from random import Random

from .i18n import _


def gated(clicks, track, settings, clock):
    if not settings.gap:
        return clicks
    on, off, randomize, grow, first_only, seed = settings.gap
    starts = [bar.start for bar in track.bars if clock is None or any(clock.contains(p) for p in bar.beats)]
    if not starts:
        step = 60 / track.bpm * int(settings.meter.split("/")[0])
        starts = [track.t0 + i * step for i in range(1 + int(track.duration / step))]
    rng = Random(seed)
    flags = []
    while len(flags) < len(starts):
        flags.extend([True] * (rng.randint(1, on) if randomize else on))
        flags.extend([False] * off)
        off = min(32, off + int(grow))

    def play(c):
        if c.lane != "metronome":
            return True
        t = clock.source_at(c.time) if clock else c.time
        i = max(0, bisect_right(starts, t + 1e-7) - 1)
        return flags[i] and (not first_only or c.accent)
    return list(filter(play, clicks))


def edit(w):
    from PySide6.QtWidgets import QCheckBox, QLabel
    from .studio import panel, buttons, spin, row
    from secrets import randbits

    dialog, layout = panel(w, _("Внутренний ритм"), 450)
    a, b, randomize, grow, first, _seed = w.gap or (4, 2, False, False, False, 0)
    enabled = QCheckBox(_("Чередовать клик и тишину"), checked=bool(w.gap))
    layout.addWidget(enabled)
    on, off = spin(a, 1, 32, ""), spin(b, 0, 32, "")
    row(layout, QLabel(_("Тактов с кликом")), on, QLabel(_("Без клика")), off)
    options = [QCheckBox(_("Случайно от 1 до заданного числа тактов"), checked=randomize),
               QCheckBox(_("Увеличивать тишину на такт за цикл"), checked=grow),
               QCheckBox(_("Только первая доля"), checked=first)]
    for box in options:
        layout.addWidget(box)
    layout.addWidget(QLabel(_("Отсчёт и заполнение пауз сохраняются. Экспорт без тренировки."), wordWrap=True))
    if buttons(dialog, layout, _("Применить")):
        w.gap = (on.value(), off.value(), *(x.isChecked() for x in options), randbits(32)) if enabled.isChecked() else None
        if w.gap and not w.click_all.isChecked():
            w.click_all.setChecked(True)
        else:
            w._refresh_waveform()
            w._swap_clicks()
    w.gap_b.setChecked(bool(w.gap))
    dialog.deleteLater()
