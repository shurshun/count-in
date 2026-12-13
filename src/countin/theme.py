from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication


GREEN = QColor(48, 209, 88)


ORANGE = QColor(255, 159, 10)


def is_dark(app: QApplication) -> bool:
    scheme = app.styleHints().colorScheme()
    if scheme == Qt.ColorScheme.Unknown:
        return app.palette().window().color().lightness() < 128
    return scheme == Qt.ColorScheme.Dark


def luminance(c: QColor) -> float:
    """WCAG relative luminance, 0 for black, 1 for white."""
    def lin(v: float) -> float:
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
    return 0.2126 * lin(c.redF()) + 0.7152 * lin(c.greenF()) + 0.0722 * lin(c.blueF())


def contrast(a: QColor, b: QColor) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def window_color(dark: bool) -> QColor:
    return QColor("#1e1e20" if dark else "#f5f5f7")


def accent_color(app: QApplication) -> QColor:
    """The system accent, as the system's own checkboxes draw it. An accent that blends into the window (white in
    the light theme, near-black in the dark one) falls back to system blue."""
    pal, dark = app.palette(), is_dark(app)
    c = pal.color(QPalette.Accent)
    if contrast(c, window_color(dark)) < 1.6:
        c = QColor("#0a84ff" if dark else "#007aff")
    return c


def on_accent(app: QApplication) -> QColor:
    """Text and icons on the accent: white, as the system draws them, unless the accent is too light for it
    (a white, light grey or yellow accent), then near-black."""
    acc = accent_color(app)
    return QColor(255, 255, 255) if contrast(acc, QColor(255, 255, 255)) >= 3.0 else QColor(28, 28, 30)
